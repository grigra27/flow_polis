"""Acquire once, make one irreversible call, retain uncertainty across restarts."""
from datetime import timedelta
from urllib.parse import urlsplit
import re
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.db.models import F, Q
import requests

from . import access, files, routing, transport
from .common import Problem, require, sha
from .models import Diagnostic, Operation, Draft
from .service import ordered, record, sealing, wire


def reminder_endpoint():
    endpoint = settings.FLOW_MAIL_CHECK_BASE_URL.rstrip("/")
    url = urlsplit(endpoint)
    token = settings.FLOW_MAIL_CHECK_TOKEN
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.path
        or url.fragment
        or url.query
        or not token
        or token
        in (
            settings.FLOW_MAIL_API_TOKEN,
            settings.FLOW_SERVICE_TOKEN,
            *settings.FLOW_MAIL_SCOPE_TOKENS.values(),
        )
    ):
        return None
    return endpoint


def _check_permission(op, resource):
    endpoint = reminder_endpoint()
    if not endpoint:
        return False
    token = settings.FLOW_MAIL_CHECK_TOKEN
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(
                f"{endpoint}/internal/mail/v1/{resource}/{op.operation_id}/check",
                json={
                    "actor_id": op.draft.actor_id,
                    "operation_id": str(op.operation_id),
                },
                headers={"Authorization": "Bearer " + token},
                timeout=(3, 5),
                verify=True,
                allow_redirects=False,
            )
            if response.status_code != 200:
                return False
            data = response.json()
            return (
                isinstance(data, dict)
                and set(data) == {"allowed"}
                and data["allowed"] is True
            )
    except Exception:
        return False


def check_reminder(op):
    return _check_permission(op, "reminders")


def check_operation(op):
    return _check_permission(op, "operations")


def locked(operation_id):
    return (
        Operation.objects.select_for_update(of=("self",))
        .select_related("draft")
        .get(operation_id=operation_id)
    )


def alert(op):
    try:
        with transaction.atomic():
            Diagnostic.objects.create(operation_id=op.operation_id, code=op.reason_code)
    except Exception:
        # Missing telemetry must not roll back an authoritative SMTP receipt.
        logging.getLogger(__name__).warning("Flow Mail diagnostic unavailable")
    # No message payload, addresses, exception strings or general ERROR handler.
    transaction.on_commit(
        lambda: logging.getLogger(__name__).warning(
            "Flow Mail operation=%s state=%s code=%s",
            op.operation_id,
            op.state,
            op.reason_code,
        ),
        robust=True,
    )


@transaction.atomic
def claim(operation_id):
    op = locked(operation_id)
    if op.state != "queued":
        return None
    if timezone.now() >= op.start_by:
        record(op, "expired", "start_expired")
        alert(op)
        return None
    if not settings.FLOW_MAIL_SEND_ENABLED or not settings.FLOW_MAIL_API_ENABLED:
        return None
    if not access.can_send(op.draft.actor_id):
        record(op, "cancelled", "owner_only")
        return None
    record(op, "sending")
    return op


def unseen(op):
    return [
        {"role": role, "address": value, "state": "unknown", "code": 0}
        for role in ("to", "cc")
        for value in op.preview[role]
    ]


def smtp_facts(op, result):
    """Only numeric evidence, even if the transport failed or returned extra fields."""

    def code(value):
        return value if type(value) is int and 100 <= value < 600 else None

    result = result if isinstance(result, dict) else {}
    replies = result.get("rcpt_codes")
    sizes = {
        "to": len(op.preview["to"]),
        "cc": len(op.preview["cc"]),
        "bcc": op.preview["bcc_count"],
    }
    codes = {}
    for role, count in sizes.items():
        values = replies.get(role) if isinstance(replies, dict) else None
        if not isinstance(values, list) or len(values) != count:
            values = [None] * count
        codes[role] = [code(value) for value in values]
    return {
        "rcpt_codes": codes,
        "data_code": code(result.get("data_code")),
        "data_command_code": code(result.get("data_command_code")),
    }


def apply_unknown(op, reason, result=None):
    op.recipients = unseen(op)
    op.copy_status = "unknown" if op.preview["bcc_count"] else "excluded"
    record(
        op,
        "unknown",
        reason,
        recipients=op.recipients,
        copy_status=op.copy_status,
        **smtp_facts(op, result),
    )
    alert(op)


def validate_outcome(op, result):
    recipients = result["recipients"]
    expected = [(r["role"], r["address"]) for r in unseen(op)]
    require(
        [(r["role"], r["address"]) for r in recipients] == expected, "invalid_receipt"
    )
    for r in recipients:
        require(
            set(r) == {"role", "address", "state", "code"}
            and r["state"] in ("accepted", "rejected", "unknown", "not_sent")
            and type(r["code"]) is int
            and 0 <= r["code"] < 600,
            "invalid_receipt",
        )
    copy = result["copy_status"]
    require(
        copy in ("accepted", "rejected", "unknown", "not_sent")
        if op.preview["bcc_count"]
        else copy == "excluded",
        "invalid_receipt",
    )
    state = result["state"]
    primary = [r["state"] for r in recipients if r["role"] == "to"]
    all_states = [r["state"] for r in recipients] + [copy]
    require(state in ("accepted", "partial", "unknown", "failed"), "invalid_receipt")
    if state in ("accepted", "partial"):
        require(
            "accepted" in primary
            and "unknown" not in all_states
            and ((state == "accepted") == all(s == "accepted" for s in primary)),
            "invalid_receipt",
        )
    if state == "failed":
        require(not {"accepted", "unknown"}.intersection(all_states), "invalid_receipt")
    require(re.fullmatch("[a-z_]{0,64}", result["reason_code"]), "invalid_receipt")


@transaction.atomic
def finish(operation_id, result):
    op = locked(operation_id)
    if op.state != "sending":
        return op.state
    validate_outcome(op, result)
    op.recipients = result["recipients"]
    op.copy_status = result["copy_status"]
    record(
        op,
        result["state"],
        result["reason_code"],
        recipients=op.recipients,
        copy_status=op.copy_status,
        checked_at=op.checked_at.isoformat() if op.checked_at else None,
        smtp_started_at=op.smtp_started_at.isoformat(),
        **smtp_facts(op, result),
    )
    if op.state == "unknown" or op.copy_status == "rejected":
        alert(op)
    return op.state


def preflight(op):
    draft = op.draft
    require(
        draft.confirmed_at and draft.seal == sealing(draft, ordered(draft)),
        "preview_changed",
        409,
    )
    require(draft.profile == routing.profile(), "profile_changed", 409)
    require(
        op.anchor
        and op.anchor.account.is_active
        and op.anchor.account.provider == "smtp"
        and op.anchor.account.email.casefold() == draft.profile["sender"].casefold(),
        "profile_changed",
        409,
    )
    access.check_recipients(op)
    routing.check_route(op.inputs)
    raw = wire(draft, op.preview, op.message_id, files.frozen_files(op))
    require(sha(raw) == op.wire_hash, "mime_changed", 409)
    if op.purpose == "reminder":
        allowed = check_reminder(op)
        op.checked_at = timezone.now()
        require(allowed, "reminder_not_allowed", 409)
    elif settings.FLOW_MAIL_OWNER_ONLY:
        allowed = check_operation(op)
        op.checked_at = timezone.now()
        require(allowed, "operation_not_allowed", 409)
    return raw


def process(operation_id):
    op = claim(operation_id)
    if op is None:
        return "skipped"
    try:
        raw = preflight(op)
        require(
            settings.FLOW_MAIL_API_ENABLED and settings.FLOW_MAIL_SEND_ENABLED,
            "sending_disabled",
            503,
        )
        require(access.can_send(op.draft.actor_id), "owner_only", 409)
        require(op.draft.profile == routing.profile(), "profile_changed", 409)
        bcc = (
            [settings.COMMUNICATIONS_BCC_EMAILS.strip()]
            if op.preview["bcc_count"]
            else []
        )
        # The checked instant must be the same one recorded for this attempt.
        started = timezone.now()
        require(started < op.start_by, "start_expired", 410)
    except Exception as exc:
        reason = exc.code if isinstance(exc, Problem) else "preflight_failed"
        with transaction.atomic():
            current = locked(operation_id)
            if current.state == "sending" and not current.smtp_started_at:
                current.checked_at = op.checked_at
                record(
                    current,
                    "expired" if reason == "start_expired" else "cancelled",
                    reason,
                )
                alert(current)
            return current.state
    # Commit the irreversible boundary before submitting even a single byte.
    if not Operation.objects.filter(
        pk=op.pk,
        draft__actor_id=op.draft.actor_id,
        state="sending",
        smtp_started_at=None,
        start_by__gt=started,
    ).update(smtp_started_at=started, checked_at=op.checked_at):
        return "skipped"
    result = None
    try:
        result = transport.submit(
            raw,
            actor_id=op.draft.actor_id,
            sender=op.draft.profile["sender"],
            to=op.preview["to"],
            cc=op.preview["cc"],
            bcc=bcc,
        )
        return finish(operation_id, result)
    except Exception:
        # A failed save can also mean the commit succeeded and the response was lost.
        with transaction.atomic():
            current = locked(operation_id)
            if current.state == "sending":
                apply_unknown(current, "result_lost", result)
            return current.state


def recover_jobs(now=None):
    """Periodic scan. Never requeue sending, accepted or uncertain operations."""
    from .tasks import publish_group

    now = now or timezone.now()
    overdue = Q(state="sending", changed_at__lte=now - timedelta(minutes=15))
    expired = Q(state="queued", start_by__lte=now)
    for key in Operation.objects.filter(overdue | expired).values_list(
        "operation_id", flat=True
    ):
        with transaction.atomic():
            op = locked(key)
            if op.state == "sending" and op.changed_at <= now - timedelta(minutes=15):
                apply_unknown(op, "worker_lost")
            elif op.state == "queued" and op.start_by <= now:
                record(op, "expired", "start_expired")
                alert(op)
    for group in (
        Draft.objects.filter(
            confirmed_at=None,
            cancelled_at=None,
            expires_at__lte=now,
            operations__state="draft",
        )
        .values_list("pk", flat=True)
        .distinct()
    ):
        with transaction.atomic():
            draft = Draft.objects.select_for_update().get(pk=group)
            if not draft.confirmed_at and not draft.cancelled_at:
                for op in ordered(draft).select_for_update().filter(state="draft"):
                    record(op, "expired", "preview_expired")
    if settings.FLOW_MAIL_SEND_ENABLED and settings.FLOW_MAIL_API_ENABLED:
        keys = list(
            access.publishable(
                Operation.objects.filter(state="queued", start_by__gt=now)
            )
            .filter(
                Q(published_at=None) | Q(published_at__lt=now - timedelta(minutes=1))
            )
            .order_by(F("published_at").asc(nulls_first=True), "changed_at", "pk")
            .values_list("operation_id", flat=True)[:100]
        )
        if keys:
            publish_group(keys)


@transaction.atomic
def reconcile(
    operation_id, operator, *, evidence, recipients, copy_status, state, change_seq
):
    """An authorized finding is append-only. It never queues a message."""
    require(
        operator.is_active
        and operator.is_staff
        and operator.has_perm("flow_mail.settle_unknown"),
        "forbidden",
        403,
    )
    op = locked(operation_id)
    require(
        op.state == "unknown" and op.change_seq == change_seq, "state_conflict", 409
    )
    require(
        isinstance(evidence, str) and 8 <= len(evidence.strip()) <= 1000,
        "evidence_required",
    )
    require(state in ("failed", "accepted", "partial"), "evidence_required")
    result = dict(
        state=state,
        recipients=recipients,
        copy_status=copy_status,
        reason_code="reconciled",
    )
    validate_outcome(op, result)
    for existing, new in zip(op.recipients, recipients):
        if existing["state"] in ("rejected", "accepted"):
            require(new["state"] == existing["state"], "evidence_conflict")
    if op.copy_status in ("rejected", "accepted"):
        require(copy_status == op.copy_status, "evidence_conflict")
    # A receipt may have survived the loss of a database acknowledgement.
    # Reconciliation must not turn definitive server acceptance into a retry.
    facts = op.events.get(change_seq=op.change_seq).facts
    final = facts.get("data_code")
    if final is not None and 200 <= final < 300:
        expected = facts.get("rcpt_codes", {})
        for role in ("to", "cc", "bcc"):
            findings = (
                [copy_status]
                if role == "bcc"
                else [row["state"] for row in recipients if row["role"] == role]
            )
            for code, finding in zip(expected.get(role, []), findings):
                if code is not None:
                    known = "accepted" if 200 <= code < 300 else "rejected"
                    require(finding == known, "evidence_conflict")
    if final is not None and 400 <= final < 600:
        require(state == "failed", "evidence_conflict")
    op.recipients, op.copy_status = recipients, copy_status
    record(
        op,
        state,
        "reconciled",
        operator=operator.pk,
        evidence=evidence,
        recipients=recipients,
        copy_status=copy_status,
    )
    return op
