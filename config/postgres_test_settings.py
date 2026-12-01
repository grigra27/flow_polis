"""Настройки точечных тестов блокировок на PostgreSQL.

Обычный набор остаётся на SQLite. Этот модуль включается только командой
с ``--ds=config.postgres_test_settings`` и ``FLOW_POSTGRES_TESTS=1``.
"""
import os

from .test_settings import *  # noqa: F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ["FLOW_POSTGRES_NAME"],
        "USER": os.environ["FLOW_POSTGRES_USER"],
        "PASSWORD": os.environ["FLOW_POSTGRES_PASSWORD"],
        "HOST": os.environ.get("FLOW_POSTGRES_HOST", "127.0.0.1"),
        "PORT": os.environ.get("FLOW_POSTGRES_PORT", "5432"),
    }
}
MIGRATION_MODULES = {}
