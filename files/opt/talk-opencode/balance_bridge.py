from pathlib import Path
import json
import threading
import urllib.request
import urllib.error

from bridge import message_text
from mail_bridge import handle as previous_handle

credentials = Path.home() / ".config/talk-deepseek/credentials.json"
balance_lock = threading.Lock()


def get_balance():
    config = json.loads(credentials.read_text(encoding="utf-8"))
    key = config["api_key"]

    request = urllib.request.Request(
        "https://api.deepseek.com/user/balance",
        method="GET",
        headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
        },
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
    )

    with opener.open(request, timeout=20) as response:
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("Unexpected response size")
        result = json.loads(raw)

    available = result.get("is_available")
    if not isinstance(available, bool):
        raise ValueError("Missing availability")

    balances = result.get("balance_infos")
    if not isinstance(balances, list):
        raise ValueError("Missing balance information")

    lines = [
        "Баланс DeepSeek",
        "Доступность API по балансу: " + ("да" if available else "нет"),
    ]

    fields = (
        ("currency", "Валюта"),
        ("total_balance", "Всего доступно"),
        ("granted_balance", "Бонусные средства"),
        ("topped_up_balance", "Средства от пополнений"),
    )

    for balance in balances:
        if not isinstance(balance, dict):
            raise ValueError("Invalid balance entry")
        lines.append("")
        for field, label in fields:
            value = balance.get(field)
            if not isinstance(value, str) or len(value) > 100:
                raise ValueError("Invalid balance field")
            lines.append(f"{label}: {value}")

    if not balances:
        lines.append("Данные по валютам отсутствуют.")

    lines.extend((
        "",
        "Это денежный баланс аккаунта, не количество оставшихся токенов.",
    ))
    return "\n".join(lines)[:6000]


def handle(event, send):
    text = message_text(event)
    if not isinstance(text, str):
        return

    text = text.strip()
    if text == "!":
        send(
            (
            'Команды бота\n'
            '\n'
            'ЗАДАНИЯ\n'
            'Обычный текст — задание выбранной модели через OpenCode.\n'
            '! текст — сообщение игнорируется, модель не вызывается.\n'
            '! — эта подсказка.\n'
            '!стоп — прервать текущее задание этой беседы.\n'
            'Реакции: ⚙️ принято, 😢 дольше 30 с, ✅ готово, ❌ ошибка.\n'
            'Если задание идёт дольше 120 с, бот предупредит и пришлёт ответ сам — не повторяй задание.\n'
            'У каждой беседы своя история, рабочий каталог общий.\n'
            '\n'
            'МОДЕЛИ — для этой беседы\n'
            '!модели — доступные профили.\n'
            '!модель — текущая модель.\n'
            '!модель flash — DeepSeek Flash.\n'
            '!модель pro — DeepSeek Pro.\n'
            '!модель local — локальная Qwen на ПК (Ollama).\n'
            '!thinking — текущий режим рассуждения DeepSeek.\n'
            '!thinking off | low | high | max — выбрать режим.\n'
            '!thinking help — подробнее.\n'
            'При смене модели история сохраняется. Thinking сохраняется между Flash и Pro, после local задай его заново.\n'
            '\n'
            'ПАСПОРТ ПРОЕКТА — агент читает, но не изменяет\n'
            '!паспорт — действующие пункты и вопросы.\n'
            '!паспорт все — включая выполненные и устаревшие.\n'
            '!паспорт добавить ТИП текст — требование, решение, ограничение, задача, вопрос.\n'
            '!паспорт изменить N текст — новая редакция пункта.\n'
            '!паспорт статус N действует | обсуждается | выполнено | устарело\n'
            '!паспорт название текст\n'
            '!паспорт история [N] — журнал изменений.\n'
            '!паспорт проверка — целостность журнала.\n'
            '!паспорт выкл | вкл — не передавать или передавать агенту.\n'
            '!паспорт помощь — подсказка.\n'
            '\n'
            'PYTHON\n'
            'Агент сам запускает Python в песочнице (без сети).\n'
            'Системный Python — только после 👍 на сообщение «СОГЛАСОВАНИЕ PYTHON»; 👎 — отказ, срок 10 минут. После запуска агент продолжает задачу сам.\n'
            '!python запросы — последние запросы и результаты.\n'
            '!python отмена — закрыть ожидающие или остановить выполняющийся.\n'
            '!python закрыть ПОЛНЫЙ_ID — закрыть неопределённый запрос.\n'
            '\n'
            'БЕСЕДЫ\n'
            '!беседы — список: название токен.\n'
            '!беседа Название — запросить создание закрытой беседы.\n'
            '!беседа подтвердить КОД | !беседа отмена\n'
            '!беседа удалить ТОКЕН — запросить удаление (из другой беседы).\n'
            '!беседа удалить-подтвердить КОД | !беседа удалить-отмена\n'
            'Коды действуют 10 минут. Исходная беседа защищена.\n'
            '\n'
            'ПОЧТА — только чтение\n'
            '!почта — меню папок.\n'
            '!почта 1 — INBOX, !почта 2 — _MercatorCharger.\n'
            '!почта список — последние письма выбранной папки.\n'
            '!почта поиск текст — по теме и отправителю среди последних 100 писем.\n'
            '!почта читать ID — прочитать письмо.\n'
            '!почта анализ ID — передать письмо модели.\n'
            '\n'
            'БАЛАНС\n'
            '!баланс — денежный баланс DeepSeek, не остаток токенов.\n'
            '\n'
            'ЧТО АГЕНТ ДЕЛАЕТ ПО ПРОСЬБЕ\n'
            'Ищет в истории беседы и скачивает вложения до 30 МиБ.\n'
            'Читает PDF, сканы (OCR), DOCX, XLSX.\n'
            'Ищет в интернете.\n'
            'Присылает в беседу картинки и файлы: PDF, CSV, DOCX, XLSX, ZIP и другие.\n'
            '\n'
            'Служебные команды выполняются без модели.\n'
            'Не отправляй в чат пароли и API-ключи.'
        )
        )
        return

    if text != "!баланс":
        return previous_handle(event, send)

    if not balance_lock.acquire(blocking=False):
        send("Проверка баланса уже выполняется.")
        return

    try:
        answer = get_balance()
        for start in range(0, len(answer), 3000):
            send(answer[start:start + 3000])
    except urllib.error.HTTPError as error:
        print("Balance: HTTP", error.code, flush=True)
        if error.code == 401:
            send("DeepSeek отклонил API-ключ: HTTP 401.")
        elif error.code == 429:
            send("DeepSeek ограничил частоту запросов. Попробуй позже.")
        else:
            send(f"Не удалось получить баланс: HTTP {error.code}.")
    except Exception as error:
        print("Balance:", type(error).__name__, flush=True)
        send(
            "Не удалось получить баланс DeepSeek. "
            "Проверь подключение и файл с ключом; секреты в журнал не выводятся."
        )
    finally:
        balance_lock.release()
