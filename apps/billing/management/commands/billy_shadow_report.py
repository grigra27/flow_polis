"""A read-only report, no outgoing operations or per-case output."""
import json
import sys
from django.core.management.base import BaseCommand, CommandError
from apps.billing.observer.one_contract import strict
from apps.billing.observer.shadow import report


class Command(BaseCommand):
    help = (
        "Сверка наблюдений Билли. Передача сотрудником не означает правильность счёта."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--labels-stdin",
            action="store_true",
            help='Явные решения человека в JSON по ID задачи, например {"7":"reject","8":"accept"}. Нет записи в БД.',
        )

    def handle(self, *args, **opts):
        labels = {}
        if opts["labels_stdin"]:
            try:
                data = sys.stdin.read(65537)
                if len(data) > 65536:
                    raise ValueError
                labels = strict(data)
                if not isinstance(labels, dict) or any(
                    not k.isdecimal() or v not in ("accept", "reject")
                    for k, v in labels.items()
                ):
                    raise ValueError
            except Exception:
                raise CommandError(
                    "Нужны явные решения accept или reject по задаче."
                ) from None
        self.stdout.write(json.dumps(report(labels), sort_keys=True))
