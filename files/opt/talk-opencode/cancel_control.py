import base64
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from room_context import session_path as current_session_path
from talk_reactions import Progress

lock = threading.RLock()
jobs = {}


class Job:
    def __init__(self, sid):
        self.sid = sid
        self.submitted = False
        self.cancel_before_submit = False
        self.cancel_confirmed = False
        self.completed = False
        self.progress = None
        self.event_progress = None
        self.image_job = None


def register(path, sid):
    key = str(path)
    if key in jobs:
        raise RuntimeError('Job already registered')
    job = Job(sid)
    jobs[key] = job
    return job


def unregister(path, job):
    if job is not None and jobs.get(str(path)) is job:
        del jobs[str(path)]


def save_state(path, state):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(state, stream, indent=2)
        stream.write('\n')
    temporary.chmod(0o600)
    os.replace(temporary, path)


def make_api():
    password = (Path.home() / '.config/talk-opencode/api-password').read_text().strip()
    if not password:
        raise ValueError('Missing password')
    auth = base64.b64encode(('opencode:' + password).encode()).decode()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    def api(method, suffix):
        request = urllib.request.Request(
            'http://127.0.0.1:49374' + suffix,
            method=method,
            data=b'{}' if method == 'POST' else None,
            headers={'Authorization': 'Basic ' + auth,
                     'Content-Type': 'application/json', 'Accept': 'application/json'},
        )
        with opener.open(request, timeout=10) as response:
            result = json.load(response)
        if isinstance(result, dict) and 'data' in result:
            return result['data']
        return result
    return api


def terminal(history, state):
    if not isinstance(history, list):
        return None
    baseline = state.get('pending_baseline_time')
    previous = state.get('pending_previous_ids')
    if not isinstance(baseline, (int, float)) or not isinstance(previous, list):
        return None
    known = set(previous)
    def created(item):
        return (item.get('time') or {}).get('created') or 0
    fresh = [item for item in history if isinstance(item, dict)
             and item.get('id') not in known and created(item) > baseline]
    users = [item for item in fresh if item.get('type') == 'user']
    if len(users) != 1 or not fresh:
        return None
    latest = max(fresh, key=created)
    if latest.get('type') == 'idle' and created(latest) > created(users[0]):
        return latest
    return None


def message_text(event):
    content = (event.get('object') or {}).get('content', '')
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except ValueError:
            return content.strip()
        if isinstance(parsed, dict):
            content = parsed.get('message', '')
    elif isinstance(content, dict):
        content = content.get('message', '')
    return content.strip() if isinstance(content, str) else ''


def process_stop(send, path, api):
    # Caller holds lock. A live bridge remains the sole owner of its final state.
    state = json.loads(path.read_text())
    job = jobs.get(str(path))
    if not state.get('pending') or (job and job.completed):
        send('Активного задания этой беседы нет.')
        return
    sid = state['session_id']
    if job and job.sid != sid:
        send('Сессия изменилась. Отмена не выполнена; состояние нужно проверить.')
        return
    if job and not job.submitted:
        job.cancel_before_submit = True
        if job.image_job:
            job.image_job.close()
        return
    if job and job.cancel_confirmed:
        send('Прерывание уже запрошено. Ожидаю подтверждения завершения.')
        return
    sid_url = urllib.parse.quote(sid, safe='')
    result = api('POST', '/api/session/' + sid_url + '/interrupt?resume=false')
    if not isinstance(result, dict) or type(result.get('interrupted')) is not bool:
        raise ValueError('Unexpected interrupt response')
    interrupted = result['interrupted']
    if interrupted:
        state['pending_cancel_requested'] = True
        save_state(path, state)
        if job:
            job.cancel_confirmed = True
            if job.event_progress:
                job.event_progress.close()
            if job.image_job:
                job.image_job.close()
            return
    elif job:
        send('В момент проверки OpenCode не прервал активное выполнение. '
             'Задание могло уже завершиться или ещё ожидать обработки. '
             'Блокировка не снята; мост продолжает проверку.')
        return
    # The live observer is absent (for example after its 120-second deadline).
    deadline = time.monotonic() + (10 if interrupted else 0)
    while True:
        final = terminal(api('GET', '/api/session/' + sid_url + '/message'), state)
        if final:
            if final.get('outcome') == 'succeeded':
                send('Задание уже успешно завершилось. Отмена не выполнена. '
                     'Для восстановления ответа отправь любое обычное сообщение: '
                     'оно не будет отправлено агенту как новое задание.')
                return
            outcome = final.get('outcome')
            if not isinstance(outcome, str) or not outcome:
                break
            state['pending'] = False
            for key in ('pending_baseline_time', 'pending_previous_ids', 'pending_cancel_requested'):
                state.pop(key, None)
            save_state(path, state)
            if state.get('reaction_message_id'):
                progress = Progress(send, state['reaction_message_id'], ('⚙️', '😢'))
                progress.finish(False)
                progress.close()
            if interrupted:
                send('Выполнение завершилось после запроса прерывания. Блокировка снята. '
                     'Уже выполненные действия автоматически не откатываются.')
            else:
                send('Задание уже завершилось с ошибкой или прерыванием. Блокировка снята. '
                     'Перед повтором проверь результаты уже выполненных действий.')
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(1)
    send('Прерывание запрошено, но завершение не подтверждено. Блокировка сохранена. '
         'Проверь состояние позже; не повторяй задание вслепую.' if interrupted else
         'Активное выполнение не было прервано, а завершение задания не подтверждено. '
         'Блокировка сохранена: задание может ожидать обработки или его статус неизвестен.')


def handle(event, send):
    text = message_text(event)
    if text != '!стоп' and not text.startswith('!стоп '):
        return False
    if text != '!стоп':
        send('Использование: !стоп — отменить задание текущей беседы.')
        return True
    try:
        path = current_session_path()
        api = make_api()
        with lock:
            process_stop(send, path, api)
    except Exception as error:
        print('Cancel:', type(error).__name__, flush=True)
        send('Не удалось подтвердить отмену. Блокировка не снимается вслепую. '
             'Задание могло продолжить выполнение; проверь состояние позже.')
    return True
