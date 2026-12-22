"""Local operator bridge. No access tokens or mail clients in Flow."""
import json
import sys

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from apps.billing.observer.one_contract import need, strict
from apps.billing.observer.pilot_letters import exchange


class Command(BaseCommand):
    help = "Билли · разовая проверка закрытого проекта. Без обращения к почте."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "action", choices=["preview", "prepare", "review", "release"]
        )

    def handle(self, *args, **opts):
        try:
            need(not sys.stdin.isatty() and not sys.stdout.isatty())
            raw = sys.stdin.buffer.read(131073)
            need(len(raw) <= 131072)
            data = strict(raw)
            if connection.vendor == "postgresql":
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                        )
                        cursor.execute("SET LOCAL statement_timeout = 5000")
                    result = exchange(opts["action"], data)
            else:
                need(
                    connection.vendor == "sqlite"
                    and str(connection.settings_dict["NAME"])
                    in {":memory:", "file:memorydb_default?mode=memory&cache=shared"}
                )
                result = exchange(opts["action"], data)
            return json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception:
            raise CommandError(
                "Пилот закрыт. Проверьте допуск, проект, оригинал и журнал. Повтор запрещён."
            ) from None
