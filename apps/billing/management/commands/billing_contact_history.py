import json
from django.core.management.base import BaseCommand, CommandError
from apps.billing.contact_history import sync_history


class Command(BaseCommand):
    help = "Сверить адреса из подтверждённых отправок, без подключения к почте."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--plan")

    def handle(self, *args, **opts):
        if opts["apply"] and not opts["plan"]:
            raise CommandError("Сначала запросите план без записи.")
        try:
            result = sync_history(apply=opts["apply"], expected=opts["plan"])
        except Exception:
            raise CommandError(
                "Сверка остановлена. Проверьте состав и версию."
            ) from None
        return json.dumps(result)
