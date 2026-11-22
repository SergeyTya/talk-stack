from contextlib import ExitStack
from pathlib import Path
import base64
import fcntl
import hmac
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import bridge
import mail_bridge
import room_bridge
from bridge import message_text
from room_context import current_room, primary_room

folder = Path.home() / ".config/talk-opencode"


def save(path, data):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")
    temporary.chmod(0o600)
    os.replace(temporary, path)


def cloud_api():
    config = json.loads((folder / "config.json").read_text())
    credentials = json.loads(
        (Path.home() / ".config/talk-nextcloud/credentials.json")
        .read_text()
    )
    if (
        config["allowed_actor"] != "users/Sergey"
        or credentials["username"] != "opencode"
    ):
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

    token = base64.b64encode(
        (
            credentials["username"] + ":" +
            credentials["app_password"]
        ).encode("utf-8")
    ).decode("ascii")

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        room_bridge.NoRedirect(),
    )

    def api(method, room):
        request = urllib.request.Request(
            base + "/ocs/v2.php/apps/spreed/api/v4/room/"
            + urllib.parse.quote(room, safe="") + "?format=json",
            method=method,
            headers={
                "Authorization": "Basic " + token,
                "OCS-APIRequest": "true",
                "Accept": "application/json",
            },
        )
        with opener.open(request, timeout=30) as response:
            result = json.load(response)["ocs"]
        code = int(result["meta"]["statuscode"])
        if code != 100 and not 200 <= code < 300:
            raise RuntimeError("OCSStatus_" + str(code))
        return result["data"]

    return api


def validate_target(token, api):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token):
        raise RuntimeError("InvalidToken")
    if token == primary_room():
        raise RuntimeError("PrimaryRoomProtected")
    if token == current_room():
        raise RuntimeError("UseAnotherRoom")

    registry = json.loads((folder / "rooms.json").read_text())
    if token not in registry["rooms"]:
        raise RuntimeError("RoomNotManaged")

    state = json.loads(
        (folder / "sessions" / (token + ".json")).read_text()
    )
    if state.get("pending"):
        raise RuntimeError("TargetSessionPending")

    request_path = folder / "room-requests" / (token + ".json")
    if request_path.exists():
        request = json.loads(request_path.read_text())
        if request.get("status") in ("executing", "needs_attention"):
            raise RuntimeError("TargetHasUnfinishedOperation")

    room = api("GET", token)
    if room.get("type") != 2:
        raise RuntimeError("OnlyPrivateGroupRooms")
    if room.get("canDeleteConversation") is not True:
        raise RuntimeError("DeletionNotAllowed")
    if room.get("breakoutRoomMode") not in (
        None, "", "not-configured", 0
    ):
        raise RuntimeError("BreakoutRoomsProtected")

    return room, state, registry


def acquire(stack, lock):
    if not lock.acquire(blocking=False):
        raise RuntimeError("OperationBusy")
    stack.callback(lock.release)


def list_managed_rooms(send):
    if not room_bridge.command_lock.acquire(blocking=False):
        send("Операция с беседой уже выполняется. Дождись результата.")
        return

    try:
        registry_path = folder / "rooms.json"
        registry = (
            json.loads(registry_path.read_text())
            if registry_path.exists() else {"rooms": []}
        )
        extra = registry.get("rooms")
        if not isinstance(extra, list):
            raise RuntimeError("InvalidRegistry")

        tokens = [primary_room()] + extra
        if any(
            not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token)
            for token in tokens
        ):
            raise RuntimeError("InvalidRoomToken")

        tokens = list(dict.fromkeys(tokens))
        api = cloud_api()
        rows = []

        for token in tokens:
            try:
                room = api("GET", token)
                name = room.get("name") or room.get("displayName")
                if not isinstance(name, str) or not name.strip():
                    name = "(без названия)"
                name = " ".join(name.split())[:200]
                rows.append((name, token))
            except Exception as error:
                reason = (
                    "HTTP_" + str(error.code)
                    if isinstance(error, urllib.error.HTTPError)
                    else type(error).__name__
                )
                print("RoomList:", reason, flush=True)
                rows.append(("(название недоступно)", token))

        rows.sort(key=lambda row: (row[0].casefold(), row[1]))

        chunk = []
        length = 0
        for name, token in rows:
            line = name + " " + token
            if chunk and length + 1 + len(line) > 2800:
                send("\n".join(chunk))
                chunk = []
                length = 0
            length += len(line) + (1 if chunk else 0)
            chunk.append(line)

        if chunk:
            send("\n".join(chunk))
        else:
            send("Нет бесед для отображения.")

    except Exception as error:
        print("RoomList:", type(error).__name__, flush=True)
        send(
            "Не удалось получить список бесед. "
            "Проверь журнал адаптера. Ничего не изменено."
        )
    finally:
        room_bridge.command_lock.release()


def handle(event, send):
    text = message_text(event)
    if not isinstance(text, str):
        return
    text = text.strip()

    if text == "!беседы":
        return list_managed_rooms(send)

    prefix = "!беседа удалить"
    if not (
        text == prefix
        or text.startswith(prefix + " ")
        or text.startswith(prefix + "-")
    ):
        return room_bridge.handle(event, send)

    record = None
    record_path = None

    try:
        with ExitStack() as stack:
            acquire(stack, room_bridge.command_lock)

            directory = folder / "room-deletions"
            directory.mkdir(mode=0o700, exist_ok=True)
            record_path = directory / (current_room() + ".json")

            if record_path.exists():
                record = json.loads(record_path.read_text())

            if record and record.get("status") in (
                "executing", "needs_attention"
            ):
                send(
                    "Предыдущее удаление требует проверки. "
                    "Повторная операция заблокирована."
                )
                return

            if text == "!беседа удалить-отмена":
                if record and record.get("status") == "awaiting":
                    record["status"] = "cancelled"
                    save(record_path, record)
                    send("Удаление отменено.")
                else:
                    send("Нет удаления, ожидающего подтверждения.")
                return

            confirmation = "!беседа удалить-подтвердить "
            if text.startswith(confirmation):
                code = text[len(confirmation):].strip()
                if (
                    not record
                    or record.get("status") != "awaiting"
                    or not hmac.compare_digest(code, record["code"])
                ):
                    send("Нет подходящего запроса или неверный код.")
                    return
                if time.time() > record["expires"]:
                    record["status"] = "expired"
                    save(record_path, record)
                    send("Подтверждение истекло. Запроси удаление заново.")
                    return

                acquire(stack, bridge.busy)
                acquire(stack, mail_bridge.mail_lock)

                filesystem_lock = stack.enter_context(
                    (folder / ".room-create.lock").open("a")
                )
                fcntl.flock(
                    filesystem_lock,
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )

                api = cloud_api()
                token = record["target"]
                room, state, registry = validate_target(token, api)

                if (
                    room.get("name") != record["name"]
                    or str(room.get("id")) != record["room_id"]
                    or state["session_id"] != record["session_id"]
                ):
                    raise RuntimeError("TargetChanged")

                record["status"] = "executing"
                record["phase"] = "disable_route"
                save(record_path, record)

                registry["rooms"] = [
                    r for r in registry["rooms"] if r != token
                ]
                save(folder / "rooms.json", registry)

                record["phase"] = "delete_request_started"
                save(record_path, record)
                api("DELETE", token)

                record["phase"] = "archive_local_state"
                save(record_path, record)

                archive = (
                    directory / (token + "-" + record["code"])
                )
                archive.mkdir(mode=0o700)

                source = folder / "sessions" / (token + ".json")
                os.replace(source, archive / "session.json")

                selection = folder / "mail-folders" / (token + ".json")
                if selection.exists():
                    os.replace(selection, archive / "mail-folder.json")

                record["status"] = "deleted"
                record["phase"] = "done"
                save(record_path, record)

                send(
                    "Беседа удалена для всех участников: "
                    + record["name"] + "\n"
                    "Комната исключена из адаптера.\n"
                    "Локальное состояние перенесено в архив.\n"
                    "История сессии OpenCode сохранена."
                )
                return

            if not text.startswith(prefix + " "):
                send(
                    "Удаление: !беседа удалить ТОКЕН\n"
                    "Выполняй из другой беседы.\n"
                    "Исходная беседа защищена."
                )
                return

            token = text[len(prefix):].strip()
            api = cloud_api()
            room, state, registry = validate_target(token, api)

            record = {
                "status": "awaiting",
                "target": token,
                "name": room.get("name", ""),
                "room_id": str(room["id"]),
                "session_id": state["session_id"],
                "code": secrets.token_hex(4),
                "expires": time.time() + 600,
            }
            save(record_path, record)

            send(
                "Удалить беседу для ВСЕХ участников?\n"
                "Название: " + record["name"] + "\n"
                "Токен: " + token + "\n"
                "История OpenCode останется сохранённой.\n\n"
                "Подтверждение в течение 10 минут:\n"
                "!беседа удалить-подтвердить " + record["code"] +
                "\n\nОтмена: !беседа удалить-отмена"
            )

    except Exception as error:
        if record and record.get("status") == "executing":
            record["status"] = "needs_attention"
            try:
                save(record_path, record)
            except Exception:
                pass

        reason = (
            str(error) if isinstance(error, RuntimeError)
            else type(error).__name__
        )
        if isinstance(error, urllib.error.HTTPError):
            reason = "HTTP_" + str(error.code)

        print("RoomDelete:", reason, flush=True)
        send(
            "Удаление не завершено: " + reason + ".\n"
            "Если запрос удаления уже отправлялся, не повторяй "
            "операцию вслепую: требуется проверка состояния."
        )
