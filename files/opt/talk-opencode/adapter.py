from approved_python import start as start_approved_python, handle_command as handle_approved_command, handle_reaction as handle_approved_reaction
from system_python_test import handle_command as handle_system_command, handle_reaction as handle_system_reaction, recover as recover_system_tests
from approval_trace import trace_event, trace_rejected
from approval_probe import authorized as probe_authorized, handle_command as handle_probe_command, handle_reaction as handle_probe_reaction
from cancel_control import handle as handle_cancel
from talk_typing import TypingSession
from model_bridge import handle
from room_context import allowed_rooms, room_context
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import deque
import hashlib
import hmac
import json
import secrets
import threading
import urllib.request
import urllib.error

config = json.loads(
    (Path.home() / ".config/talk-opencode/config.json").read_text()
)
secret = config["bot_secret"].encode()
seen = deque(maxlen=2048)
lock = threading.Lock()

def reply(message, room, silent=False):
    random = secrets.token_hex(32)
    signature = hmac.new(
        secret, (random + message).encode(), hashlib.sha256
    ).hexdigest()
    body = json.dumps({"message": message, "silent": bool(silent)}).encode()
    url = (
        config["nextcloud_url"].rstrip("/")
        + "/ocs/v2.php/apps/spreed/api/v1/bot/"
        + room + "/message"
    )
    request = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "OCS-APIRequest": "true",
        "X-Nextcloud-Talk-Bot-Random": random,
        "X-Nextcloud-Talk-Bot-Signature": signature,
    })
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=15) as response:
            print("Ответ в Talk: HTTP", response.status, flush=True)
            return 200 <= response.status < 300
    except urllib.error.HTTPError as error:
        print("Ошибка ответа в Talk: HTTP", error.code, flush=True)
    except Exception as error:
        print("Ошибка отправки:", type(error).__name__, flush=True)

    return False

def react(method, room, message_id, emoji):
    from urllib.parse import quote
    random = secrets.token_hex(32)
    signature = hmac.new(
        secret, (random + emoji).encode(), hashlib.sha256
    ).hexdigest()
    url = (
        config["nextcloud_url"].rstrip("/")
        + "/ocs/v2.php/apps/spreed/api/v1/bot/"
        + quote(str(room), safe="") + "/reaction/"
        + quote(str(message_id), safe="")
    )
    request = urllib.request.Request(
        url, data=json.dumps({"reaction": emoji}).encode(), method=method,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "OCS-APIRequest": "true",
            "X-Nextcloud-Talk-Bot-Random": random,
            "X-Nextcloud-Talk-Bot-Signature": signature,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            response.read()
            print("Talk reaction:", method, response.status, flush=True)
            return 200 <= response.status < 300
    except urllib.error.HTTPError as error:
        if method == "DELETE" and error.code == 404:
            return True
        print("Talk reaction HTTP:", error.code, flush=True)
    except Exception as error:
        print("Talk reaction:", type(error).__name__, flush=True)
    return False

class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        pass

    def finish_request(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self.finish_request(200, b"talk-adapter: text-only AI\n")
        else:
            self.finish_request(404)

    def do_POST(self):
        if self.path != config["webhook_path"]:
            return self.finish_request(404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.finish_request(400)
        if not 0 < length <= 262144:
            return self.finish_request(413)

        body = self.rfile.read(length)
        random = self.headers.get("X-Nextcloud-Talk-Random", "")
        signature = self.headers.get("X-Nextcloud-Talk-Signature", "").lower()
        expected = hmac.new(
            secret, random.encode() + body, hashlib.sha256
        ).hexdigest()
        if not random or not hmac.compare_digest(expected, signature):
            trace_rejected()
            return self.finish_request(403)

        try:
            event = json.loads(body)
            if not isinstance(event, dict):
                raise ValueError()
            actor = event.get("actor") or {}
            target = event.get("target") or {}
            obj = event.get("object") or {}
            trace_event(event, config, allowed_rooms)
            if event.get("type") in ("Like", "Undo"):
                if not probe_authorized(event, config):
                    return self.finish_request(204)
                self.finish_request(204)
                def process_reaction():
                    token = room_context.set(target.get("id"))
                    try:
                        def send(message):
                            return reply(message, target.get("id"))
                        send.react = lambda method, mid, emoji: react(method, target.get("id"), mid, emoji)
                        send.typing_factory = lambda: TypingSession(config["nextcloud_url"], target.get("id"))
                        if not handle_approved_reaction(event, send, config):
                            if not handle_system_reaction(event, send, config):
                                handle_probe_reaction(event, send, config)
                    except Exception as error:
                        print("Approval probe reaction:", type(error).__name__, flush=True)
                    finally:
                        room_context.reset(token)
                threading.Thread(target=process_reaction, daemon=True).start()
                return
            allowed = (
                event.get("type") == "Create"
                and actor.get("id") == config["allowed_actor"]
                and target.get("id") in allowed_rooms()
                and obj.get("type") == "Note"
                and obj.get("name") == "message"
            )
            room = target.get("id")
            message_id = str(obj.get("id") or "")
        except (ValueError, AttributeError):
            return self.finish_request(400)

        if not allowed or not message_id:
            return self.finish_request(204)

        message_key = (room, message_id)
        with lock:
            if message_key in seen:
                return self.finish_request(204)
            seen.append(message_key)

        self.finish_request(204)
        print("Разрешённое сообщение получено; содержимое скрыто.", flush=True)
        def process():
            token = room_context.set(room)
            try:
                def send(message):
                    return reply(message, room)
                send.react = lambda method, mid, emoji: react(method, room, mid, emoji)
                send.typing_factory = lambda: TypingSession(config["nextcloud_url"], room)
                if not handle_approved_command(event, send, config):
                    if not handle_system_command(event, send, config):
                        if not handle_probe_command(event, send, config):
                            if not handle_cancel(event, send):
                                handle(event, send)
            finally:
                room_context.reset(token)

        threading.Thread(target=process, daemon=True).start()

recover_system_tests()
approved_python_server = start_approved_python(config)

server = ThreadingHTTPServer(
    (config["listen_host"], config["listen_port"]), Handler
)
server.daemon_threads = True
print("Talk → OpenCode: 192.168.1.20:8765; команды !ai", flush=True)
server.serve_forever()
