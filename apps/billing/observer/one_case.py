"""Read-only binding to one already sent request in the current observer."""
import hmac
import os
import re
from datetime import date

from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from apps.accounts.context_processors import can_view_digital_employees
from apps.communications.models import OutboundEmail
from apps.communications.services import (
    append_technical_code_to_html,
    append_technical_code_to_text,
    build_headers,
    build_technical_code,
)
from ..mail_builders import build_insurer_request_email_payload
from ..models import BillingPeriod, BillingTask
from .one_contract import Closed, HEX, approved, fingerprint, need, sha
from .service import REQUEST, observe_month

ENV = "BILLY_ONE_REPLY_FILE"
IDS = ("owner", "payment", "policy", "branch", "insurer", "task", "mail")


def config():
    cfg = approved(os.environ[ENV])
    keys = {*IDS, "rule", "recipient", "period", "ledger"}
    need(set(cfg) in (keys, keys | {"resume"}, keys | {"invoice"}))
    if "resume" in cfg or "invoice" in cfg:
        need(cfg["ledger"] == "/var/lib/flow-one-reply")
    need(all(type(cfg[k]) is int and 0 < cfg[k] < 2**63 for k in IDS))
    need(
        HEX.fullmatch(cfg["recipient"]) and re.fullmatch(r"\d{4}-\d{2}", cfg["period"])
    )
    return cfg


def owner(user, cfg):
    need(
        can_view_digital_employees(user)
        and user.is_active
        and user.is_superuser
        and user.pk == cfg["owner"]
    )


def identity(request, cfg):
    owner(request.user, cfg)
    need(request.is_secure() and "https://" + request.get_host() == cfg["rule"]["flow"])
    key = request.session.session_key
    need(key)
    user = get_user_model().objects.get(pk=cfg["owner"])
    owner(user, cfg)
    session = type(request.session)(session_key=key).load()
    need(str(user.pk) == session.get(SESSION_KEY))
    need(
        hmac.compare_digest(
            user.get_session_auth_hash(), session.get(HASH_SESSION_KEY, "")
        )
    )
    return key


def recipient_digest(addresses):
    """One commitment per request. Preserve every existing one-address binding."""
    need(isinstance(addresses, (tuple, list)) and len(addresses) in (1, 2))
    for address in addresses:
        need(
            isinstance(address, str)
            and re.fullmatch(r"[^,;<>\s@]+@[^,;<>\s@]+", address)
        )
    if len(addresses) == 1:
        return sha(addresses[0])
    need(addresses[0].casefold() != addresses[1].casefold())
    try:
        for address in addresses:
            validate_email(address)
    except ValidationError:
        raise Closed("one_reply_closed") from None
    return fingerprint(["insurer-request-to-v1", *addresses])


def _to_rows(message):
    # observe_month prefetches To and CC by pk. Never include historical BCC.
    if "recipients" in getattr(message, "_prefetched_objects_cache", {}):
        rows = list(message.recipients.all())
    else:
        rows = list(
            message.recipients.filter(recipient_type__in=("to", "cc")).order_by("pk")
        )
    need(all(r.recipient_type == "to" for r in rows))
    return rows


def recipient_binding(message):
    return recipient_digest([r.address for r in _to_rows(message)])


def eligible(row, period, cfg):
    from . import daily

    p, t = row.payment, row.task
    policy = p.policy
    need(
        t
        and period
        and period.status == BillingPeriod.STATUS_ACTIVE
        and period.code == cfg["period"]
    )
    need(
        (p.pk, policy.pk, policy.branch_id, policy.insurer_id, t.pk)
        == tuple(cfg[k] for k in ("payment", "policy", "branch", "insurer", "task"))
    )
    need(t.period_id == period.pk and t.payment_schedule_id == p.pk and t.is_actual)
    need(
        t.status == BillingTask.STATUS_REQUESTED
        and t.requested_at
        and t.requested_at <= timezone.now()
        and not t.sent_to_leasing_at
    )
    need(
        policy.broker_participation
        and policy.policy_active
        and p.amount > 0
        and not p.paid_date
        and not p.alliance_paid
    )
    need(
        (p.year_number, p.installment_number) != (1, 1)
        and daily.reply_open(row, cfg, timezone.localdate())
    )
    need(row.cluster in (1, 2))
    need(
        row.source_available
        and row.state == "requested"
        and row.requests == 1
        and not row.forwards
        and not row.issues
    )
    need(len(row.letters) == 1)
    letter = row.letters[0]
    need(letter.accepted and not letter.uncertain and not letter.discrepancies)
    need(
        letter.email.pk == cfg["mail"]
        and letter.email.kind == REQUEST
        and len(letter.attempts) == 1
    )


def snapshot(cfg, *, details=False):
    """For a trusted operator in Flow. Returns a digest and the internal parent, never log either."""
    period, rows = observe_month(
        date.fromisoformat(cfg["period"] + "-01"),
        payment_id=cfg["payment"],
        show_cc=True,
    )
    need(len(rows) == 1)
    (row,) = rows
    return row_snapshot(cfg, row, period, details=details)


def row_snapshot(cfg, row, period, *, details=False):
    eligible(row, period, cfg)
    p, task = row.payment, row.task
    policy = p.policy
    letter = row.letters[0]
    m = letter.email
    need(m.content_type.model_class() is BillingTask and m.object_id == task.pk)
    need(
        m.status == OutboundEmail.STATUS_SENT
        and m.sent_by_id
        and m.sent_at
        and m.sent_at <= timezone.now()
    )
    need(
        timezone.localtime(m.sent_at).date() <= p.due_date
        and not m.failed_at
        and not m.attachments.exists()
    )
    (attempt,) = m.attempts
    need(
        attempt.attempt_number == 1
        and attempt.started_at
        and attempt.finished_at
        and attempt.smtp_success
    )
    need(attempt.started_at <= attempt.finished_at <= timezone.now())
    parent = m.message_id
    need(
        parent.isascii()
        and 5 <= len(parent) <= 254
        and re.fullmatch(r"<[^<>\s@]+@[^<>\s@]+>", parent)
    )
    need(sha(parent) == cfg["rule"]["parent"])
    if hasattr(m, "unique_parent"):
        need(m.unique_parent)
    else:
        need(OutboundEmail.objects.filter(message_id=parent).count() == 1)
    code = build_technical_code(m.content_type, task.pk)
    need(parent.split("@")[0].endswith("." + code.lower()))
    need(m.headers == build_headers(m.content_type, task.pk, REQUEST, parent))
    recipients = _to_rows(m)
    sent = [r.address for r in recipients]
    need(recipient_digest(sent) == cfg["recipient"])
    addresses = list(policy.insurer.emails)
    need(
        len(set(v.casefold() for v in addresses)) == len(addresses)
        and all(addresses.count(address) == 1 for address in sent)
    )
    if len(sent) == 2:
        need(len(addresses) == 2)
    expected = build_insurer_request_email_payload(task, sent)
    need(
        m.metadata.get("insurer_emails_snapshot")
        == expected["metadata"]["insurer_emails_snapshot"]
    )
    need(
        m.subject == expected["subject"]
        and m.body_text == append_technical_code_to_text(expected["body_text"], code)
    )
    need(m.body_html == append_technical_code_to_html(expected["body_html"], code))
    data = [
        [cfg[k] for k in IDS],
        cfg["period"],
        cfg["recipient"],
        cfg["rule"]["parent"],
        cfg["rule"]["source"],
        str(period.updated_at),
        str(policy.updated_at),
        str(task.updated_at),
        str(p.updated_at),
        str(p.due_date),
        str(p.amount),
        p.year_number,
        p.installment_number,
        row.cluster,
        str(row.deadline),
        str(row.transfer),
        str(task.requested_at),
        task.status,
        policy.policy_number,
        policy.leasing_manager_id,
        policy.dfa_active,
        str(policy.dfa_deactivation_date),
        policy.insurer.email_primary,
        policy.insurer.email_secondary,
        addresses,
        recipients[0].pk if len(sent) == 1 else [r.pk for r in recipients],
        m.account_id,
        m.from_email,
        m.reply_to,
        str(m.sent_at),
        str(m.updated_at),
        m.sent_by_id,
        m.subject,
        m.body_text,
        m.body_html,
        m.headers,
        attempt.pk,
        attempt.status,
        str(attempt.started_at),
        str(attempt.finished_at),
        [
            (e.pk, e.event_type, str(e.created_at), e.old_status, e.new_status)
            for e in row.events
        ],
    ]
    if details:
        need(fingerprint(data) == cfg["rule"]["revision"])
        return fingerprint(data), parent, p.amount, policy.policy_number
    return fingerprint(data), parent


def checked(request, cfg):
    need(config() == cfg)
    identity(request, cfg)
    version, parent = snapshot(cfg)
    need(hmac.compare_digest(version, cfg["rule"]["revision"]))
    need(config() == cfg)
    return parent
