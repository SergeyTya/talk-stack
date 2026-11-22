import base64
import http.cookiejar
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TypingAPIError(Exception):
    pass


class TypingSession:
    QUIET_SECONDS = 8
    REFRESH_SECONDS = 3

    def __init__(self, nextcloud_url, room):
        self.base = nextcloud_url.rstrip('/')
        self.room = urllib.parse.quote(str(room), safe='')
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.last_activity = None
        self.thread = None
        self.opener = None
        self.auth = None
        self.sid = None
        self.joined = False
        self.targets = set()

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def activity(self):
        with self.lock:
            if self.stop.is_set():
                return
            self.last_activity = time.monotonic()
        self.wake.set()

    def close(self):
        self.stop.set()
        self.wake.set()

    def desired(self):
        with self.lock:
            return (not self.stop.is_set() and self.last_activity is not None
                    and time.monotonic() - self.last_activity < self.QUIET_SECONDS)

    def setup(self):
        if urllib.parse.urlsplit(self.base).scheme != 'https':
            raise ValueError('HTTPS required')
        path = Path.home() / '.config/talk-nextcloud/credentials.json'
        credentials = json.loads(path.read_text())
        self.auth = base64.b64encode(
            (credentials['username'] + ':' + credentials['app_password']).encode()
        ).decode()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            NoRedirect(),
        )

    def api(self, method, version, suffix, payload=None):
        request = urllib.request.Request(
            self.base + '/ocs/v2.php/apps/spreed/api/' + version + suffix,
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={
                'Authorization': 'Basic ' + self.auth,
                'OCS-APIRequest': 'true',
                'Accept': 'application/json',
                'Content-Type': 'application/json',
            },
        )
        try:
            with self.opener.open(request, timeout=5) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            raise TypingAPIError('HTTP ' + str(error.code)) from None
        ocs = result.get('ocs', {})
        if ocs.get('meta', {}).get('status') == 'failure':
            raise TypingAPIError('OCS ' + str(ocs.get('meta', {}).get('statuscode')))
        return ocs.get('data')

    def join(self):
        result = self.api('POST', 'v4', '/room/' + self.room + '/participants/active',
                          {'force': False})
        self.joined = True
        if not isinstance(result, dict):
            raise ValueError('Invalid join response')
        self.sid = result.get('sessionId')
        if not isinstance(self.sid, str) or not self.sid or self.sid == '0':
            raise ValueError('No sessionId')
        print('Talk typing: session opened', flush=True)

    def peers(self):
        participants = self.api('GET', 'v4', '/room/' + self.room + '/participants')
        if not isinstance(participants, list):
            raise ValueError('Invalid participants response')
        targets = set()
        for participant in participants:
            if not isinstance(participant, dict):
                continue
            ids = participant.get('sessionIds', [])
            if isinstance(ids, list):
                targets.update(x for x in ids if isinstance(x, str)
                               and x and x != '0' and x != self.sid)
            old = participant.get('sessionId')
            if isinstance(old, str) and old and old != '0' and old != self.sid:
                targets.add(old)
        return targets

    def signal(self, kind, targets):
        if not self.sid or not targets:
            return
        messages = [
            {'ev': 'message', 'fn': json.dumps({'to': target, 'type': kind}),
             'sessionId': self.sid}
            for target in sorted(targets)
        ]
        self.api('POST', 'v3', '/signaling/' + self.room,
                 {'messages': json.dumps(messages)})

    def cleanup(self):
        if self.sid and self.targets:
            try:
                self.signal('stoppedTyping', self.targets)
                print('Talk typing: stopped', flush=True)
            except Exception as error:
                self.report('stop failed', error)
        if self.joined:
            try:
                self.api('DELETE', 'v4', '/room/' + self.room + '/participants/active')
                print('Talk typing: session closed', flush=True)
            except Exception as error:
                self.report('leave failed', error)
                # Do not silently create another session after uncertain cleanup.
                self.stop.set()
        self.joined = False
        self.sid = None
        self.targets.clear()

    @staticmethod
    def report(stage, error):
        detail = str(error) if isinstance(error, TypingAPIError) else type(error).__name__
        print('Talk typing:', stage, detail, flush=True)

    def run(self):
        last_refresh = 0
        advertised = False
        try:
            self.setup()
            while not self.stop.is_set():
                self.wake.clear()
                if not self.desired():
                    if self.joined:
                        self.cleanup()
                        advertised = False
                        last_refresh = 0
                    self.wake.wait(0.5)
                    continue
                if not self.joined:
                    self.join()
                    last_refresh = 0
                if not self.desired():
                    continue
                now = time.monotonic()
                if now - last_refresh >= self.REFRESH_SECONDS:
                    targets = self.peers()
                    self.targets.update(targets)
                    if not self.desired():
                        continue
                    if targets:
                        self.signal('startedTyping', targets)
                        if not advertised:
                            print('Talk typing: started', flush=True)
                            advertised = True
                    last_refresh = time.monotonic()
                self.wake.wait(0.5)
        except Exception as error:
            self.report('disabled for this task', error)
        finally:
            self.cleanup()
