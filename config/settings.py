"""
Django settings for insurance_broker project.
"""

from pathlib import Path
from decouple import config, Csv
import json
import sys
import os
import warnings

# Подавляем предупреждения urllib3 о LibreSSL
warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL 1.1.1+")
warnings.filterwarnings("ignore", category=UserWarning, module="urllib3")

# Build paths
BASE_DIR = Path(__file__).resolve().parent.parent
# True для `manage.py test` ("test" в argv) и для любого запуска через pytest
# (модуль pytest всегда находится в sys.modules к моменту импорта settings).
# В тестах все DB_*/секретные значения читаются только из os.environ, минуя .env,
# чтобы локальный .env разработчика не влиял на результаты.
RUNNING_TESTS = "test" in sys.argv or "pytest" in sys.modules

# Security
SECRET_KEY = config("SECRET_KEY", default="django-insecure-change-this-key")
DEBUG = config("DEBUG", default=True, cast=bool)
ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="localhost,127.0.0.1", cast=Csv())


# В тестах читаем критичные значения только из os.environ.
# Это исключает влияние локального .env на unit-тесты настроек.
def get_runtime_config(name, default=""):
    if RUNNING_TESTS:
        return os.environ.get(name, default)
    return config(name, default=default)


def _secret_key_fallbacks():
    """Read optional rotation keys without exposing malformed secret values."""
    message = "SECRET_KEY_FALLBACKS_JSON must be a JSON array of non-empty strings"
    try:
        values = json.loads(
            get_runtime_config("SECRET_KEY_FALLBACKS_JSON", default="[]")
        )
    except (TypeError, ValueError):
        raise ValueError(message) from None
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
        raise ValueError(message)
    return values


SECRET_KEY_FALLBACKS = _secret_key_fallbacks()


def _one_reply_event(event, hint):
    # No request bodies, breadcrumbs, frame locals or spans for the two OAuth views.
    request = event.get("request") or {}
    record = (hint or {}).get("log_record")
    path = getattr(getattr(record, "request", None), "path", "")
    return any(
        ("/digital-employees/billy/" in value and "/one-reply/" in value)
        or "/internal/mail/" in value
        or "apps.flow_mail." in value
        or "/address-book/" in value
        or "apps.address_book." in value
        for value in (request.get("url"), event.get("transaction"), path)
        if isinstance(value, str)
    )


def _sentry_before_send_transaction(event, hint):
    return None if _one_reply_event(event, hint) else event


def _sentry_before_send(event, hint):
    """Drop known noise and preserve other events using Sentry's callback contract."""
    if _one_reply_event(event, hint):
        return None
    exc_info = (hint or {}).get("exc_info")
    if exc_info:
        exc_type, exc_value, _ = exc_info
        if exc_type is not None and exc_type.__name__ in (
            "DisallowedHost",
            "SuspiciousOperation",
            "PermissionDenied",
        ):
            return None

        message = str(exc_value).lower()
        if any(
            noise in message
            for noise in (
                "broken pipe",
                "connection reset by peer",
                "client disconnected",
            )
        ):
            return None

    return event


# Sentry Configuration for Error Monitoring
# В тестах Sentry не инициализируем: иначе ожидаемые logger.exception из
# тестов ошибочных сценариев уходят в боевой проект Sentry (DSN из .env).
SENTRY_DSN = "" if RUNNING_TESTS else config("SENTRY_DSN", default="")
if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.redis import RedisIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[
            DjangoIntegration(
                transaction_style="url",
                middleware_spans=True,
                signals_spans=True,
            ),
            CeleryIntegration(
                monitor_beat_tasks=True,
                propagate_traces=True,
            ),
            RedisIntegration(),
        ],
        # Performance monitoring
        traces_sample_rate=0.1 if not DEBUG else 0.0,
        # Error sampling
        sample_rate=1.0,
        # Send user information (be careful with PII)
        send_default_pii=False,
        # Environment
        environment="production" if not DEBUG else "development",
        # Release tracking
        release=config("SENTRY_RELEASE", default="unknown"),
        # Additional options
        attach_stacktrace=True,
        max_breadcrumbs=50,
        before_send=_sentry_before_send,
        before_send_transaction=_sentry_before_send_transaction,
    )


# Production environment checks
# Check if we're running in production mode (DEBUG=False)
if not DEBUG:
    # Validate required environment variables for production
    required_env_vars = [
        "SECRET_KEY",
        "DB_NAME",
        "DB_USER",
        "DB_PASSWORD",
        "ALLOWED_HOSTS",
    ]
    missing_vars = []

    for var in required_env_vars:
        # Check if the variable is set and not using default values
        if var == "SECRET_KEY":
            if SECRET_KEY == "django-insecure-change-this-key":
                missing_vars.append(var)
        elif var == "ALLOWED_HOSTS":
            allowed_hosts_env = os.environ.get("ALLOWED_HOSTS")
            if not allowed_hosts_env or ALLOWED_HOSTS == ["localhost", "127.0.0.1"]:
                missing_vars.append(var)
        else:
            # Для production-проверки учитываем только переменные окружения процесса.
            value = os.environ.get(var)
            if not value:
                missing_vars.append(var)

    if missing_vars:
        raise ValueError(
            f"Production mode requires the following environment variables to be set: "
            f"{', '.join(missing_vars)}"
        )

    # Ensure DEBUG is explicitly False in production
    if DEBUG:
        raise ValueError("DEBUG must be False in production environment")

# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party apps
    "django_extensions",
    "django_filters",
    "import_export",
    "auditlog",
    "django_celery_beat",
    # Local apps
    "apps.accounts",
    "apps.core",
    "apps.clients",
    "apps.insurers",
    "apps.address_book",
    "apps.policies",
    "apps.communications",
    "apps.flow_mail",
    "apps.reports",
    "apps.analytics",
    "apps.billing",
]

if DEBUG:
    INSTALLED_APPS += ["debug_toolbar"]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "auditlog.middleware.AuditlogMiddleware",
    "apps.accounts.middleware.LoginAttemptMiddleware",  # Validates: Requirements 1.1, 1.5
    "apps.accounts.middleware.PermissionCheckMiddleware",  # Validates: Requirements 3.5, 4.1
]

if DEBUG:
    MIDDLEWARE += ["debug_toolbar.middleware.DebugToolbarMiddleware"]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.accounts.context_processors.user_permissions",  # Validates: Requirements 3.2, 4.2
                "apps.core.context_processors.service_navigation",
                "apps.core.context_processors.footer_status",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Database
db_name = get_runtime_config("DB_NAME", default="")
if db_name:
    # PostgreSQL
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": db_name,
            "USER": get_runtime_config("DB_USER", default="postgres"),
            "PASSWORD": get_runtime_config("DB_PASSWORD", default=""),
            "HOST": get_runtime_config("DB_HOST", default="localhost"),
            "PORT": get_runtime_config("DB_PORT", default="5432"),
        }
    }
else:
    # SQLite (default for development)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# Password validation
# Validates: Requirements 2.1, 2.3, 2.4
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    {"NAME": "apps.accounts.validators.ComplexityPasswordValidator"},
    {"NAME": "apps.accounts.validators.WeakPasswordValidator"},
]

# Internationalization
LANGUAGE_CODE = "ru-ru"
TIME_ZONE = "Europe/Moscow"
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

# Use WhiteNoise only in development, nginx serves static files in production.
# Django 5.1 заменил STATICFILES_STORAGE на STORAGES dict.
if DEBUG:
    _staticfiles_backend = "whitenoise.storage.CompressedManifestStaticFilesStorage"
else:
    _staticfiles_backend = "django.contrib.staticfiles.storage.StaticFilesStorage"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": _staticfiles_backend,
    },
}

# Media files
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# Backup files (optional)
# Can point to mounted server backup directory in containerized deployments
BACKUP_BASE_DIR = config("BACKUP_BASE_DIR", default="")
BACKUP_DB_DIR = config("BACKUP_DB_DIR", default="")
BACKUP_MEDIA_DIR = config("BACKUP_MEDIA_DIR", default="")

# Default primary key
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Celery Configuration
CELERY_BROKER_URL = config("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = config(
    "CELERY_RESULT_BACKEND", default="redis://localhost:6379/0"
)
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULE = {
    "billing-backfill-missing": {
        "task": "apps.billing.tasks.backfill_billing_tasks",
        "schedule": 900.0,
    },
}
# Явно: повторять подключение к брокеру при старте worker'а (Celery 6
# перестанет выводить это из broker_connection_retry — H-17).
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

# Email Configuration
EMAIL_BACKEND = config(
    "EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend"
)
EMAIL_HOST = config("EMAIL_HOST", default="smtp.gmail.com")
EMAIL_PORT = config("EMAIL_PORT", default=587, cast=int)
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=True, cast=bool)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")
# Date-заголовок исходящих писем формируется в локальной таймзоне (Europe/Moscow)
# вместо «-0000» (UTC, unspecified). Применяется ко всем письмам Django,
# в том числе к outbound через apps.communications.providers.smtp.
EMAIL_USE_LOCALTIME = True

# Communications email contour.
# This is intentionally separate from Django's EMAIL_* settings because the
# communications app is an auditable business outbox, not generic notifications.
COMMUNICATIONS_EMAIL_ENABLED = config(
    "COMMUNICATIONS_EMAIL_ENABLED", default=False, cast=bool
)
COMMUNICATIONS_DEFAULT_ACCOUNT = config(
    "COMMUNICATIONS_DEFAULT_ACCOUNT", default="billing"
)
COMMUNICATIONS_SMTP_HOST = config("COMMUNICATIONS_SMTP_HOST", default="")
COMMUNICATIONS_SMTP_PORT = config("COMMUNICATIONS_SMTP_PORT", default=465, cast=int)
COMMUNICATIONS_SMTP_USE_TLS = config(
    "COMMUNICATIONS_SMTP_USE_TLS", default=False, cast=bool
)
COMMUNICATIONS_SMTP_USE_SSL = config(
    "COMMUNICATIONS_SMTP_USE_SSL", default=True, cast=bool
)
COMMUNICATIONS_SMTP_USERNAME = config("COMMUNICATIONS_SMTP_USERNAME", default="")
COMMUNICATIONS_SMTP_PASSWORD = config("COMMUNICATIONS_SMTP_PASSWORD", default="")
COMMUNICATIONS_FROM_EMAIL = config("COMMUNICATIONS_FROM_EMAIL", default="")
COMMUNICATIONS_FROM_NAME = config("COMMUNICATIONS_FROM_NAME", default="")
COMMUNICATIONS_MESSAGE_ID_DOMAIN = config(
    "COMMUNICATIONS_MESSAGE_ID_DOMAIN", default=""
)
COMMUNICATIONS_ATTACHMENT_MAX_SIZE_MB = config(
    "COMMUNICATIONS_ATTACHMENT_MAX_SIZE_MB", default=10, cast=int
)
COMMUNICATIONS_SEND_TIMEOUT = config(
    "COMMUNICATIONS_SEND_TIMEOUT", default=30, cast=int
)
# Скрытая копия для аудита: указывается через запятую/точку с запятой.
# Эти адреса автоматически добавляются как BCC к каждому исходящему письму.
# Получатели TO/CC не видят их в заголовках, в task_detail.html они тоже не показаны.
# Полная картина видна только в /admin/communications/outboundemail/.
COMMUNICATIONS_BCC_EMAILS = config("COMMUNICATIONS_BCC_EMAILS", default="")
# Пока идёт тестирование, отправка доступна только суперпользователю.
# После завершения тестирования снимается флагом, не правкой кода.
COMMUNICATIONS_RESTRICT_TO_SUPERUSER = config(
    "COMMUNICATIONS_RESTRICT_TO_SUPERUSER", default=True, cast=bool
)
# Когда True (production-режим) успешная отправка письма автоматически
# переводит BillingTask в соответствующий статус. На время тестирования
# отправки имеет смысл выставить False — тогда статус задачи меняется
# только вручную, и можно тестировать SMTP без побочного эффекта.
BILLING_AUTO_UPDATE_TASK_ON_EMAIL_SENT = config(
    "BILLING_AUTO_UPDATE_TASK_ON_EMAIL_SENT", default=True, cast=bool
)
# ID карточки LeasingManager — резервный получатель альянс-писем.
# Подставляется как дополнительный чип в форме отправки и попадает в
# snapshot отправки наравне с менеджерами филиала.
ALLIANCE_BACKUP_MANAGER_ID = 20
# Дополнительные адреса для альянс-писем по branch_id полиса. К менеджерам
# филиала + резервному менеджеру добавляются перечисленные адреса.
# В форме отрисовываются отдельными чипами, попадают в snapshot.
ALLIANCE_BRANCH_EXTRA_EMAILS = {
    1: ["arkhangelsk@alliance-leasing.ru"],
}

# Debug Toolbar
INTERNAL_IPS = ["127.0.0.1"]

# Authentication settings
# Validates: Requirements 1.1, 2.1, 5.2
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "core:dashboard"
LOGOUT_REDIRECT_URL = "accounts:login"

# Logging
# Validates: Requirements 3.5, 6.1, 12.1, 12.2, 12.3, 12.4, 12.5 - Secure logging with sensitive data filtering
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "sensitive_data": {
            "()": "apps.core.logging_filters.SensitiveDataFilter",
        },
        "sql_query": {
            "()": "apps.core.logging_filters.SQLQueryFilter",
        },
    },
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
        "security": {
            "format": "{levelname} {asctime} {name} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose" if not DEBUG else "simple",
            "filters": ["sensitive_data"],
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": BASE_DIR / "logs" / "django.log",
            "maxBytes": 1024 * 1024 * 10,  # 10 MB
            "backupCount": 10,
            "formatter": "verbose",
            "filters": ["sensitive_data"],
        },
        "security_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": BASE_DIR / "logs" / "security.log",
            "maxBytes": 1024 * 1024 * 10,  # 10 MB
            "backupCount": 10,
            "formatter": "security",
            "filters": ["sensitive_data"],
        },
        "telegram": {
            "class": "apps.core.telegram_handler.TelegramHandler",
            "level": "ERROR",
            "filters": ["sensitive_data"],
        },
    },
    "root": {
        "handlers": ["console"] if DEBUG else ["console", "file", "telegram"],
        "level": "DEBUG" if DEBUG else "INFO",
    },
    "loggers": {
        "django.server": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "django": {
            "handlers": ["console"] if DEBUG else ["console", "file", "telegram"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"] if DEBUG else ["console", "file", "telegram"],
            "level": "ERROR",
            "propagate": False,
        },
        "django.db.backends": {
            "handlers": ["console"] if DEBUG else ["console", "file"],
            "level": "DEBUG" if DEBUG else "INFO",
            "filters": ["sql_query"],
            "propagate": False,
        },
        "apps.reports": {
            "handlers": ["console"] if DEBUG else ["console", "file", "telegram"],
            "level": "INFO",
            "propagate": False,
        },
        "security": {
            "handlers": ["security_file", "console", "telegram"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

# Security settings for production
# Validates: Requirements 9.1, 9.2, 9.3, 9.4, 9.5
if not DEBUG:
    # HTTPS/SSL settings
    SECURE_SSL_REDIRECT = config("SECURE_SSL_REDIRECT", default=True, cast=bool)
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

    # Validates: Requirements 9.1 - X-Content-Type-Options
    SECURE_CONTENT_TYPE_NOSNIFF = True

    # Validates: Requirements 9.1 - X-XSS-Protection (legacy but still useful)
    SECURE_BROWSER_XSS_FILTER = True

    # Validates: Requirements 9.2 - X-Frame-Options
    X_FRAME_OPTIONS = "DENY"

    # Validates: Requirements 9.3 - HSTS settings
    SECURE_HSTS_SECONDS = config(
        "SECURE_HSTS_SECONDS", default=31536000, cast=int
    )  # 1 year minimum
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

    # Content-Security-Policy управляется в nginx (см. nginx/default.conf).
    # Раньше тут были CSP_* константы — но django-csp middleware никогда не
    # был установлен, и эти настройки ничего не делали. Удалены в PLAN 3,
    # уровень 1, чтобы не вводить в заблуждение что CSP управляется из Django.
    # Реальный CSP-заголовок добавляется в nginx через add_header.

    # Validates: Requirements 9.5 - Referrer-Policy
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

    # Proxy settings (for Nginx)
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True
    USE_X_FORWARDED_PORT = True

    # Session security
    # Validates: Requirements 1.3 - Session timeout
    SESSION_COOKIE_AGE = 86400  # 24 hours
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Strict"
    SESSION_SAVE_EVERY_REQUEST = False
    SESSION_EXPIRE_AT_BROWSER_CLOSE = False

    # CSRF security
    # Validates: Requirements 5.4 - CSRF SameSite
    CSRF_COOKIE_HTTPONLY = True
    CSRF_COOKIE_SAMESITE = "Strict"
    CSRF_USE_SESSIONS = False

    # Create logs directory if it doesn't exist
    import os

    logs_dir = BASE_DIR / "logs"
    if not os.path.exists(logs_dir):
        os.makedirs(logs_dir)

# Между серверами передаются только данные явно открытого менеджером акцепта.
FLOW_HANDOFF_ENABLED = config("FLOW_HANDOFF_ENABLED", default=False, cast=bool)
FLOW_SERVICE_TOKEN = get_runtime_config("FLOW_SERVICE_TOKEN")
FLOW_ZS_BASE_URL = config("FLOW_ZS_BASE_URL", default="https://zs.insflow.ru")

# Включается явно. Оформление сотрудника независимо от правил сверки.
DIGITAL_EMPLOYEES_ENABLED = config(
    "DIGITAL_EMPLOYEES_ENABLED", default=False, cast=bool
)
DIGITAL_EMPLOYEES = {
    "billy": {
        "name": "Билли",
        "position": "Специалист по очередным взносам",
        "description": "Сверяет график платежей, задачи и исходящие письма в обоих кластерах.",
        "avatar": "billing/observer/billy.svg",
    },
}

# Flow Mail v1: independent gates. Reading old results never enables a send.
FLOW_MAIL_API_ENABLED = config("FLOW_MAIL_API_ENABLED", default=False, cast=bool)
FLOW_MAIL_CONFIRM_ENABLED = config(
    "FLOW_MAIL_CONFIRM_ENABLED", default=False, cast=bool
)
FLOW_MAIL_SEND_ENABLED = config("FLOW_MAIL_SEND_ENABLED", default=False, cast=bool)
# The pilot may include all staff while retaining the per-message permission check.
FLOW_MAIL_REVIEW_REQUIRED = config("FLOW_MAIL_REVIEW_REQUIRED", default=True, cast=bool)


def _mail_owner_settings(flag, actor):
    # A malformed pilot configuration must never grant unrestricted sending.
    # Keep previews and the rest of the application available to employees.
    if flag.lower() in ("false", "0", "off", "no"):
        return False, None
    if (
        flag.lower() in ("true", "1", "on", "yes")
        and 1 <= len(actor) <= 19
        and actor.isascii()
        and actor.isdecimal()
        and not actor.startswith("0")
        and int(actor) < 2**63
    ):
        return True, int(actor)
    return True, None


FLOW_MAIL_OWNER_ONLY, FLOW_MAIL_OWNER_ID = _mail_owner_settings(
    get_runtime_config(
        "FLOW_MAIL_OWNER_ONLY", "true" if FLOW_MAIL_SEND_ENABLED else "false"
    ),
    get_runtime_config("FLOW_MAIL_OWNER_ID"),
)
FLOW_MAIL_API_TOKEN = get_runtime_config("FLOW_MAIL_API_TOKEN")
FLOW_MAIL_CHECK_TOKEN = get_runtime_config("FLOW_MAIL_CHECK_TOKEN")
FLOW_MAIL_ALLOWED_BCC = get_runtime_config("FLOW_MAIL_ALLOWED_BCC")
FLOW_MAIL_CHECK_BASE_URL = config("FLOW_MAIL_CHECK_BASE_URL", default=FLOW_ZS_BASE_URL)
FLOW_MAIL_SCOPE_TOKENS = {
    scope: get_runtime_config("FLOW_MAIL_" + scope.upper() + "_TOKEN")
    for scope in ("resolve", "upload", "prepare", "confirm", "read", "cancel")
}
FLOW_MAIL_REQUESTS_PER_MINUTE = config(
    "FLOW_MAIL_REQUESTS_PER_MINUTE", default=3000, cast=int
)
if FLOW_MAIL_API_ENABLED:
    CELERY_BEAT_SCHEDULE = {
        **globals().get("CELERY_BEAT_SCHEDULE", {}),
        "flow-mail-recover": {
            "task": "apps.flow_mail.tasks.recover",
            "schedule": 60.0,
            "options": {"queue": "flow_mail", "expires": 60},
        },
    }
