"""Employee decisions for the existing pilot runner, separate from staff outbox."""

import os

from django.contrib.auth import get_user_model

from ..models import BillyLetterApproval
from .one_contract import fingerprint


def request_digest(payment, item):
    task = payment.billing_task
    project = item["project"]
    return fingerprint(
        [
            "installment-request-v1",
            payment.pk,
            payment.policy_id,
            str(payment.due_date),
            str(payment.amount),
            str(payment.updated_at),
            str(payment.policy.updated_at),
            task.pk,
            task.period_id,
            task.status,
            str(task.updated_at),
            str(task.invoice_request_deadline),
            *([item["date_changes"]] if item.get("date_changes") else []),
            item.get("direction"),
            item.get("book"),
            item["rule"],
            project["subject"],
            project["body_text"],
            project["body_html"],
        ]
    )


def latest(ids, kind):
    result = {}
    for event in BillyLetterApproval.objects.filter(
        payment_id__in=ids, kind=kind
    ).order_by("payment_id", "-version"):
        result.setdefault(event.payment_id, event)
    return result


def authors(events):
    return set(
        get_user_model()
        .objects.filter(
            pk__in={event.author_id for event in events},
            is_active=True,
            is_superuser=True,
        )
        .values_list("pk", flat=True)
    )


def accepted(payment_id, kind, digest, *, rescheduled=False):
    event = latest([payment_id], kind).get(payment_id)
    return bool(
        event
        and (
            event.decision == "reviewed"
            if rescheduled
            else (
                event.decision == "approve"
                or (kind == "request" and event.decision == "reviewed")
            )
        )
        and event.digest == digest
        and os.environ.get("BILLY_ADDRESS_REVIEW", "1") == "1"
        and authors([event])
    )
