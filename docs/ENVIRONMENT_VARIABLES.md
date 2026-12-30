# Переменные окружения

Сверено по обращениям к конфигурации в исходном коде 2026-11-11. Изменения учтены по `ffa5940` от 24 декабря 2026 года.
Таблица ниже содержит **значения по умолчанию в коде**, а не секреты и не
эффективное окружение production. При проверке реальные `.env` не читались.

## Источники и приоритет

Django читает process environment и локальный `.env` через python-decouple;
переменная процесса имеет приоритет. В обычных тестах `get_runtime_config`
для критичных DB/секретных значений читает только `os.environ`, а не `.env`.
`config.test_settings` задаёт отдельную SQLite и тестовое хранилище.

Production использует **один `.env.prod`**. Compose передаёт его контейнерам
и подставляет `POSTGRES_DB/USER/PASSWORD` в `DB_NAME/USER/PASSWORD` приложений.
`DB_HOST=db`, `DB_PORT=5432` заданы в Compose. Источник interpolation задаётся
контроллером через `--env-file`; для ручных shell-скриптов может понадобиться
экспорт переменных. Смотрите [точную команду Compose](DEPLOYMENT.md).
Старый отдельный `.env.prod.db` текущим production Compose не используется.

При `DEBUG=False` startup проверяет `SECRET_KEY`, `DB_NAME`, `DB_USER`,
`DB_PASSWORD`, `ALLOWED_HOSTS`. DB-поля и ALLOWED_HOSTS должны присутствовать
в окружении процесса. Dev fallback SECRET_KEY не годится для production.
Непустой DB_NAME выбирает PostgreSQL; пустой — SQLite.

## Параметры, которые читает Python

| Переменная | Назначение | Default в коде | Преобразование | Источник |
|---|---|---|---|---|
| `SECRET_KEY` | Подпись Django | `небезопасная dev-заглушка` | `строка` | [config/settings.py:25](../config/settings.py#L25) |
| `DEBUG` | Режим разработки | `True` | `bool` | [config/settings.py:26](../config/settings.py#L26) |
| `ALLOWED_HOSTS` | Разрешённые Host | `localhost,127.0.0.1` | `Csv()` | [config/settings.py:27](../config/settings.py#L27) |
| `SECRET_KEY_FALLBACKS_JSON` | JSON-массив прежних ключей для плановой ротации | `[]` | `строка` | [config/settings.py:43](../config/settings.py#L43) |
| `SENTRY_DSN` | Подключение Sentry | `пусто` | `строка` | [config/settings.py:106](../config/settings.py#L106) |
| `SENTRY_RELEASE` | Метка релиза Sentry | `unknown` | `строка` | [config/settings.py:136](../config/settings.py#L136) |
| `DB_NAME` | Пусто → SQLite, иначе PostgreSQL | `пусто` | `строка` | [config/settings.py:254](../config/settings.py#L254) |
| `DB_USER` | Роль PostgreSQL | `postgres` | `строка` | [config/settings.py:261](../config/settings.py#L261) |
| `DB_PASSWORD` | Пароль роли | `пусто` | `строка` | [config/settings.py:262](../config/settings.py#L262) |
| `DB_HOST` | Адрес PostgreSQL | `localhost` | `строка` | [config/settings.py:263](../config/settings.py#L263) |
| `DB_PORT` | Порт PostgreSQL | `5432` | `строка` | [config/settings.py:264](../config/settings.py#L264) |
| `BACKUP_BASE_DIR` | Базовый каталог поиска копий приложением | `пусто` | `строка` | [config/settings.py:325](../config/settings.py#L325) |
| `BACKUP_DB_DIR` | Явный каталог DB-копий для приложения | `пусто` | `строка` | [config/settings.py:326](../config/settings.py#L326) |
| `BACKUP_MEDIA_DIR` | Явный каталог media-копий для приложения | `пусто` | `строка` | [config/settings.py:327](../config/settings.py#L327) |
| `CELERY_BROKER_URL` | Broker фоновых задач | `redis://localhost:6379/0` | `строка` | [config/settings.py:333](../config/settings.py#L333) |
| `CELERY_RESULT_BACKEND` | Хранилище результатов Celery | `redis://localhost:6379/0` | `строка` | [config/settings.py:335](../config/settings.py#L335) |
| `EMAIL_BACKEND` | Общая Django-почта, отдельно от communications | `django.core.mail.backends.console.EmailBackend` | `строка` | [config/settings.py:347](../config/settings.py#L347) |
| `EMAIL_HOST` | SMTP общей Django-почты | `smtp.gmail.com` | `строка` | [config/settings.py:349](../config/settings.py#L349) |
| `EMAIL_PORT` | SMTP-порт Django | `587` | `int` | [config/settings.py:350](../config/settings.py#L350) |
| `EMAIL_USE_TLS` | STARTTLS общей Django-почты | `True` | `bool` | [config/settings.py:351](../config/settings.py#L351) |
| `EMAIL_HOST_USER` | Django SMTP login | `пусто` | `строка` | [config/settings.py:352](../config/settings.py#L352) |
| `EMAIL_HOST_PASSWORD` | Django SMTP password | `пусто` | `строка` | [config/settings.py:353](../config/settings.py#L353) |
| `DIGITAL_EMPLOYEES_ENABLED` | Просмотр Билли и новых взносов для активных пользователей. [Права согласования по кластерам](BILLY.md) проверяются отдельно | `False` | `bool` | [config/settings.py](../config/settings.py) |
| `COMMUNICATIONS_EMAIL_ENABLED` | Включить бизнес-отправку | `False` | `bool` | [config/settings.py:363](../config/settings.py#L363) |
| `COMMUNICATIONS_DEFAULT_ACCOUNT` | Код основного MailAccount | `billing` | `строка` | [config/settings.py:366](../config/settings.py#L366) |
| `COMMUNICATIONS_SMTP_HOST` | SMTP бизнес-писем | `пусто` | `строка` | [config/settings.py:368](../config/settings.py#L368) |
| `COMMUNICATIONS_SMTP_PORT` | SMTP-порт бизнес-писем | `465` | `int` | [config/settings.py:369](../config/settings.py#L369) |
| `COMMUNICATIONS_SMTP_USE_TLS` | STARTTLS; не включать вместе с SSL | `False` | `bool` | [config/settings.py:371](../config/settings.py#L371) |
| `COMMUNICATIONS_SMTP_USE_SSL` | Implicit TLS; не включать вместе с STARTTLS | `True` | `bool` | [config/settings.py:374](../config/settings.py#L374) |
| `COMMUNICATIONS_SMTP_USERNAME` | SMTP login бизнес-писем | `пусто` | `строка` | [config/settings.py:376](../config/settings.py#L376) |
| `COMMUNICATIONS_SMTP_PASSWORD` | SMTP password бизнес-писем | `пусто` | `строка` | [config/settings.py:377](../config/settings.py#L377) |
| `COMMUNICATIONS_FROM_EMAIL` | Адрес отправителя; fallback на SMTP username | `пусто` | `строка` | [config/settings.py:378](../config/settings.py#L378) |
| `COMMUNICATIONS_FROM_NAME` | Отображаемое имя отправителя | `пусто` | `строка` | [config/settings.py:379](../config/settings.py#L379) |
| `COMMUNICATIONS_MESSAGE_ID_DOMAIN` | Домен Message-ID; fallback из адреса отправителя | `пусто` | `строка` | [config/settings.py:381](../config/settings.py#L381) |
| `COMMUNICATIONS_ATTACHMENT_MAX_SIZE_MB` | Максимум МБ на одно вложение | `10` | `int` | [config/settings.py:384](../config/settings.py#L384) |
| `COMMUNICATIONS_SEND_TIMEOUT` | SMTP timeout в секундах | `30` | `int` | [config/settings.py:387](../config/settings.py#L387) |
| `COMMUNICATIONS_BCC_EMAILS` | BCC через запятую/точку с запятой | `пусто` | `строка` | [config/settings.py:393](../config/settings.py#L393) |
| `COMMUNICATIONS_RESTRICT_TO_SUPERUSER` | Ограничить UI отправки суперпользователями | `True` | `bool` | [config/settings.py:397](../config/settings.py#L397) |
| `BILLING_AUTO_UPDATE_TASK_ON_EMAIL_SENT` | Продвигать статус задачи после sent | `True` | `bool` | [config/settings.py:404](../config/settings.py#L404) |
| `SECURE_SSL_REDIRECT` | HTTPS redirect в Django | `True` | `bool` | [config/settings.py:524](../config/settings.py#L524) |
| `SECURE_HSTS_SECONDS` | HSTS Django, секунды | `31536000` | `int` | [config/settings.py:539](../config/settings.py#L539) |
| `FLOW_HANDOFF_ENABLED` | Включить UI перехода из InsFlow | `False` | `bool` | [config/settings.py:580](../config/settings.py#L580) |
| `FLOW_SERVICE_TOKEN` | Общий служебный Bearer-токен InsFlow | `пусто` | `строка` | [config/settings.py:581](../config/settings.py#L581) |
| `FLOW_ZS_BASE_URL` | Сервер источника сводов | `https://zs.insflow.ru` | `строка` | [config/settings.py:582](../config/settings.py#L582) |
| `TELEGRAM_BOT_TOKEN` | Доступ к боту | `пусто` | `строка` | [apps/core/notifications.py:180](../apps/core/notifications.py#L180) |
| `TELEGRAM_CHAT_ID` | Чат получателя | `пусто` | `строка` | [apps/core/notifications.py:181](../apps/core/notifications.py#L181) |
| `TELEGRAM_ENABLED` | Включить Telegram | `False` | `bool` | [apps/core/notifications.py:182](../apps/core/notifications.py#L182) |
| `TELEGRAM_SOCKS5_PROXY` | SOCKS5 host:port для Python и bash | `пусто` | `строка` | [apps/core/notifications.py:183](../apps/core/notifications.py#L183) |
| `VK_COMMUNITY_TOKEN` | Токен сообщества VK | `пусто` | `строка` | [apps/core/notifications.py:361](../apps/core/notifications.py#L361) |
| `VK_USER_ID` | Получатель VK | `пусто` | `строка` | [apps/core/notifications.py:362](../apps/core/notifications.py#L362) |
| `VK_ENABLED` | Включить VK | `False` | `bool` | [apps/core/notifications.py:363](../apps/core/notifications.py#L363) |
| `TELEGRAM_ERROR_RATE_LIMIT` | Общий часовой лимит Python-алертов | `10` | `int` | [apps/core/telegram_handler.py:71](../apps/core/telegram_handler.py#L71) |
| `TELEGRAM_ERROR_MESSAGE_LIMIT` | Бюджет текста ошибки, символы | `500` | `int` | [apps/core/telegram_handler.py:74](../apps/core/telegram_handler.py#L74) |
| `TELEGRAM_EXCEPTION_MESSAGE_LIMIT` | Бюджет исключения, символы | `700` | `int` | [apps/core/telegram_handler.py:77](../apps/core/telegram_handler.py#L77) |
| `TELEGRAM_TRACEBACK_LIMIT` | Бюджет traceback, символы | `2500` | `int` | [apps/core/telegram_handler.py:80](../apps/core/telegram_handler.py#L80) |
| `TELEGRAM_MESSAGE_LIMIT` | Консервативный бюджет Telegram-сообщения | `3900` | `int` | [apps/core/telegram_handler.py:84](../apps/core/telegram_handler.py#L84) |

Часть defaults вычисляется дополнительно: FROM_EMAIL почтового контура может
подставиться из SMTP username; домен Message-ID — из адреса отправителя.
`SECRET_KEY_FALLBACKS_JSON` должен быть JSON-массивом непустых строк.
Почтовые флаги и их эффекты описаны в
[EMAIL_COMMUNICATIONS_SETUP.md](EMAIL_COMMUNICATIONS_SETUP.md), уведомления —
в [NOTIFICATIONS_PIPELINE.md](NOTIFICATIONS_PIPELINE.md).

## Билли и тесты Flow

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DIGITAL_EMPLOYEES_ENABLED` | `False` | [Раздел Билли](BILLY.md), bool через Django settings |
| `BILLY_ADDRESS_REVIEW` | `1` | [Сверка адресов](../apps/billing/observer/addresses.py) по HTTPS для суперпользователя |
| `BILLY_HANDOVER_ENABLED` | `1` | [Подсказки и подготовка передачи](../apps/billing/observer/handover.py) |
| `BILLY_ONE_REPLY_FILE` | Без значения в Python | [Разовый допуск](DEPLOYMENT.md#разовая-проверка-ответа). Override задаёт web путь `/etc/flow-one-reply/approval.json` |
| `FLOW_POSTGRES_TESTS` | Выключено | `1` для [тестов блокировок](../tests/README.md#блокировки-flow-на-postgresql) с отдельными `FLOW_POSTGRES_NAME/USER/PASSWORD/HOST/PORT` |

Параметры `BILLY_*` читаются непосредственно из окружения процесса.
Два переключателя принимают для включения ровно строку `1`. Само наличие
пути к файлу не подтверждает допуск.

## Параметры Compose, bash и CI

| Переменная | Назначение / значение по умолчанию | Источник |
|---|---|---|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Инициализация PostgreSQL и маппинг в `DB_*`; реальные значения задаёт администратор | [Compose](../docker-compose.prod.yml), [пример](../.env.prod.example) |
| `DEPLOY_SSH_PRIVATE_KEY` | Отдельный приватный ключ CI | [workflow](../.github/workflows/deploy.yml) |
| `DEPLOY_SSH_KNOWN_HOSTS` | Проверенная host key с alias `onlinepolis-production` | [workflow](../.github/workflows/deploy.yml) |
| `DROPLET_HOST` | Адрес сервера | [workflow](../.github/workflows/deploy.yml) |
| `SSH_PORT` | SSH-порт, default `22` | [workflow](../.github/workflows/deploy.yml) |
| `TELEGRAM_UPLOAD_FILES` | Загружать файлы bash-библиотекой, default `true` | [telegram-config.sh](../scripts/telegram-config.sh) |
| `TELEGRAM_MAX_FILE_SIZE` | Лимит bash-загрузки Telegram, default `45` МБ | [telegram-config.sh](../scripts/telegram-config.sh) |

Токены, получатели и SOCKS5 общие с Python-параметрами выше.
Установка доступа CI — в [SECURITY.md](SECURITY.md).

## Параметры бэкапов

Источники — [backup-db-telegram.sh](../scripts/backup-db-telegram.sh),
[backup-media-telegram.sh](../scripts/backup-media-telegram.sh) и
[backup-status.sh](../scripts/backup-status.sh).

| Переменная | Default / смысл |
|---|---|
| `BACKUP_DIR` | `~/insurance_broker_backups/database` для БД, `~/insurance_broker_backups/media` для media |
| `DB_CONTAINER`, `DB_NAME`, `DB_USER` | Для host-скрипта БД: `insurance_broker_db`, `insurance_broker_prod`, `postgres`; это отдельные defaults от Django |
| `MEDIA_VOLUME` | `insurance_broker_media_volume` |
| `MIN_BACKUP_BYTES` | `10240`: нижняя граница размера сжатого DB-дампа |
| `RETENTION_DAYS` | `30` для БД, `28` для media |
| `MIN_RETAINED_BACKUPS` | `5` для БД, `4` для media независимо от возраста |
| `PRINT_ONLY` | `false`; `true` включает просмотр действий cleanup без удаления |
| `DB_REQUIRED_STAGES`, `MEDIA_REQUIRED_STAGES` | Обязательные этапы конкретного типа; fallback на `REQUIRED_STAGES` |
| `REQUIRED_STAGES` | Общий fallback, при отсутствии — `created,verified` |

Процедуры проверки, retention и восстановления остаются в
[BACKUP_RESTORE.md](BACKUP_RESTORE.md).

Bash-библиотека уведомлений сама загружает `.env.prod`, затем `.env`, а затем
применяет defaults. Если существуют оба файла, значения из `.env` загружаются
последними. Внешний shell override одноимённого параметра также может быть
перезаписан файлом: это не тот же приоритет, что у python-decouple.
Не делайте вывод об отключении отправки только по env-префиксу команды.

## Что не настраивается одноимённой env-переменной

В текущем settings.py не читаются одноимённые env-переменные:
`DEFAULT_FROM_EMAIL`, `LOG_LEVEL`, `STATIC_ROOT`, `MEDIA_ROOT`, `STATIC_URL`,
`MEDIA_URL`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`,
`SECURE_HSTS_INCLUDE_SUBDOMAINS`, `SECURE_HSTS_PRELOAD`, `X_FRAME_OPTIONS` и
другие фиксированные security-параметры. Примеры `.env.example` и
`.env.prod.example` очищены от таких неработающих переключателей.
Эффективное значение фиксированных параметров задаёт Python
или Nginx. Запись в `.env` без обращения из кода ничего не переключает.

`ALLIANCE_BACKUP_MANAGER_ID` и `ALLIANCE_BRANCH_EXTRA_EMAILS` — константы
settings.py, не env. `EMAIL_USE_LOCALTIME=True` также задано в коде.
`EMAIL_*` Django и `COMMUNICATIONS_*` — разные почтовые контуры.

## Применение изменений

Не выводите секреты для проверки. Изменение `.env.prod` требует пересоздания
app-контейнеров: restart не заменяет их environment. Порядок, смена пароля
существующей роли PostgreSQL и временные fallback keys описаны в
[SECRETS_ROTATION.md](SECRETS_ROTATION.md). Обычный CI-релиз не редактирует env.
