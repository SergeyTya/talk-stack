from contextvars import ContextVar
from pathlib import Path
import json
import re

folder = Path.home() / ".config/talk-opencode"
room_context = ContextVar("talk_room", default=None)

def checked_room(room):
    if not isinstance(room, str):
        raise ValueError("Invalid room")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", room):
        raise ValueError("Invalid room")
    return room

def primary_room():
    config = json.loads(
        (folder / "config.json").read_text(encoding="utf-8")
    )
    return checked_room(config["room"])

def allowed_rooms():
    primary = primary_room()
    path = folder / "rooms.json"
    if not path.exists():
        return {primary}
    data = json.loads(path.read_text(encoding="utf-8"))
    rooms = data["rooms"]
    if not isinstance(rooms, list):
        raise ValueError("Invalid room registry")
    return {primary} | {checked_room(room) for room in rooms}

def current_room():
    room = room_context.get()
    if room is None:
        raise RuntimeError("Missing room context")
    return checked_room(room)

def session_path():
    room = current_room()
    if room == primary_room():
        return folder / "session.json"
    return folder / "sessions" / (room + ".json")

def mail_selection_path():
    room = current_room()
    if room == primary_room():
        return Path.home() / ".config/talk-mail/folder.json"
    return folder / "mail-folders" / (room + ".json")
