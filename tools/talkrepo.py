#!/usr/bin/env python3
"""talkrepo - git repository for the Talk <-> OpenCode stack files.

The repository keeps COPIES of the live files. Live files are changed only by
`deploy --apply`, after checks and a backup.

  sudo python3 talkrepo.py init                 create the repo, first snapshot and commit
  sudo python3 talkrepo.py snapshot [-m TEXT]   live files -> repo, commit changes
  sudo python3 talkrepo.py diff [PATH]          differences between live files and the repo
  sudo python3 talkrepo.py deploy               check: what would be deployed (changes nothing)
  sudo python3 talkrepo.py deploy --apply       backup, checks, replace files, restart, /health
  sudo python3 talkrepo.py restore DIR          check a rollback from a deploy backup
  sudo python3 talkrepo.py restore DIR --apply  roll back

Repository: ~SUDO_USER/talk-stack (override: --repo DIR). Files are in files/<live path>,
owners and modes in meta.json, the list of tracked paths in manifest.txt.
"""
import argparse, difflib, fnmatch, glob, grp, hashlib, json, os, pwd, py_compile, re
import shutil, stat, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

VERSION = 'TALKREPO_V1'
FS = Path(os.environ.get('TALKREPO_FS', '/'))          # test hook: fake filesystem root
TESTING = 'TALKREPO_FS' in os.environ
BACKUPS = Path('/var/backups/talk-stack')
BRIDGE_UNIT = 'talk-opencode.service'
HEALTH = os.environ.get('TALKREPO_HEALTH', 'http://192.168.1.20:8765/health')
MAX_SIZE = 2 * 1024 * 1024

DEFAULT_MANIFEST = """\
# Tracked live files. One glob per line.
#   deploy <glob>   tracked and deployed by `deploy --apply`
#   track  <glob>   tracked only (snapshot/diff), never deployed automatically
#   ignore <glob>   excluded even if matched above
# Secrets and state (config.json, api-password, credentials, sessions, rooms,
# passports, mail state, caches) must NOT be listed here.

deploy /opt/talk-opencode/*.py
deploy /usr/local/bin/talk-*
deploy /usr/local/sbin/talk-*
deploy /usr/local/sbin/README-talk-stack.md

track  /etc/systemd/system/talk-*.service
track  /etc/systemd/system/opencode-background.service
track  /etc/systemd/system/talk-*.service.d/*.conf
track  /etc/systemd/system/opencode-background.service.d/*.conf
track  /home/opencode/.config/opencode/opencode.jsonc
track  /home/opencode/.config/opencode/*.md
track  /home/opencode/workspace/AGENTS.md
track  /etc/sudoers.d/talk*
track  /usr/local/libexec/talk-*

ignore */backup-*
ignore *.bak*
ignore *.before-*
ignore *.orig
ignore *-tmp
ignore *.tmp
ignore *.pyc
ignore */__pycache__/*
"""

GITIGNORE = """\
# Never commit state or secrets
*.pyc
__pycache__/
*.bak*
*.before-*
*.tmp
config.json
api-password
credentials.json
session.json
sessions/
rooms.json
passports/
room-requests/
room-deletions/
mail-folders/
"""

SECRET_PATTERNS = [
    (re.compile(r'sk-[A-Za-z0-9]{20,}'), 'API-ключ вида sk-…'),
    (re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'), 'закрытый ключ'),
    (re.compile(r'gh[pousr]_[A-Za-z0-9]{30,}'), 'токен GitHub'),
    (re.compile(r'xox[abpr]-[A-Za-z0-9-]{20,}'), 'токен Slack'),
    (re.compile(r'(?i)\b(api[_-]?key|apikey|password|passwd|secret|bot_secret|access[_-]?token)'
                r'["\']?\s*[:=]\s*["\'][^"\'\s{}$<>]{12,}["\']'), 'литерал пароля или ключа'),
    (re.compile(r'(?i)authorization["\']?\s*[:=]\s*["\']bearer\s+[A-Za-z0-9._-]{16,}'), 'Bearer-токен'),
]


# ---------------------------------------------------------------- helpers
def stop(msg, code=1):
    print('STOP:', msg)
    sys.exit(code)


def live(path):
    """Live absolute path ('/opt/x') -> real filesystem path (respects TALKREPO_FS)."""
    return FS / path.lstrip('/')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def owner_user():
    user = os.environ.get('SUDO_USER') or ('' if not TESTING else pwd.getpwuid(os.getuid()).pw_name)
    if not user or user == 'root':
        stop('запускай через sudo из своей учётной записи (sergey), не из root.')
    return pwd.getpwnam(user)


def need_root():
    if not TESTING and os.geteuid() != 0:
        stop('запусти через sudo.')


def git(repo, *args, check=True, capture=False):
    user = owner_user()
    cmd = ['git', '-C', str(repo)] + list(args)
    if os.geteuid() == 0 and user.pw_uid != 0:
        cmd = ['runuser', '-u', user.pw_name, '--'] + cmd
    r = subprocess.run(cmd, text=True, capture_output=capture)
    if check and r.returncode != 0:
        stop('git ' + ' '.join(args) + ' завершился с ошибкой' + (':\n' + r.stderr if capture else '.'))
    return r


def give_to_user(path):
    """Repo files belong to the invoking user, dirs 700, files 600 (real modes live in meta.json)."""
    user = owner_user()
    for root, dirs, files in os.walk(path):
        if '.git' in Path(root).parts:
            continue
        for name in dirs + files:
            p = Path(root) / name
            if p.is_symlink() or (p.name == '.git' and p.is_dir()):
                continue
            if os.geteuid() == 0:
                os.chown(p, user.pw_uid, user.pw_gid)
            os.chmod(p, 0o700 if p.is_dir() else 0o600)
    if os.geteuid() == 0:
        os.chown(path, user.pw_uid, user.pw_gid)
    os.chmod(path, 0o700)


def read_manifest(repo):
    rules = []
    for n, line in enumerate((repo / 'manifest.txt').read_text(encoding='utf-8').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or parts[0] not in ('deploy', 'track', 'ignore') or not parts[1].startswith(('/', '*')):
            stop('manifest.txt, строка ' + str(n) + ': ожидается «deploy|track|ignore /путь».')
        rules.append((parts[0], parts[1].strip()))
    return rules


def resolve(rules):
    """Return ({live_path: kind}, [patterns without matches])."""
    ignores = [g for k, g in rules if k == 'ignore']
    found, empty = {}, []
    for kind, pattern in rules:
        if kind == 'ignore':
            continue
        hits = 0
        for real in sorted(glob.glob(str(live(pattern)))):
            path = '/' + str(Path(real).relative_to(FS))
            if any(fnmatch.fnmatch(path, g) for g in ignores):
                continue
            p = Path(real)
            if p.is_symlink() or not p.is_file():
                continue
            hits += 1
            if found.get(path) != 'deploy':
                found[path] = kind
        if not hits:
            empty.append(pattern)
    return found, empty


def scan_secrets(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return ['двоичный файл']
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        for rx, label in SECRET_PATTERNS:
            if rx.search(line):
                hits.append('строка ' + str(n) + ': ' + label)
    return hits


def describe(p):
    st = p.stat()
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return {'owner': owner, 'group': group, 'mode': oct(stat.S_IMODE(st.st_mode))}


def load_meta(repo):
    path = repo / 'meta.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'version': VERSION, 'files': {}}


def repo_file(repo, path):
    return repo / 'files' / path.lstrip('/')


def default_repo(args):
    if args.repo:
        return Path(args.repo).resolve()
    return Path(owner_user().pw_dir) / 'talk-stack'


def pending_jobs():
    folder = live('/var/lib/talkbot/.config/talk-opencode')
    files = [folder / 'session.json'] + sorted((folder / 'sessions').glob('*.json'))
    busy = []
    for f in files:
        try:
            if f.exists() and json.loads(f.read_text()).get('pending'):
                busy.append(str(f))
        except Exception:
            busy.append(str(f) + ' (не читается)')
    return busy


# ---------------------------------------------------------------- snapshot
def do_snapshot(repo, message):
    rules = read_manifest(repo)
    found, empty = resolve(rules)
    meta = load_meta(repo)
    old = set(meta['files'])
    files, refused = {}, {}
    for path, kind in sorted(found.items()):
        src = live(path)
        data = src.read_bytes()
        if len(data) > MAX_SIZE:
            refused[path] = ['больше 2 МиБ']
            continue
        hits = scan_secrets(data)
        if hits:
            refused[path] = hits
            continue
        dst = repo_file(repo, path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_bytes() != data:
            dst.write_bytes(data)
        info = describe(src)
        info.update(kind=kind, sha256=sha(data))
        files[path] = info
    removed = sorted(old - set(files) - set(refused))
    for path in removed:
        p = repo_file(repo, path)
        if p.exists():
            p.unlink()
    for path in refused:                       # keep previous approved copy, if any
        if path in meta['files']:
            files[path] = meta['files'][path]
    meta = {'version': VERSION, 'files': dict(sorted(files.items()))}
    (repo / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    give_to_user(repo)

    print('Отслеживается файлов:', len(files))
    for p in empty:
        print('  нет совпадений:', p)
    for path, hits in refused.items():
        print('  НЕ СКОПИРОВАН (возможен секрет):', path)
        for h in hits[:5]:
            print('     ', h)
    for path in removed:
        print('  удалён из репозитория (нет на сервере):', path)

    git(repo, 'add', '-A')
    status = git(repo, 'status', '--porcelain', capture=True).stdout
    if not status.strip():
        print('Изменений нет, коммит не нужен.')
    else:
        print(status.rstrip())
        git(repo, 'commit', '-q', '-m', message)
        print('КОММИТ:', git(repo, 'log', '-1', '--format=%h %s', capture=True).stdout.strip())
    if refused:
        print('\nФайлы с подозрением на секрет не попали в репозиторий. Убери секрет из файла'
              '\nили добавь строку «ignore /путь» в manifest.txt.')


def cmd_init(args):
    need_root()
    repo = default_repo(args)
    if repo.exists() and any(repo.iterdir()):
        stop(str(repo) + ' уже существует и не пуст.')
    user = owner_user()
    repo.mkdir(mode=0o700, parents=True, exist_ok=True)
    (repo / 'files').mkdir(mode=0o700, exist_ok=True)
    (repo / 'manifest.txt').write_text(DEFAULT_MANIFEST, encoding='utf-8')
    (repo / '.gitignore').write_text(GITIGNORE, encoding='utf-8')
    (repo / 'README.md').write_text(
        '# talk-stack\n\nКопии файлов моста Nextcloud Talk - OpenCode.\n\n'
        '- files/ — файлы по путям на сервере\n- meta.json — владельцы и права\n'
        '- manifest.txt — что отслеживается\n- installers/, docs/ — установщики и справки\n\n'
        'Секреты и состояние сюда не попадают; для них `sudo talk-stack backup`.\n', encoding='utf-8')
    for d in ('installers', 'docs'):
        (repo / d).mkdir(mode=0o700, exist_ok=True)
        (repo / d / '.keep').write_text('', encoding='utf-8')
    me = Path(__file__).resolve()
    (repo / 'tools').mkdir(mode=0o700, exist_ok=True)
    shutil.copyfile(me, repo / 'tools' / 'talkrepo.py')
    give_to_user(repo)
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'config', 'core.fileMode', 'false')
    if git(repo, 'config', 'user.name', check=False, capture=True).returncode != 0:
        git(repo, 'config', 'user.name', user.pw_name)
    if git(repo, 'config', 'user.email', check=False, capture=True).returncode != 0:
        git(repo, 'config', 'user.email', user.pw_name + '@localhost')
    print('Репозиторий:', repo)
    do_snapshot(repo, 'Initial snapshot of live files')
    print('\nДальше: проверь manifest.txt и состав files/. Изменённые на сервере файлы фиксируй'
          '\nкомандой snapshot, правки из репозитория выкладывай через deploy.')


def need_repo(args):
    repo = default_repo(args)
    if not (repo / '.git').is_dir() or not (repo / 'meta.json').exists():
        stop('репозиторий не найден: ' + str(repo) + '. Сначала init.')
    return repo


def cmd_snapshot(args):
    need_root()
    repo = need_repo(args)
    do_snapshot(repo, args.message or ('Snapshot ' + time.strftime('%Y-%m-%d %H:%M')))


# ---------------------------------------------------------------- diff / deploy
def compare(repo, only=None):
    """Return list of (path, state, kind). state: same | changed | missing-live | missing-repo."""
    meta = load_meta(repo)
    found, _ = resolve(read_manifest(repo))
    out = []
    for path in sorted(set(meta['files']) | set(found)):
        if only and path != only:
            continue
        kind = meta['files'].get(path, {}).get('kind') or found.get(path)
        rf, lf = repo_file(repo, path), live(path)
        if not rf.exists():
            out.append((path, 'missing-repo', kind))
        elif not lf.exists():
            out.append((path, 'missing-live', kind))
        elif rf.read_bytes() != lf.read_bytes():
            out.append((path, 'changed', kind))
        else:
            info, cur = meta['files'].get(path, {}), describe(lf)
            if info and (info.get('owner'), info.get('group'), info.get('mode')) != (cur['owner'], cur['group'], cur['mode']):
                out.append((path, 'attrs', kind))
            else:
                out.append((path, 'same', kind))
    return out


LABEL = {'changed': 'отличается', 'missing-live': 'нет на сервере', 'missing-repo': 'нет в репозитории',
         'attrs': 'отличаются владелец или права'}


def cmd_diff(args):
    need_root()
    repo = need_repo(args)
    rows = [r for r in compare(repo, args.path) if r[1] != 'same']
    if not rows:
        print('Боевые файлы совпадают с репозиторием.')
        return
    for path, state, kind in rows:
        print('[' + (kind or '?') + '] ' + path + ' — ' + LABEL[state])
    for path, state, _ in rows:
        if state != 'changed':
            continue
        a = repo_file(repo, path).read_text(encoding='utf-8', errors='replace').splitlines(keepends=True)
        b = live(path).read_text(encoding='utf-8', errors='replace').splitlines(keepends=True)
        lines = list(difflib.unified_diff(a, b, 'repo' + path, 'live' + path))
        print()
        sys.stdout.writelines(lines[:300])
        if len(lines) > 300:
            print('… ещё', len(lines) - 300, 'строк')
    print('\nСервер → репозиторий: snapshot. Репозиторий → сервер: deploy.')


def check_file(path, data, tmp):
    """Syntax checks of a file before deployment. Returns error text or None."""
    staged = Path(tmp) / Path(path).name
    staged.write_bytes(data)
    first = data.split(b'\n', 1)[0]
    if path.endswith('.py') or b'python' in first:
        try:
            py_compile.compile(str(staged), cfile=str(staged) + '.pyc', doraise=True)
        except py_compile.PyCompileError as e:
            return 'синтаксис Python: ' + str(e.msg).strip()[:300]
    elif first.startswith(b'#!') and (b'sh' in first):
        r = subprocess.run(['bash', '-n', str(staged)], capture_output=True, text=True)
        if r.returncode != 0:
            return 'синтаксис shell: ' + r.stderr.strip()[:300]
    return None


def health():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(HEALTH, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def systemctl(*args):
    if TESTING:
        print('  (тест) systemctl', *args)
        return 0
    return subprocess.run(['systemctl'] + list(args)).returncode


def write_live(path, data, info):
    dst = live(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name('.' + dst.name + '.talkrepo-tmp')
    tmp.write_bytes(data)
    if not TESTING:
        os.chown(tmp, pwd.getpwnam(info['owner']).pw_uid, grp.getgrnam(info['group']).gr_gid)
    os.chmod(tmp, int(info['mode'], 8))
    os.replace(tmp, dst)


def cmd_deploy(args):
    need_root()
    repo = need_repo(args)
    if git(repo, 'status', '--porcelain', capture=True).stdout.strip():
        stop('в репозитории есть незакоммиченные изменения. Закоммить их или отмени.')
    head = git(repo, 'log', '-1', '--format=%h %s', capture=True).stdout.strip()
    meta = load_meta(repo)
    rows = compare(repo)
    todo = [(p, s) for p, s, k in rows if k == 'deploy' and s in ('changed', 'missing-live', 'attrs')]
    tracked = [(p, s) for p, s, k in rows if k == 'track' and s != 'same']
    live_only = [p for p, s, k in rows if s == 'missing-repo']

    print('Коммит:', head)
    errors = []
    with tempfile.TemporaryDirectory() as tmp:
        for path, state in todo:
            data = repo_file(repo, path).read_bytes()
            hits = scan_secrets(data)
            if hits:
                errors.append(path + ': возможен секрет, ' + hits[0])
            err = check_file(path, data, tmp)
            if err:
                errors.append(path + ': ' + err)
            info = meta['files'].get(path)
            if not info:
                errors.append(path + ': нет записи в meta.json')
            elif not TESTING:
                try:
                    pwd.getpwnam(info['owner']); grp.getgrnam(info['group'])
                except KeyError:
                    errors.append(path + ': нет владельца ' + info['owner'] + ':' + info['group'])

    if not todo:
        print('Выкладывать нечего: файлы deploy совпадают с репозиторием.')
    for path, state in todo:
        print('  будет обновлён:', path, '(' + LABEL[state] + ')')
    for path, state in tracked:
        print('  только отслеживается, вручную:', path, '(' + LABEL[state] + ')')
    for path in live_only:
        print('  есть на сервере, нет в репозитории (не трогаю):', path)
    if errors:
        print('\nОШИБКИ ПРОВЕРКИ:')
        for e in errors:
            print('  ' + e)
        stop('выкладка невозможна.')
    if not args.apply or not todo:
        if todo:
            print('\nCHECK OK. Ничего не изменено. Для выкладки: deploy --apply')
        return

    busy = pending_jobs()
    if busy:
        stop('есть незавершённые задания (pending):\n  ' + '\n  '.join(busy))

    backup = (Path(tempfile.gettempdir()) if TESTING else BACKUPS) / ('deploy-' + time.strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(mode=0o700, parents=True)
    record = {'commit': head, 'files': {}}
    for path, _ in todo:
        lf = live(path)
        if lf.exists():
            target = backup / 'files' / path.lstrip('/')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(lf, target)
            record['files'][path] = describe(lf)
        else:
            record['files'][path] = None          # did not exist before
    (backup / 'deploy.json').write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding='utf-8')
    print('Резервная копия:', backup)

    systemctl('stop', BRIDGE_UNIT)
    try:
        for path, _ in todo:
            write_live(path, repo_file(repo, path).read_bytes(), meta['files'][path])
            print('  обновлён:', path)
    except Exception as e:
        print('ОШИБКА при записи:', type(e).__name__, e)
        restore_from(backup)
        systemctl('start', BRIDGE_UNIT)
        stop('выкладка отменена, файлы восстановлены из ' + str(backup))
    systemctl('start', BRIDGE_UNIT)
    ok = TESTING
    for _ in range(10):
        if ok:
            break
        time.sleep(1)
        ok = health()
    if not ok:
        print('ОШИБКА: /health не отвечает. Откатываю.')
        systemctl('stop', BRIDGE_UNIT)
        restore_from(backup)
        systemctl('start', BRIDGE_UNIT)
        stop('выкладка откатена. Журнал: sudo journalctl -u ' + BRIDGE_UNIT + ' -n 100 -o cat')
    print('DEPLOYED. Мост работает, /health OK.')
    print('Откат: sudo python3', repo / 'tools/talkrepo.py', 'restore', backup, '--apply')


def restore_from(backup):
    record = json.loads((backup / 'deploy.json').read_text(encoding='utf-8'))
    for path, info in record['files'].items():
        if info is None:
            lf = live(path)
            if lf.exists():
                lf.unlink()
            print('  удалён новый файл:', path)
        else:
            write_live(path, (backup / 'files' / path.lstrip('/')).read_bytes(), info)
            print('  восстановлен:', path)


def cmd_restore(args):
    need_root()
    backup = Path(args.backup)
    if not (backup / 'deploy.json').exists():
        stop('в ' + str(backup) + ' нет deploy.json.')
    record = json.loads((backup / 'deploy.json').read_text(encoding='utf-8'))
    print('Откат выкладки коммита:', record.get('commit'))
    for path, info in record['files'].items():
        print('  ', 'удалить' if info is None else 'восстановить', path)
    if not args.apply:
        print('Ничего не изменено. Для отката: restore', backup, '--apply')
        return
    busy = pending_jobs()
    if busy:
        stop('есть незавершённые задания (pending):\n  ' + '\n  '.join(busy))
    systemctl('stop', BRIDGE_UNIT)
    restore_from(backup)
    systemctl('start', BRIDGE_UNIT)
    print('RESTORED. Проверь: systemctl is-active', BRIDGE_UNIT)
    print('Репозиторий не менялся: при необходимости сделай snapshot или git revert.')


def main():
    ap = argparse.ArgumentParser(description='Репозиторий файлов моста Talk - OpenCode')
    ap.add_argument('--repo', help='каталог репозитория (по умолчанию ~/talk-stack)')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('init')
    s = sub.add_parser('snapshot'); s.add_argument('-m', '--message')
    d = sub.add_parser('diff'); d.add_argument('path', nargs='?')
    p = sub.add_parser('deploy'); p.add_argument('--apply', action='store_true')
    r = sub.add_parser('restore'); r.add_argument('backup'); r.add_argument('--apply', action='store_true')
    args = ap.parse_args()
    {'init': cmd_init, 'snapshot': cmd_snapshot, 'diff': cmd_diff,
     'deploy': cmd_deploy, 'restore': cmd_restore}[args.cmd](args)


if __name__ == '__main__':
    main()
