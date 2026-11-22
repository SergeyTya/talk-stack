"""Per-session DeepSeek thinking selection using verified catalog variants."""
from contextlib import ExitStack
import json
import urllib.parse
from model_profiles import profile_name, same_model
from room_context import session_path

VARIANTS = {'off': 'none', 'low': 'low', 'high': 'high', 'max': 'max'}
KNOWN = set(VARIANTS.values())

def selected_variant(model):
    value = model.get('variant')
    return 'default' if value is None or value == 'default' else value

def same_selection(first, second):
    return same_model(first, second) and selected_variant(first) == selected_variant(second)

def describe_variant(model):
    value = selected_variant(model)
    if value == 'default':
        return 'default — режим по умолчанию OpenCode; явно не выбран'
    if value == 'none':
        return 'off — выключен (variant: none)'
    if value in ('low', 'high', 'max'):
        return value + ' — включён'
    return 'неизвестный вариант; переключение требует проверки'

def catalog_variant(api, reference, variant):
    matches = []
    def visit(value):
        if isinstance(value, dict):
            if same_model(value, reference) and isinstance(value.get('variants'), list):
                matches.append(value)
            for item in value.values():
                if isinstance(item, (dict, list)):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(api('GET', '/api/model'))
    if len(matches) != 1:
        raise RuntimeError('ModelCatalogAmbiguous')
    variants = [v for v in matches[0]['variants'] if isinstance(v, dict) and v.get('id') == variant]
    if len(variants) != 1:
        raise RuntimeError('ThinkingVariantUnavailable')
    item = variants[0]
    body, settings = item.get('body') or {}, item.get('settings') or {}
    if not isinstance(body, dict) or not isinstance(settings, dict):
        raise RuntimeError('ThinkingVariantMappingChanged')
    thinking = body.get('thinking') or {}
    expected = 'disabled' if variant == 'none' else 'enabled'
    if not isinstance(thinking, dict) or thinking.get('type') != expected:
        raise RuntimeError('ThinkingVariantMappingChanged')
    if variant != 'none' and settings.get('reasoningEffort') != variant:
        raise RuntimeError('ThinkingVariantMappingChanged')

def target_for_model(api, before, reference):
    """Preserve explicit thinking only between DeepSeek Flash/Pro."""
    target = dict(reference)
    deepseek_profiles = ('flash', 'pro')
    if (profile_name(before) not in deepseek_profiles
            or profile_name(reference) not in deepseek_profiles):
        return target
    variant = selected_variant(before)
    if variant != 'default' and variant not in KNOWN:
        raise RuntimeError('UnknownThinkingVariant')
    if variant != 'default':
        catalog_variant(api, reference, variant)
        target['variant'] = variant
    return target

def usage():
    return ('Thinking этой беседы: !thinking\n'
            'Переключение: !thinking off | low | high | max\n'
            'off соответствует варианту none.\n'
            'Меняется только текущая беседа; активное задание не прерывается.')

def handle(event, send):
    import bridge
    import mail_bridge
    import room_bridge
    from bridge import message_text
    from model_bridge import session_api, acquire, describe
    text = message_text(event)
    parts = text.strip().split(maxsplit=1) if isinstance(text, str) else []
    if not parts or parts[0] != '!thinking':
        return
    argument = parts[1].strip().lower() if len(parts) == 2 else ''
    if argument in ('help', '?'):
        send(usage())
        return
    if argument == 'none':
        argument = 'off'
    if argument and argument not in VARIANTS:
        send('Неизвестный режим.\n' + usage())
        return
    try:
        api = session_api()
        if not argument:
            state = json.loads(session_path().read_text())
            sid = urllib.parse.quote(state['session_id'], safe='')
            session = api('GET', '/api/session/' + sid)['data']
            model = session.get('model') or {}
            if profile_name(model) not in ('flash', 'pro'):
                send('Команда !thinking поддерживается только для DeepSeek Flash/Pro. Режим локальной модели задаётся отдельно; отсутствие variant не означает выключенное thinking.')
                return
            send('Модель: ' + describe(model) + '\nThinking: ' + describe_variant(model) + '\n\n' + usage())
            return
        with ExitStack() as stack:
            acquire(stack, room_bridge.command_lock)
            acquire(stack, bridge.busy)
            acquire(stack, mail_bridge.mail_lock)
            state = json.loads(session_path().read_text())
            if state.get('pending'):
                send('Thinking не изменён: есть незавершённое задание или неопределённый статус.')
                return
            sid = urllib.parse.quote(state['session_id'], safe='')
            path = '/api/session/' + sid
            session = api('GET', path)['data']
            before = session.get('model') or {}
            if session.get('permissions') != bridge.rules:
                send('Thinking не изменён: разрешения сессии отличаются от ожидаемых.')
                return
            if profile_name(before) not in ('flash', 'pro'):
                send('Thinking не изменён: команда поддерживается только для DeepSeek Flash/Pro.')
                return
            if selected_variant(before) not in KNOWN | {'default'}:
                send('Thinking не изменён: текущий вариант неизвестен. Требуется проверка конфигурации.')
                return
            variant = VARIANTS[argument]
            catalog_variant(api, before, variant)
            target = dict(before)
            target['variant'] = variant
            if same_selection(before, target):
                send('Уже выбрано: ' + describe_variant(before))
                return
            try:
                api('POST', path + '/model', {'model': target})
                verified = api('GET', path)['data']
                after = verified.get('model') or {}
                if not same_selection(after, target):
                    raise RuntimeError('ThinkingVerificationFailed')
                if verified.get('permissions') != bridge.rules:
                    raise RuntimeError('PermissionsChanged')
            except Exception as error:
                print('ThinkingSwitch:', type(error).__name__, flush=True)
                try:
                    current = api('GET', path)['data']
                    if current.get('model') != before:
                        api('POST', path + '/model', {'model': before})
                    restored = api('GET', path)['data']
                    if restored.get('model') != before:
                        raise RuntimeError('ThinkingRollbackFailed')
                    if restored.get('permissions') != bridge.rules:
                        raise RuntimeError('PermissionsMismatch')
                except Exception as rollback_error:
                    print('ThinkingRollback:', type(rollback_error).__name__, flush=True)
                    send('Не удалось подтвердить переключение или восстановление. '
                         'Проверь !thinking, !модель и журнал. Не повторяй вслепую.')
                    return
                send('Переключение thinking не выполнено. Прежняя настройка подтверждена.')
                return
            send('Модель: ' + describe(after) + '\nThinking: ' + describe_variant(after)
                 + '\nСессия, история и разрешения инструментов сохранены.')
    except Exception as error:
        reason = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print('ThinkingCommand:', reason, flush=True)
        if reason == 'OperationBusy':
            send('Сейчас выполняется задание или служебная операция. Thinking не изменён; дождись завершения.')
        elif reason in ('ModelCatalogAmbiguous', 'ThinkingVariantUnavailable', 'ThinkingVariantMappingChanged'):
            send('Thinking не изменён: каталог не подтвердил выбранный режим и его параметры. Требуется проверка.')
        else:
            send('Не удалось выполнить команду thinking. Проверь журнал адаптера.')
