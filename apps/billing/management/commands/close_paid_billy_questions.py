"""Обработка прежних оплат и пропущенных уведомлений без раскрытия данных."""

import json

from django.core.management.base import BaseCommand

from apps.billing.observer.paid_questions import candidates, reconcile


class Command(BaseCommand):
    help = "Показать число оплаченных взносов с открытым вопросом Билли."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Закрыть вопросы по дате оплаты."
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        eligible = candidates().count()
        closed = reconcile() if apply else 0
        return json.dumps(
            dict(
                mode="apply" if apply else "preview",
                eligible=eligible,
                closed=closed,
                remaining=candidates().count() if apply else eligible,
            )
        )
