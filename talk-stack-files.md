# talk-stack: справка по файлам, скриптам и конфигам

Состояние на 2 декабря 2026. Источник: ветка `main` репозитория `SergeyTya/talk-stack` (`manifest.txt`, `meta.json`, `server.md`, `adapter.py`, `bridge.py`, `cancel_control.py`, `image_outbox.py`).

> Файлы, помеченные знаком `*`, целиком не читались. Их описание выведено из имени, импортов в `adapter.py` / `bridge.py` и из `server.md`. Перед правками сверяйся с кодом.

## 1. Структура репозитория

| Путь | Назначение |
|---|---|
| `files/` | Снимок живых файлов хоста: `files/opt/...`, `files/usr/...`, `files/etc/...`, `files/home/...` повторяют пути на сервере |
| `manifest.txt` | Список отслеживаемых путей: `deploy` (разворачивается автоматически), `track` (только снимок и diff), `ignore` (исключения) |
| `meta.json` | Формат `TALKREPO_V1`: владелец, группа, права и SHA-256 каждого файла |
| `tools/talkrepo.py` | Инструмент работы с репозиторием: снимок, сравнение и развёртывание по `manifest.txt` (`deploy --apply`) * |
| `server.md` | Основная справка по функциям агента и командам (заменила PDF от 22.11.2026) |
| `docs/` | Архив: PDF-справка от 22.11.2026 |
| `installers/` | Пусто (`.keep`) |
| `README.md`, `AGENT.md`, `.gitignore` | Краткое описание репозитория, заметки для агента, исключения git * |

Секреты и состояние (`config.json`, `api-password`, `credentials.json`, сессии, комнаты, паспорта, почта, кэши) в репозиторий не входят.

## 2. Мост: `/opt/talk-opencode/*.py`

Владелец `root:talkbot`. Режим 650 или 640. Развёртывается через `deploy`.

### Ядро

| Файл | Назначение |
|---|---|
| `adapter.py` | Точка входа службы `talk-opencode`. HTTP-сервер вебхука Talk (`/health`, `webhook_path`), проверка HMAC-подписи, отправка ответов и реакций в Talk, цепочка обработки команд |
| `bridge.py` | Основная логика задания: правила разрешений OpenCode (запрет по умолчанию, список разрешённых shell-команд), сессии, восстановление после `pending`, сборка запроса, обработка `!паспорт` |
| `model_bridge.py` * | Обработка `!модель` / `!модели`, передаёт задание в `bridge` |
| `model_profiles.py` * | Профили моделей `flash`, `pro`, `local` и проверка допустимой модели сессии |
| `thinking_bridge.py` * | Команда `!thinking` (off, low, high, max) |
| `room_context.py` | Контекст текущей беседы, список разрешённых комнат, путь к файлу сессии комнаты |
| `static_context.py` * | Статический контекст, добавляемый к заданию |

### Служебные команды и функции

| Файл | Назначение |
|---|---|
| `cancel_control.py` | `!стоп`: прерывание сессии через API OpenCode, реестр заданий, подтверждение завершения, снятие блокировки |
| `reset_bridge.py` * | Автосброс сессии перед заданием (по порогу токенов) и ручной сброс |
| `usage_alerts.py` * | Контроль расхода токенов и цветные реакции-кружки (порог из `usage_alerts.json`) |
| `balance_bridge.py` * | `!баланс`: баланс DeepSeek через официальный API |
| `mail_bridge.py` * | `!почта`: чтение Яндекс-почты (только чтение) |
| `room_bridge.py`, `delete_room_bridge.py` | `!беседа`: создание и удаление бесед с подтверждением кодом |
| `project_passport.py` * | `!паспорт`: журнал требований, решений и вопросов проекта, цепочка SHA-256 |
| `image_outbox.py` | Отправка файлов в беседу: проверка типа, размера и подписи, загрузка по WebDAV, шаринг в Talk. Требует `https` в `nextcloud_url` |

### Согласование Python и реакции

| Файл | Назначение |
|---|---|
| `approved_python.py` * | Запросы системного Python с согласованием реакцией 👍 / 👎 |
| `approved_resume.py` * | Автопродолжение задания после выполнения согласованного Python |
| `approval_probe.py` | Проверка и авторизация реакций согласования через API Talk |
| `approval_status_context.py` * | Статусы Python-запросов, добавляемые в задание |
| `approval_trace.py` * | Трассировка событий согласования и отклонённых запросов |
| `system_python_test.py` * | `!python` и восстановление тестов системного Python после перезапуска |
| `talk_reactions.py` * | Постановка и снятие реакций на сообщения |
| `talk_event_progress.py` * | Отслеживание хода выполнения по событиям OpenCode |
| `talk_typing.py` | Индикатор «печатает…» в Talk |
| `talk_archive_tool.py` * | Реализация поиска по истории беседы и скачивания вложений (права `root:root`, 654) |

## 3. Команды в `/usr/local/bin` и `/usr/local/sbin`

| Файл | Назначение |
|---|---|
| `talk-archive` | Поиск по истории беседы и скачивание вложений (`search`, `fetch`), использует `talk_archive_tool.py` |
| `talk-parse` | Разбор DOCX и XLSX: ячейки, формулы, абзацы, таблицы (статусы ok / partial / error) |
| `talk-python` | Запуск Python в песочнице Bubblewrap: без сети, лимиты по времени, CPU, памяти и выводу |
| `talk-python-request` | Запрос на выполнение системного Python через мост с согласованием |
| `talk-send-image` | Отправка файла в беседу через `image_outbox` (PNG, JPEG, PDF, TXT, MD, CSV, JSON, DOCX, XLSX, ZIP) |
| `/usr/local/sbin/talk-stack` | Резервное копирование и восстановление стека (режим 700, только root) |
| `/usr/local/sbin/README-talk-stack.md` | Инструкция к `talk-stack` |
| `/usr/local/libexec/talk-python-test-executor.py` | Исполнитель согласованного системного Python (`track`, без автоматического деплоя) |

## 4. Конфиги и службы

Все файлы отслеживаются (`track`), но не разворачиваются автоматически.

| Файл | Назначение |
|---|---|
| `/etc/systemd/system/talk-opencode.service` | Служба моста (пользователь `talkbot`) |
| `.../talk-opencode.service.d/talkbot.conf` | Параметры запуска от `talkbot` |
| `.../talk-opencode.service.d/opencode.conf` | Привязка к OpenCode |
| `.../talk-opencode.service.d/80-image-outbox.conf` | Права и каталог очереди отправки файлов |
| `/etc/systemd/system/opencode-background.service` | Сервер OpenCode, `127.0.0.1:49374` (oneshot, `active (exited)`) |
| `/etc/systemd/system/talk-python-test-executor.service` | Служба исполнителя согласованного Python |
| `/home/opencode/.config/opencode/opencode.jsonc` | Конфиг OpenCode: провайдеры (DeepSeek, локальный Ollama) и модели |

## 5. Файлы вне репозитория

| Путь | Содержимое |
|---|---|
| `/var/lib/talkbot/.config/talk-opencode/config.json` | `nextcloud_url`, `bot_secret`, `webhook_path`, `allowed_actor`, порт и хост |
| `.../usage_alerts.json` | Пороги расхода токенов (`request_tokens`, `yellow_ratio`, `level_reaction`) |
| `.../api-password` | Пароль API OpenCode |
| `.../session.json`, `sessions/`, `rooms.json`, `passports/` | Сессии, комнаты, паспорта проектов |
| `/var/lib/talkbot/.config/talk-nextcloud/credentials.json` | Учётные данные Nextcloud для моста |
| `/var/lib/talk-image-outbox/` | Очередь отправки файлов |
| `/home/opencode/workspace/` | Общий рабочий каталог агента |
| `/etc/hosts` | Строка `192.168.1.131 sergey-cloud.duckdns.org`, резерв `/etc/hosts.bak-nextcloud` |

## 6. Цепочка обработки сообщения

1. `adapter.py` принимает вебхук, проверяет подпись, отвечает Nextcloud и запускает обработку в потоке.
2. Порядок обработчиков команд: `approved_python`, `system_python_test`, `approval_probe`, `cancel_control`, затем `model_bridge` / `bridge`.
3. `bridge.py` проверяет блокировку, при необходимости делает автосброс, собирает контекст (время, комната, паспорт, статусы Python) и отправляет задание в OpenCode.
4. Ответ, реакции и файлы возвращаются в ту же беседу.
