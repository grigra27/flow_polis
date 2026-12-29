"""Local operator tools. Never print addresses, subject or receipt evidence."""
import json
import sys
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Min
from django.conf import settings
from django.utils import timezone

from ...access import valid_config
from ...models import Operation, Diagnostic
from ...worker import reconcile, recover_jobs, reminder_endpoint
from ...api import SCOPES, scope_token
from ...routing import profile
from ...files import purge
from ...service import record


class Command(BaseCommand):
    help = (
        "Flow Mail: check_config / status / recover / cleanup / quarantine / reconcile"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "action",
            choices=[
                "check_config",
                "status",
                "recover",
                "cleanup",
                "reconcile",
                "quarantine",
            ],
        )

    def handle(self, action, **kwargs):
        now = timezone.now()
        if action == "check_config":
            try:
                profile()
                ready = (
                    valid_config()
                    and all(scope_token(scope) for scope in SCOPES)
                    and reminder_endpoint()
                    and settings.FLOW_MAIL_REQUESTS_PER_MINUTE > 0
                    and settings.COMMUNICATIONS_SMTP_HOST
                    and 0 < settings.COMMUNICATIONS_SMTP_PORT <= 65535
                    and settings.COMMUNICATIONS_SMTP_USERNAME
                    and settings.COMMUNICATIONS_SMTP_PASSWORD
                    and settings.COMMUNICATIONS_SEND_TIMEOUT > 0
                    and settings.COMMUNICATIONS_SMTP_USE_TLS
                    != settings.COMMUNICATIONS_SMTP_USE_SSL
                )
            except Exception:
                ready = False
            if not ready:
                raise CommandError(
                    "Invalid Flow Mail credentials, profile or endpoints"
                )
            self.stdout.write("Flow Mail configuration valid (offline)")
            return
        if action == "recover":
            recover_jobs(now)
        if action == "cleanup":
            purge(now)
            Diagnostic.objects.filter(created_at__lte=now - timedelta(days=30)).delete()
        if action == "quarantine":
            # Explicit operator command for rollback/restore only. Claimed work
            # must be investigated independently, never overwritten here.
            if settings.FLOW_MAIL_SEND_ENABLED or settings.FLOW_MAIL_CONFIRM_ENABLED:
                raise CommandError("Disable both send and confirm gates first")
            with transaction.atomic():
                for op in (
                    Operation.objects.select_for_update()
                    .filter(state="queued")
                    .order_by("pk")
                ):
                    record(op, "cancelled", "operator_quarantine")
        if action == "reconcile":
            try:
                data = json.load(sys.stdin)
                operator = get_user_model().objects.get(pk=data.pop("operator_id"))
                if not operator.check_password(data.pop("operator_password")):
                    raise ValueError
                op = reconcile(operator=operator, **data)
            except Exception:
                raise CommandError(
                    "Invalid or conflicting evidence or insufficient rights"
                ) from None
            self.stdout.write(f"{op.operation_id} {op.state} {op.change_seq}")
            return
        active = Operation.objects.filter(state="queued")
        oldest = active.aggregate(first=Min("changed_at"))["first"]
        age = int((now - oldest).total_seconds()) if oldest else 0
        unknown = Operation.objects.filter(state="unknown")
        first = unknown.aggregate(first=Min("changed_at"))["first"]
        delay = int((now - first).total_seconds()) if first else 0
        self.stdout.write(
            f"queued={active.count()} oldest_seconds={age} "
            f"copy_refused={Operation.objects.filter(copy_status='rejected').count()} "
            f"unpublished={active.filter(published_at=None).count()} "
            f"unknown={unknown.count()} unknown_oldest_seconds={delay}"
        )
        for op in Operation.objects.filter(
            state__in=["sending", "unknown", "expired"]
        ).only("operation_id", "state", "reason_code", "change_seq", "message_id"):
            self.stdout.write(
                f"{op.operation_id} {op.state} {op.reason_code} seq={op.change_seq}"
            )
