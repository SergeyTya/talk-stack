"""Temporary metadata-only webhook tracing. Never logs message text or signatures."""
import json
from pathlib import Path
FLAG=Path.home()/'.config/talk-opencode/approval-trace.enabled'

def trace_rejected():
    if FLAG.is_file():
        print('Approval trace: webhook rejected: invalid signature',flush=True)

def trace_event(event,config,allowed_rooms):
    if not FLAG.is_file():return
    try:
        actor=event.get('actor') or {};target=event.get('target') or {};obj=event.get('object') or {}
        content=event.get('content')
        def field(value):
            return value[:100] if isinstance(value,str) else value if isinstance(value,(int,bool,type(None))) else '<non-scalar>'
        record={
            'event_type':field(event.get('type')),
            'actor_type':field(actor.get('type')),
            'actor_id':field(actor.get('id')),
            'actor_matches':actor.get('id')==config.get('allowed_actor'),
            'room_allowed':target.get('id') in allowed_rooms(),
            'object_type':field(obj.get('type')),
            'object_name':field(obj.get('name')),
            'message_id':field(obj.get('id')),
            'reaction_type':type(content).__name__,
            'reaction_codepoints':['U+%04X'%ord(c) for c in content[:8]] if isinstance(content,str) else None,
        }
        print('Approval trace: '+json.dumps(record,ensure_ascii=True),flush=True)
    except Exception as error:
        print('Approval trace: metadata error '+type(error).__name__,flush=True)
