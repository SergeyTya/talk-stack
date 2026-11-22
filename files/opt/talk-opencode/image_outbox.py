import base64, hashlib, json, os, pwd, re, secrets, shutil, stat, struct
import threading, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from room_context import checked_room

ROOT = Path('/var/lib/talk-image-outbox')
LIMIT = 20 * 1024 * 1024

FILE_TYPES = {'.png':'image/png', '.jpg':'image/jpeg', '.jpeg':'image/jpeg',
 '.pdf':'application/pdf', '.txt':'text/plain', '.md':'text/markdown',
 '.csv':'text/csv', '.json':'application/json',
 '.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
 '.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
 '.zip':'application/zip'}

def validate_document(name, data):
    if (not isinstance(name, str) or not name or name.startswith('.')
        or len(name.encode('utf-8')) > 180
        or any(c in name for c in '/\\') or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError('Invalid filename')
    ext = Path(name).suffix.lower()
    if ext not in FILE_TYPES:
        raise ValueError('Allowed: PNG JPEG PDF TXT MD CSV JSON DOCX XLSX ZIP')
    if not 0 < len(data) <= LIMIT:
        raise ValueError('File must be nonempty and at most 20 MiB')
    if ext in ('.png', '.jpg', '.jpeg'):
        if len(data) > 10 * 1024 * 1024:
            raise ValueError('Images are limited to 10 MiB')
        if ext == '.png' and not data.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('Invalid PNG signature')
        if ext != '.png' and not (data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9')):
            raise ValueError('Invalid JPEG signature')
    if ext == '.pdf' and b'%PDF-' not in data[:1024]:
        raise ValueError('Invalid PDF signature')
    if ext in ('.zip', '.docx', '.xlsx') and not data.startswith((b'PK\x03\x04', b'PK\x05\x06')):
        raise ValueError('Invalid ZIP container signature')
    if ext in ('.txt', '.md', '.csv', '.json'):
        data.decode('utf-8-sig')
        if b'\x00' in data:
            raise ValueError('Text file contains NUL')
    return FILE_TYPES[ext]



class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UploadHTTPError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__('HTTP ' + str(code))


class ImageJob:
    def __init__(self, room):
        self.room = checked_room(room)
        self.ticket = secrets.token_hex(24)
        self.directory = ROOT / self.ticket
        self.stop = threading.Event()
        self.uid = pwd.getpwnam('opencode').pw_uid
        self.gid = pwd.getpwnam('opencode').pw_gid
        self.directory.mkdir(mode=0o700)
        os.chown(self.directory, -1, self.gid)
        self.directory.chmod(0o2730)
        self.seen = set()
        self.sent = {}
        self.failed = False
        self.blocked = False
        self.sender_ready = False
        # Remove only old task directories owned by this service.
        for item in ROOT.iterdir():
            try:
                info = item.lstat()
                if (re.fullmatch('[a-f0-9]{48}', item.name)
                    and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                    and time.time() - info.st_mtime > 86400):
                    shutil.rmtree(item)
            except OSError:
                pass

    def instructions(self):
        return ('\n[Отправка файлов и изображений в текущую беседу]\n'
            'Используй /usr/local/bin/talk-send-image: несмотря на имя, он отправляет и документы. '
            'Разрешены PNG/JPEG до 10 MiB; PDF, TXT, MD, CSV, JSON, DOCX, XLSX, ZIP до 20 MiB. '
            'Текстовые файлы должны быть UTF-8. Только /home/opencode/workspace/. '
            'Отправляй только файлы, требуемые заданием пользователя, не секреты и не конфигурацию. '
            'Команда: /usr/local/bin/talk-send-image --ticket ' + self.ticket +
            ' --file /home/opencode/workspace/ИМЯ.pdf. Не указывай --caption без необходимости. '
            'Файл из Python /work/ИМЯ.pdf снаружи доступен как /home/opencode/workspace/ИМЯ.pdf. '
            'Запускай синхронно. Успех только при JSON status=sent. '
            'При unknown не повторяй отправку: предложи проверить чат. '
            'Не выдумывай файл или факт доставки. Не показывай ticket. '
            'Если задание состояло только в отправке, все отправки успешны и пояснения не нужны, '
            'финальный ответ должен быть ровно [TALK_IMAGE_SENT_ONLY]. '
            'Мост скроет этот служебный маркер. При ошибке объясни проблему без маркера.\n')

    def suppress_text(self, answer):
        return (answer.strip() in ('', '[TALK_IMAGE_SENT_ONLY]')
                and bool(self.sent) and not self.failed and not self.blocked)

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        try:
            self.receipt('closed', {'status':'closed'})
        except OSError:
            pass

    def receipt(self, name, result):
        temporary = self.directory / ('.receipt-' + secrets.token_hex(12))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
        with os.fdopen(fd, 'w') as stream:
            os.fchmod(stream.fileno(), 0o640)
            json.dump(result, stream, ensure_ascii=False)
        os.replace(temporary, self.directory / name)

    def setup_sender(self):
        home = Path.home()
        config = json.loads((home / '.config/talk-opencode/config.json').read_text())
        creds = json.loads((home / '.config/talk-nextcloud/credentials.json').read_text())
        self.base = config['nextcloud_url'].rstrip('/')
        if urllib.parse.urlsplit(self.base).scheme != 'https':
            raise ValueError('HTTPS required')
        self.username = creds['username']
        self.auth = base64.b64encode((self.username + ':' + creds['app_password']).encode()).decode()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.sender_ready = True

    def request(self, method, suffix, data=None, mime=None, extra=None):
        headers = {'Authorization':'Basic ' + self.auth, 'OCS-APIRequest':'true', 'Accept':'application/json'}
        if mime:
            headers['Content-Type'] = mime
        if extra:
            headers.update(extra)
        request = urllib.request.Request(self.base + suffix, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=20) as response:
                return response.status, response.read(2_000_000)
        except urllib.error.HTTPError as error:
            raise UploadHTTPError(error.code) from None

    @staticmethod
    def ocs(body):
        envelope = json.loads(body).get('ocs', {})
        meta = envelope.get('meta', {})
        if meta.get('status') != 'ok' and meta.get('statuscode') not in (100, 200):
            raise ValueError('Unsuccessful OCS response')
        return envelope.get('data')

    def read_packet(self, path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.uid or info.st_size > LIMIT + 8196:
                raise ValueError('Invalid request file')
            packet = stream.read(LIMIT + 8197)
        if len(packet) < 5 or len(packet) > LIMIT + 8196:
            raise ValueError('Invalid packet size')
        length = struct.unpack('!I', packet[:4])[0]
        if not 0 < length <= 8192 or 4 + length >= len(packet):
            raise ValueError('Invalid header size')
        header = json.loads(packet[4:4+length])
        image = packet[4+length:]
        caption = header.get('caption', '')
        if (not isinstance(caption, str) or len(caption) > 1000
            or any(ord(c) < 32 and c not in '\n\t' for c in caption)):
            raise ValueError('Invalid caption')
        if not 0 < len(image) <= LIMIT or hashlib.sha256(image).hexdigest() != header.get('sha256'):
            raise ValueError('Invalid image checksum or size')
        name = header.get('filename')
        if name is None:
            name = 'image.png' if image.startswith(b'\x89PNG') else 'image.jpg'
        mime = validate_document(name, image)
        return image, caption, name, mime


    def process(self, path):
        stage = 'validate'
        may_have_sent = False
        remote = None
        try:
            image, caption, original_name, mime = self.read_packet(path)
            digest = hashlib.sha256(image + b'\x00' + original_name.encode() + b'\x00' + caption.encode()).hexdigest()
            if digest in self.sent:
                return dict(self.sent[digest], duplicate=True)
            if self.blocked or len(self.sent) >= 5 or self.stop.is_set():
                raise ValueError('Task closed, upload limit reached, or previous outcome unknown')
            if not self.sender_ready:
                self.setup_sender()
            if caption:
                stage = 'capabilities'
                _, body = self.request('GET', '/ocs/v2.php/cloud/capabilities')
                caps = self.ocs(body)
                features = caps.get('capabilities', {}).get('spreed', {}).get('features', [])
                if 'media-caption' not in features:
                    raise ValueError('Server does not advertise media-caption; omit caption')
            folder = 'Talk-Agent-Uploads'
            dav = '/remote.php/dav/files/' + urllib.parse.quote(self.username, safe='') + '/' + folder
            stage = 'folder'
            try:
                self.request('MKCOL', dav)
            except UploadHTTPError as error:
                if error.code != 405:
                    raise
            filename = secrets.token_hex(16) + '-' + original_name
            remote = '/' + folder + '/' + filename
            if self.stop.is_set():
                raise ValueError('Task cancelled before upload')
            stage = 'upload'
            status, _ = self.request('PUT', dav + '/' + urllib.parse.quote(filename, safe=''), image, mime, {'If-None-Match':'*'})
            if status != 201:
                raise ValueError('Unexpected upload status')
            if self.stop.is_set():
                raise ValueError('Task cancelled; uploaded file was not shared')
            stage = 'share'
            payload = {'shareType':'10','shareWith':self.room,'path':remote}
            if caption:
                payload['talkMetaData'] = json.dumps({'caption':caption})
            may_have_sent = True
            _, body = self.request('POST', '/ocs/v2.php/apps/files_sharing/api/v1/shares',
                                   urllib.parse.urlencode(payload).encode(), 'application/x-www-form-urlencoded')
            result = self.ocs(body)
            if not isinstance(result, dict) or str(result.get('share_type')) != '10':
                raise ValueError('Unexpected share response')
            outcome = {'status':'sent','remote_path':remote}
            self.sent[digest] = outcome
            print('Talk image: sent', flush=True)
            return outcome
        except Exception as error:
            self.failed = True
            if may_have_sent:
                self.blocked = True
            detail = str(error) if isinstance(error, (UploadHTTPError, ValueError)) else type(error).__name__
            print('Talk image:', stage, detail, flush=True)
            return {'status':'unknown' if may_have_sent else 'error', 'stage':stage,
                    'remote_path':remote, 'message':'Inspect Talk before retrying.' if may_have_sent else detail}

    def run(self):
        while not self.stop.is_set():
            try:
                for path in sorted(self.directory.iterdir()):
                    if self.stop.is_set():
                        break
                    if not re.fullmatch(r'[a-f0-9]{32}\.req', path.name) or path.name in self.seen:
                        continue
                    self.seen.add(path.name)
                    outcome = self.process(path)
                    self.receipt(path.stem + '.result', outcome)
                    path.unlink(missing_ok=True)
            except Exception as error:
                print('Talk image worker:', type(error).__name__, flush=True)
            self.stop.wait(0.25)
