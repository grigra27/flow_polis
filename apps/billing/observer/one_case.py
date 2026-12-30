"""Read-only binding to one already sent request in the current observer."""
import hmac
import os
import re
from datetime import date

from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from apps.accounts.context_processors import can_manage_digital_employees
from apps.communications.models import OutboundEmail
from apps.communications.services import (
    append_technical_code_to_html,
    append_technical_code_to_text,
    build_headers,
    build_technical_code,
)
from ..contact_book import request_evidence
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
        can_manage_digital_employees(user)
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


def valid_book_route(rule):
    """Only a single, unambiguous primary mailbox authorizes a routed response."""
    if not isinstance(rule, dict) or not all(
        type(rule.get(k)) is int and rule[k] > 0 for k in ("rule_id", "version")
    ):
        return False
    to, cc = rule.get("to"), rule.get("cc")
    if not (isinstance(to, list) and len(to) == 1 and isinstance(cc, list)):
        return False
    addresses = [*to, *cc]
    try:
        for address in addresses:
            recipient_digest([address])
            validate_email(address)
    except (Closed, ValidationError):
        return False
    return to[0].isascii() and len({a.casefold() for a in addresses}) == len(addresses)


def _visible_rows(message):
    # A prefetch for staff or history may include blind copies. Never use those.
    if "recipients" in getattr(message, "_prefetched_objects_cache", {}):
        return [r for r in message.recipients.all() if r.recipient_type in ("to", "cc")]
    return list(
        message.recipients.filter(recipient_type__in=("to", "cc")).order_by("pk")
    )


def _recipients(message):
    rows = _visible_rows(message)
    to = [r.address for r in rows if r.recipient_type == "to"]
    cc = [r.address for r in rows if r.recipient_type == "cc"]
    digest = recipient_digest(to)
    metadata = message.metadata
    need(isinstance(metadata, dict))
    saved = metadata.get("address_book")
    if "address_book" in metadata:
        need(isinstance(saved, dict) and saved.get("mode") in ("book", "manual"))
        need(saved.get("to") == to and saved.get("cc") == cc)
    if cc:
        need(valid_book_route(saved) and saved.get("mode") == "book")
        digest = fingerprint(["insurer-request-roles-v1", to, cc])
    return digest, rows, to, cc


def recipient_binding(message):
    return _recipients(message)[0]


def _address_proof(message, task, expected):
    digest, rows, to, cc = _recipients(message)
    need(digest == expected)
    metadata = message.metadata
    saved = metadata.get("address_book")
    p = task.payment_schedule
    policy = p.policy
    addresses = metadata.get("insurer_emails_snapshot")
    need(isinstance(addresses, list) and len(addresses) <= 2)
    need(all(isinstance(a, str) and a for a in addresses))
    signed = "billing_request_v1" in metadata
    book = saved and saved["mode"] == "book"
    need(not saved or ("evidence" in saved) == signed)
    if book or signed:
        need(book and valid_book_route(saved))
        scope = dict(
            purpose="request",
            task=task.pk,
            payment_id=p.pk,
            branch_id=policy.branch_id,
            insurer_id=policy.insurer_id,
            manager_id=policy.leasing_manager_id,
        )
        if saved.get("direction"):
            scope.update(
                policy_id=p.policy_id, insurance_type_id=policy.insurance_type_id
            )
        need(
            all(
                k in saved and type(saved[k]) is type(v) and saved[k] == v
                for k, v in scope.items()
            )
        )
        if signed:
            need(saved["evidence"] == 1)
            need(
                metadata["billing_request_v1"]
                == request_evidence(task, message.subject, saved)
            )
        if signed or cc or to[0] not in addresses:
            # A route version may have been replaced or removed since dispatch.
            # Authorize the original To only, never a copy or a current directory value.
            proof = [
                "request-book-v1",
                saved,
                metadata.get("billing_request_v1"),
                addresses,
                [(r.pk, r.recipient_type, r.address) for r in rows],
            ]
            return to, proof, sha(to[0].lower())

    # Preserve the pre-existing receipt format. One old address may have moved
    # or disappeared since the original send. Two-To cases keep their own guard.
    need(
        len(set(v.casefold() for v in addresses)) == len(addresses)
        and all(addresses.count(address) == 1 for address in to)
    )
    if len(to) == 2:
        need(len(addresses) == 2 and addresses == list(policy.insurer.emails))
    primary, secondary = (addresses + ["", ""])[:2]
    if not policy.insurer.email_primary and addresses == list(policy.insurer.emails):
        primary, secondary = "", policy.insurer.email_secondary
    return (
        to,
        [
            primary,
            secondary,
            addresses,
            rows[0].pk if len(to) == 1 else [r.pk for r in rows],
        ],
        None,
    )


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


def snapshot(cfg, *, details=False, with_sender=False):
    """For a trusted operator in Flow. Returns a digest and the internal parent, never log either."""
    period, rows = observe_month(
        date.fromisoformat(cfg["period"] + "-01"),
        payment_id=cfg["payment"],
        show_cc=True,
    )
    need(len(rows) == 1)
    (row,) = rows
    return row_snapshot(cfg, row, period, details=details, with_sender=with_sender)


def row_snapshot(cfg, row, period, *, details=False, with_sender=False):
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
    sent, proof, sender = _address_proof(m, task, cfg["recipient"])
    expected = build_insurer_request_email_payload(task, sent)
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
        *proof,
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
    revision = fingerprint(data)
    result = (revision, parent)
    if details:
        need(revision == cfg["rule"]["revision"])
        result += (p.amount, policy.policy_number)
    return result + (sender,) if with_sender else result


def checked(request, cfg):
    need(config() == cfg)
    identity(request, cfg)
    version, parent, sender = snapshot(cfg, with_sender=True)
    # The old personal OAuth probe cannot verify a routed reply author.
    need(sender is None)
    need(hmac.compare_digest(version, cfg["rule"]["revision"]))
    need(config() == cfg)
    return parent
