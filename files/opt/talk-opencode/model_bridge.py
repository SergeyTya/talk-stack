from contextlib import ExitStack
from pathlib import Path
import base64
import json
import urllib.parse
import urllib.request

import bridge
import mail_bridge
import room_bridge
from delete_room_bridge import handle as previous_handle
from bridge import message_text
from model_profiles import PROFILES, profile_name, same_model
from room_context import session_path

folder = Path.home() / '.config/talk-opencode'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def session_api():
    password = (folder / 'api-password').read_text().strip()
    if not password:
        raise RuntimeError('EmptyAPIPassword')

    authorization = base64.b64encode(
        ('opencode:' + password).encode()
    ).decode()

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
    )

    def api(method, path, payload=None):
        request = urllib.request.Request(
            'http://127.0.0.1:49374' + path,
            method=method,
            data=(
                None if payload is None
                else json.dumps(payload).encode()
            ),
            headers={
                'Authorization': 'Basic ' + authorization,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
        )
        with opener.open(request, timeout=30) as response:
            body = response.read()
            return json.loads(body) if body else {}

    return api


def acquire(stack, lock):
    if not lock.acquire(blocking=False):
        raise RuntimeError('OperationBusy')
    stack.callback(lock.release)


def describe(selected):
    name = profile_name(selected) or 'неизвестный профиль'
    return (
        name + ' — '
        + str(selected.get('providerID', '?')) + '/'
        + str(selected.get('id', '?'))
    )


def handle(event, send):
    text = message_text(event)
    if not isinstance(text, str):
        return
    text = text.strip()

    if text == '!модели':
        send(
            'Профили моделей:' + chr(10)
            + chr(10).join(
                name + ' — '
                + reference['providerID'] + '/'
                + reference['id']
                for name, reference in PROFILES.items()
            )
            + chr(10) + chr(10)
            + 'Текущая модель: !модель' + chr(10)
            + 'Переключение: !модель flash | pro | local' + chr(10)
            + 'Меняется только текущая беседа.' + chr(10)
            + 'Thinking для DeepSeek: !thinking; режимы: off, low, high, max.' + chr(10)
            + 'Thinking сохраняется только между Flash/Pro. При переходе local ↔ DeepSeek используется режим целевой модели по умолчанию.'
        )
        return

    if not (text == '!модель' or text.startswith('!модель ')):
        return previous_handle(event, send)

    argument = text[len('!модель'):].strip().lower()

    if argument and argument not in PROFILES:
        send('Неизвестный профиль. Доступны: flash, pro, local.')
        return

    try:
        api = session_api()

        if not argument:
            state = json.loads(session_path().read_text())
            sid = urllib.parse.quote(state['session_id'], safe='')
            session = api('GET', '/api/session/' + sid)['data']
            send('Модель этой беседы: ' + describe(
                session.get('model') or {}
            ))
            return

        with ExitStack() as stack:
            acquire(stack, room_bridge.command_lock)
            acquire(stack, bridge.busy)
            acquire(stack, mail_bridge.mail_lock)

            state = json.loads(session_path().read_text())
            if state.get('pending'):
                send(
                    'Переключение отменено: предыдущий запрос '
                    'имеет неопределённый статус.'
                )
                return

            sid = urllib.parse.quote(state['session_id'], safe='')
            path = '/api/session/' + sid
            session = api('GET', path)['data']
            before = session.get('model') or {}

            if session.get('permissions') != bridge.rules:
                send(
                    'Переключение отменено: разрешения сессии '
                    'отличаются от ожидаемых.'
                )
                return

            if profile_name(before) is None:
                send(
                    'Переключение отменено: текущая модель '
                    'не входит в разрешённые профили.'
                )
                return

            from thinking_bridge import target_for_model, same_selection
            target = target_for_model(api, before, PROFILES[argument])
            if same_model(before, target):
                send('Уже выбрана: ' + describe(before))
                return

            try:
                api('POST', path + '/model', {'model': target})
                verified = api('GET', path)['data']
                after = verified.get('model') or {}

                if not same_selection(after, target):
                    raise RuntimeError('ModelVerificationFailed')
                if verified.get('permissions') != bridge.rules:
                    raise RuntimeError('PermissionsChanged')

            except Exception as error:
                print(
                    'ModelSwitch:', type(error).__name__,
                    flush=True,
                )
                try:
                    current = api('GET', path)['data']
                    if current.get('model') != before:
                        api(
                            'POST',
                            path + '/model',
                            {'model': before},
                        )
                    restored = api('GET', path)['data']
                    if restored.get('model') != before:
                        raise RuntimeError('RollbackFailed')
                    if restored.get('permissions') != bridge.rules:
                        raise RuntimeError('PermissionsMismatch')
                except Exception as rollback_error:
                    print(
                        'ModelRollback:',
                        type(rollback_error).__name__,
                        flush=True,
                    )
                    send(
                        'Не удалось подтвердить переключение '
                        'или восстановление. Проверь !модель '
                        'и журнал адаптера. Не повторяй вслепую.'
                    )
                    return

                send(
                    'Переключение не выполнено. '
                    'Прежняя модель восстановлена.'
                )
                return

            send(
                'Модель этой беседы: ' + describe(after)
                + chr(10)
                + 'Сессия и её история сохранены. '
                + 'Разрешения инструментов не изменены.'
            )

    except Exception as error:
        reason = (
            str(error)
            if isinstance(error, RuntimeError)
            else type(error).__name__
        )
        print('ModelCommand:', reason, flush=True)

        if reason == 'OperationBusy':
            send(
                'Сейчас выполняется задание или операция. '
                'Дождись завершения и повтори переключение.'
            )
        else:
            send(
                'Не удалось выполнить команду модели. '
                'Проверь журнал адаптера.'
            )


# THINKING_COMMANDS_V1: retain the existing dispatch chain.
_model_commands_handle = handle

def handle(event, send):
    text = message_text(event)
    parts = text.strip().split(maxsplit=1) if isinstance(text, str) else []
    if parts and parts[0] == '!thinking':
        from thinking_bridge import handle as handle_thinking
        return handle_thinking(event, send)
    return _model_commands_handle(event, send)


# SESSION_RESET_V1: retain the existing dispatch chain.
_session_reset_previous_handle = handle

def handle(event, send):
    text = message_text(event)
    parts = text.strip().split(maxsplit=1) if isinstance(text, str) else []
    if parts and parts[0] == '!сброс':
        from reset_bridge import handle as handle_reset
        return handle_reset(event, send)
    return _session_reset_previous_handle(event, send)
