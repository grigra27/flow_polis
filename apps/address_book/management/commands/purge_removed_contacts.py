"""Only contacts whose last staff action was an explicit manual removal."""
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.db.models.fields.json import KT
from django.views.decorators.debug import sensitive_variables

from apps.address_book.models import Contact, SourceRecord
from apps.address_book.removal import Removal, lock_writers


class Command(BaseCommand):
    help = "Предпросмотр очистки удалённых контактов. Для удаления укажите --apply --plan ХЕШ."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--plan")
        parser.add_argument("--apply", action="store_true")

    @sensitive_variables()
    def handle(self, *args, **opts):
        apply = opts["apply"]
        if apply != bool(opts["plan"]):
            raise CommandError("Для очистки нужны --apply и --plan из предпросмотра.")
        try:
            with transaction.atomic():
                if apply and not lock_writers():
                    raise ValueError
                last = (
                    SourceRecord.objects.filter(
                        contact_id=OuterRef("pk"), source="audit"
                    )
                    .order_by("-pk")
                    .values(action=KT("data__action"))[:1]
                )
                cards = (
                    Contact.removed()
                    .annotate(last_action=Subquery(last))
                    .filter(last_action=Contact.REMOVED)
                    .order_by("pk")
                )
                if apply:
                    cards = cards.select_for_update()
                plan = Removal(list(cards), lock=apply)
                if apply and not plan.apply(opts["plan"]):
                    raise ValueError
                return json.dumps(
                    dict(plan.report, deleted=len(plan.ids) if apply else 0),
                    sort_keys=True,
                )
        except Exception:
            raise CommandError(
                "Очистка остановлена. Проверьте зависимости и повторите предпросмотр."
            ) from None
