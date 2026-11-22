from pathlib import Path
import base64
import fcntl
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from balance_bridge import handle as previous_handle
from bridge import message_text, rules, model
from room_context import current_room, session_path
from model_profiles import is_allowed_model

folder = Path.home() / ".config/talk-opencode"
command_lock = threading.Lock()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def save(path, data):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")
    temporary.chmod(0o600)
    os.replace(temporary, path)


def user_present(participants):
    return any(
        p.get("actorType") == "users"
        and p.get("actorId") == "Sergey"
        for p in participants
    )


def provision(record, record_path):
    def mark(phase):
        record["phase"] = phase
        save(record_path, record)

    with (folder / ".room-create.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        config = json.loads((folder / "config.json").read_text())
        credentials = json.loads(
            (Path.home() / ".config/talk-nextcloud/credentials.json")
            .read_text()
        )

        if config["allowed_actor"] != "users/Sergey":
            raise RuntimeError("UnexpectedAllowedActor")
        if credentials["username"] != "opencode":
            raise RuntimeError("UnexpectedAccount")

        base = config["nextcloud_url"].rstrip("/")
        parsed = urllib.parse.urlsplit(base)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise RuntimeError("InvalidHTTPSURL")

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
        )
        local_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )

        cloud_token = base64.b64encode(
            (
                credentials["username"] + ":" +
                credentials["app_password"]
            ).encode("utf-8")
        ).decode("ascii")

        password = (folder / "api-password").read_text().strip()
        if not password:
            raise RuntimeError("EmptyAPIPassword")

        local_token = base64.b64encode(
            ("opencode:" + password).encode()
        ).decode("ascii")

        def api(method, path, data=None):
            request = urllib.request.Request(
                "http://127.0.0.1:49374" + path,
                method=method,
                data=None if data is None else json.dumps(data).encode(),
                headers={
                    "Authorization": "Basic " + local_token,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
            with local_opener.open(request, timeout=30) as response:
                return json.load(response)["data"]

        def ocs(method, path, data=None):
            request = urllib.request.Request(
                base + path + "?format=json",
                method=method,
                data=(
                    None if data is None else
                    urllib.parse.urlencode(data).encode("utf-8")
                ),
                headers={
                    "Authorization": "Basic " + cloud_token,
                    "OCS-APIRequest": "true",
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            with opener.open(request, timeout=30) as response:
                result = json.load(response)["ocs"]

            code = int(result["meta"]["statuscode"])
            if code != 100 and not 200 <= code < 300:
                raise RuntimeError("OCSStatus_" + str(code))
            return result["data"]

        state = json.loads(session_path().read_text())
        if state.get("pending"):
            raise RuntimeError("SourceSessionPending")

        sid = urllib.parse.quote(str(state["session_id"]), safe="")
        template = api("GET", "/api/session/" + sid)

        if template.get("permissions") != rules:
            raise RuntimeError("PermissionsMismatch")
        selected = template.get("model") or {}
        if not is_allowed_model(selected):
            raise RuntimeError("ModelMismatch")

        mark("session_creation_started")
        created = api("POST", "/api/session", {
            "title": record["title"],
            "location": template["location"],
            "model": template["model"],
            "permissions": rules,
        })
        record["session_id"] = created["id"]
        mark("session_created")

        sid = urllib.parse.quote(str(created["id"]), safe="")
        verified = api("GET", "/api/session/" + sid)
        if verified.get("permissions") != rules:
            raise RuntimeError("CreatedPermissionsMismatch")
        if verified.get("location") != template["location"]:
            raise RuntimeError("CreatedLocationMismatch")
        selected = verified.get("model") or {}
        if any(
            selected.get(k) != v
            for k, v in template["model"].items()
        ):
            raise RuntimeError("CreatedModelMismatch")

        mark("room_creation_started")
        room = ocs(
            "POST", "/ocs/v2.php/apps/spreed/api/v4/room",
            {"roomType": 2, "roomName": record["title"]},
        )
        token = room["token"]
        if not isinstance(token, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", token
        ):
            raise RuntimeError("InvalidRoomToken")

        record["room_token"] = token
        mark("room_created")

        room_path = "/ocs/v2.php/apps/spreed/api/v4/room/" + token
        verified = ocs("GET", room_path)
        if verified.get("type") != 2:
            raise RuntimeError("UnexpectedRoomType")

        mark("invitation_started")
        ocs("POST", room_path + "/participants", {
            "newParticipant": "Sergey",
            "source": "users",
        })
        participants = ocs("GET", room_path + "/participants")
        if not user_present(participants):
            raise RuntimeError("ParticipantNotFound")

        mark("registration_started")
        state_file = folder / "sessions" / (token + ".json")
        if state_file.exists():
            raise RuntimeError("StateAlreadyExists")
        save(state_file, {
            "session_id": record["session_id"],
            "pending": False,
        })

        registry_path = folder / "rooms.json"
        registry = (
            json.loads(registry_path.read_text())
            if registry_path.exists() else {"rooms": []}
        )
        rooms = registry.get("rooms")
        if not isinstance(rooms, list):
            raise RuntimeError("InvalidRegistry")
        registry["rooms"] = sorted(set(rooms) | {token})
        save(registry_path, registry)

        mark("bot_enable_started")
        bot_path = "/ocs/v2.php/apps/spreed/api/v1/bot/" + token
        ocs("POST", bot_path + "/1", {})
        bots = ocs("GET", bot_path)
        if not any(
            str(b.get("id")) == "1" and b.get("state") == 1
            for b in bots
        ):
            raise RuntimeError("BotNotEnabled")

        record["status"] = "ready"
        record["phase"] = "ready"
        save(record_path, record)
        return token


def handle(event, send):
    text = message_text(event)
    if not isinstance(text, str):
        return
    text = text.strip()
    if not (text == "!беседа" or text.startswith("!беседа ")):
        return previous_handle(event, send)

    if not command_lock.acquire(blocking=False):
        send("Операция с беседой уже выполняется. Дождись результата.")
        return

    record = None
    record_path = None

    try:
        directory = folder / "room-requests"
        directory.mkdir(mode=0o700, exist_ok=True)
        record_path = directory / (current_room() + ".json")
        argument = text[len("!беседа"):].strip()

        if record_path.exists():
            record = json.loads(record_path.read_text())

        if not argument:
            send(
                "Создать беседу: !беседа Название\n"
                "Отменить ожидающее подтверждение: !беседа отмена\n"
                "Создание выполняется только после отдельного подтверждения."
            )
            return

        if record and record.get("status") in (
            "executing", "needs_attention"
        ):
            send(
                "Предыдущая операция требует проверки. "
                "Новая не запущена, чтобы не создать дубликаты."
            )
            return

        if argument == "отмена":
            if record and record.get("status") == "awaiting_confirmation":
                record["status"] = "cancelled"
                save(record_path, record)
                send("Создание отменено. Беседа не создавалась.")
            else:
                send("Нет запроса, ожидающего подтверждения.")
            return

        if argument.startswith("подтвердить "):
            supplied = argument[len("подтвердить "):].strip()
            if (
                not record
                or record.get("status") != "awaiting_confirmation"
                or not hmac.compare_digest(supplied, record["code"])
            ):
                send("Нет подходящего запроса или неверный код подтверждения.")
                return

            if time.time() > record["expires"]:
                record["status"] = "expired"
                save(record_path, record)
                send("Подтверждение истекло. Повтори !беседа Название.")
                return

            record["status"] = "executing"
            save(record_path, record)
            token = provision(record, record_path)
            send(
                "Беседа создана: " + record["title"] + "\n"
                "Sergey добавлен, OpenCode Agent подключён.\n"
                "Отдельная сессия готова.\n"
                "Токен комнаты: " + token + "\n"
                "Открой её в списке Talk и отправь !"
            )
            return

        title = " ".join(argument.split())
        if not title or len(title) > 100:
            send("Название должно содержать от 1 до 100 символов.")
            return
        if any(ord(c) < 32 or ord(c) == 127 for c in title):
            send("Недопустимые символы в названии.")
            return

        code = secrets.token_hex(4)
        record = {
            "status": "awaiting_confirmation",
            "title": title,
            "code": code,
            "expires": time.time() + 600,
            "source_room": current_room(),
        }
        save(record_path, record)

        send(
            "Создать закрытую групповую беседу «" + title + "»?\n"
            "Создатель: opencode.\n"
            "Будет добавлен Sergey и подключён OpenCode Agent.\n"
            "Будет создана отдельная сессия с текущими ограничениями.\n\n"
            "Для подтверждения в течение 10 минут отправь:\n"
            "!беседа подтвердить " + code + "\n\n"
            "Отмена: !беседа отмена"
        )

    except Exception as error:
        if record and record.get("status") == "executing":
            record["status"] = "needs_attention"
            record["error_type"] = type(error).__name__
            if isinstance(error, urllib.error.HTTPError):
                record["http_code"] = error.code
            try:
                save(record_path, record)
            except Exception:
                pass

        print(
            "RoomCreate:", type(error).__name__,
            "phase:", (record or {}).get("phase", "preparation"),
            flush=True,
        )
        send(
            "Операция не завершена. Автоматического повтора не будет. "
            "Состояние сохранено; требуется проверка журнала и "
            "записи в room-requests. Не удаляй запись вслепую."
        )
    finally:
        command_lock.release()
