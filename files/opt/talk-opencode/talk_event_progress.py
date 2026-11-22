import json
import threading
import time
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class EventProgress:
    def __init__(self, session_id, auth_token, send, previous_ids):
        self.sid = session_id
        self.auth = auth_token
        self.typing = None
        factory = getattr(send, "typing_factory", None)
        if factory:
            try:
                self.typing = factory()
            except Exception as error:
                print("Talk typing factory:", type(error).__name__, flush=True)
        self.previous = set(previous_ids)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.active_ids = set()
        self.phase = None
        self.counter = 0
        self.last_activity = 0
        self.last_sent = None
        self.sent_counter = 0
        self.finished = False
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def connect(self):
        request = urllib.request.Request(
            "http://127.0.0.1:49374/api/event",
            headers={"Authorization": "Basic " + self.auth,
                     "Accept": "text/event-stream"},
        )
        response = self.opener.open(request, timeout=30)
        if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
            response.close()
            raise ValueError("Not SSE")
        return response

    def start(self):
        if not self.typing:
            return
        try:
            response = self.connect()
        except Exception as error:
            print("EventProgress unavailable:", type(error).__name__, flush=True)
            return
        self.typing.start()
        threading.Thread(target=self.read, args=(response,), daemon=True).start()

    def consume(self, event):
        if not isinstance(event, dict):
            return
        data = event.get("data")
        if not isinstance(data, dict) or data.get("sessionID") != self.sid:
            return
        kind = event.get("type")
        with self.lock:
            if self.stop.is_set() or self.finished:
                return
            if kind == "session.step.started":
                mid = data.get("assistantMessageID")
                if isinstance(mid, str) and mid not in self.previous:
                    self.active_ids.add(mid)
            elif kind in ("session.reasoning.delta", "session.text.delta"):
                if data.get("assistantMessageID") not in self.active_ids:
                    return
                delta = data.get("delta")
                if not isinstance(delta, str) or not delta:
                    return
                self.phase = "reasoning" if kind == "session.reasoning.delta" else "text"
                self.counter += 1
                self.last_activity = time.monotonic()
                if self.typing:
                    self.typing.activity()
            elif kind in ("session.execution.succeeded", "session.execution.failed", "session.execution.aborted"):
                self.finished = True
                if self.typing:
                    self.typing.close()

    def read(self, response):
        deadline = time.monotonic() + 180
        failures = 0
        while not self.stop.is_set() and time.monotonic() < deadline:
            try:
                if response is None:
                    response = self.connect()
                # A quiet interval is not a task failure. Reconnect after the socket timeout.
                data = []
                size = 0
                while not self.stop.is_set() and time.monotonic() < deadline:
                    raw = response.readline(262145)
                    if not raw:
                        break
                    if len(raw) > 262144:
                        raise ValueError("Oversized SSE line")
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if data:
                            try:
                                self.consume(json.loads("\n".join(data)))
                            except (ValueError, TypeError):
                                pass
                        data = []
                        size = 0
                    elif line.startswith("data:"):
                        value = line[5:].lstrip(" ")
                        size += len(value)
                        if size > 524288:
                            raise ValueError("Oversized SSE event")
                        data.append(value)
            except Exception as error:
                failures += 1
                if failures == 1:
                    print("EventProgress reconnect:", type(error).__name__, flush=True)
            finally:
                if response is not None:
                    response.close()
                response = None
            self.stop.wait(1)

    def drain(self):
        # Compatibility with the existing bridge; no progress chat messages.
        pass

    def close(self):
        self.stop.set()
        if self.typing:
            self.typing.close()
