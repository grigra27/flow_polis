"""DE-39 observational replay. No delivery or billing write capability."""
from collections import Counter
from datetime import UTC, datetime
import json
import re
import os

from django.db import connection, transaction
from django.utils import timezone

from apps.communications.models import (
    EmailDeliveryAttempt as Attempt,
    OutboundEmail as Email,
)
from apps.policies.models import Policy
from . import invoice_amount as rules, invoice_shadow as model, one_invoice
from .one_contract import HEX, fingerprint, need
from .one_reply import Book

SUFFIX = ".invoice_shadow_result"


def predict(views, body, method, *, single_pdf=True):
    """No target, original outgoing record, address, or employee decision here."""
    need(1 <= len(views) <= 3 and (method == "ocr" or len(views) == 1))
    mail = rules.normalized(body)
    if rules.withdrawal(mail) or rules.REVIEW.search(mail):
        return model.Proposal("withdrawal")
    if rules.CURRENCY.search(mail):
        return model.Proposal("currency")
    if method == "partial":
        return model.Proposal("partial")

    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = 900")
        index = model.PolicyIndex(
            Policy.objects.order_by().values_list("policy_number", flat=True).iterator()
        )
    views = tuple(dict.fromkeys(rules.normalized(v).strip() for v in views))
    observations = [model.predict_text(v, index) for v in views]
    for obs in observations:
        if obs.status in (
            "withdrawal",
            "currency",
            "conflict",
            "document",
            "encoding",
            "long_text",
        ):
            return model.Proposal(obs.status)
    marker_views = views
    if single_pdf and method in ("strict", "layout", "ocr"):
        observations, marker_views = model.recover_printed_policy(
            index, views, observations
        )
    choices = [
        model.propose(o, policy_text=marker)
        for o, marker in zip(observations, marker_views)
    ]
    for choice in choices:
        if choice.kind in ("conflict", "policy_marker_conflict"):
            return choice
    votes = [x for x in choices if x.cents is not None]
    numbers = {n for obs in observations for n in obs.numbers}
    amounts = {o.amount_cents for o in observations if o.amount_cents}
    amounts.update(p.cents for p in votes)
    if len(numbers) > 1 or len(amounts) > 1:
        return model.Proposal("conflict")
    if not votes:
        return model.Proposal(choices[0].kind)
    best = votes[0]
    if (
        single_pdf
        and method in ("strict", "layout", "ocr")
        and any(
            model.only_invalid_reference(text, best.number, index)
            for text, choice in zip(marker_views, choices)
            if choice.cents is not None
        )
    ):
        return model.Proposal("uncertain_policy")
    if best.number in index.duplicates:
        return model.Proposal("duplicate_number")
    if rules.conflicting(mail, best.cents):
        return model.Proposal("conflict")
    for text in [mail, *marker_views]:
        if any(p.rstrip(".") != best.number for p in model.marked_numbers(text)):
            return model.Proposal("policy_marker_conflict")
    if method == "ocr":
        if model.ocr_conflict(views, choices, best.cents):
            return model.Proposal("conflict")
        if len(votes) < 2:
            return model.Proposal("single_ocr")
    return best


def _proof(key, field, value):
    return one_invoice.signature(["de39", key, field, value])


def _book(key):
    need(HEX.fullmatch(key))
    book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=key)))
    book.prefix = "invoice_shadow_"
    return book


def remember(cfg, late, prediction, method, status, detail, policy, plan):
    """Join only after prediction and successful official verification. Once per leg."""
    if status == "absent":
        return
    need(detail in one_invoice.BATCH_STATUS[status])
    need(
        method in ("none", "strict", "partial", "layout", "ocr")
        or method in one_invoice.PDF_REASON
        or (
            status == "unconfirmed"
            and (method, detail) in (("doc", "no_pdf"), ("pdf_pair", "many_pdf"))
        )
    )
    key = fingerprint(["billy-shadow-v1", cfg["rule"]["parent"], late])
    book = _book(key)
    if prediction is None:
        reason = (
            detail
            if status in ("unconfirmed", "document_unavailable", "oversize")
            else "shadow_error"
        )
        prediction = model.Proposal(reason)
    proposed = prediction.cents is not None
    match_number = proposed and prediction.number == model.normalize_number(policy)
    match_amount = proposed and prediction.cents == plan * 100
    row = dict(
        v=1,
        key=key,
        task=cfg["task"],
        late=late,
        method=method,
        when=timezone.now().timestamp(),
        kind=prediction.kind,
        number=_proof(key, "number", prediction.number) if proposed else None,
        amount=_proof(key, "amount", prediction.cents) if proposed else None,
        prediction=(
            "match"
            if match_number and match_amount
            else "amount_differs"
            if match_number
            else "policy_differs"
            if proposed
            else "review"
        ),
        official=status,
        detail=detail,
    )
    if method in ("pdf_pair", "doc"):
        # Track blind accuracy separately. These files always need human review.
        row["candidate"] = row["prediction"]
        row["prediction"] = "review"
    data = dict(row, signature=one_invoice.signature(row))
    raw = json.dumps(data, separators=(",", ":")).encode()
    need(0 < len(raw) <= 1024)
    path = book.path("result")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        # On error clean up only our own incomplete file. Never touch a prior result.
        need(os.write(fd, raw) == len(raw))
        os.fsync(fd)
    except BaseException:
        if os.path.samestat(os.fstat(fd), path.lstat()):
            path.unlink()
        raise
    finally:
        os.close(fd)
    directory = os.open(book.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _comparison(row, text):
    """Compare only two fields in the later standard employee letter in memory."""
    if row.get("candidate", row["prediction"]) == "review":
        return "abstained"
    numbers = re.findall(r"(?im)^Номер полиса:[ \t]*([^\r\n]+)", text)
    sums = re.findall(
        r"(?im)^Сумма к оплате:[ \t]*([0-9 \xa0]+)[,.](\d{2})[ \t]*руб\.?[ \t]*\r?$",
        text,
    )
    if len(numbers) != 1 or len(sums) != 1:
        return "unreadable"
    cents = int("".join(sums[0][0].split())) * 100 + int(sums[0][1])
    same_number = row["number"] == _proof(
        row["key"], "number", model.normalize_number(numbers[0])
    )
    same_amount = row["amount"] == _proof(row["key"], "amount", cents)
    return "same_fields" if same_number and same_amount else "different_fields"


def _action(row):
    """Use accepted human sends only. A later request breaks the association."""
    emails = Email.objects.filter(
        content_type__app_label="billing",
        content_type__model="billingtask",
        object_id=row["task"],
        sent_at__gt=datetime.fromtimestamp(row["when"], UTC),
        status=Email.STATUS_SENT,
        kind__in=[
            Email.KIND_BILLING_INSURER_REQUEST,
            Email.KIND_BILLING_ALLIANCE_FORWARD,
        ],
    ).order_by("sent_at", "pk")
    messages = list(
        emails.values("pk", "sent_by_id", "kind", "body_text", "created_at")[:2]
    )
    if not messages:
        return "no_later_send"
    if len(messages) != 1:
        return "multiple_actions"
    m = messages[0]
    if not m["sent_by_id"] or m["created_at"].timestamp() <= row["when"]:
        return "not_new_staff_action"
    if (
        Attempt.objects.filter(
            email_id=m["pk"],
            status=Attempt.STATUS_SENT,
            finished_at__isnull=False,
            provider_response="smtp sent count: 1",
        ).count()
        != 1
    ):
        return "not_confirmed"
    if m["kind"] == Email.KIND_BILLING_INSURER_REQUEST:
        return "requested_again"
    return "forwarded_" + _comparison(row, m["body_text"])


def report(labels=None):
    """Read only. Optional explicit human labels have a separate denominator."""
    labels = dict(labels or {})
    total = Counter()
    bucket = Counter()
    staff = Counter()
    manual = Counter()
    checked = Counter()
    methods = Counter()
    candidates = Counter()
    receipts = []
    base = _book("0" * 64).base
    for path in base.glob("*" + SUFFIX):
        try:
            key = path.name.removesuffix(SUFFIX)
            row = _book(key).read("result")
            tag = row.pop("signature")
            need(
                tag == one_invoice.signature(row)
                and row["key"] == key
                and row["v"] == 1
            )
            receipts.append(row)
        except Exception:
            total["invalid_receipt"] += 1
    counts = Counter(r["task"] for r in receipts)
    for row in receipts:
        total["recorded"] += 1
        bucket[row["kind"]] += 1
        decision = row["prediction"]
        checked[decision] += 1
        methods[row["method"]] += 1
        if "candidate" in row:
            candidates[row["candidate"]] += 1
        total["ocr"] += row["method"] == "ocr"
        total["late"] += int(row["late"])
        total["official_warning_with_shadow_match"] += (
            decision == "match" and row["official"] != "preliminary"
        )
        staff[decision + "/" + _action(row)] += 1
        task = str(row["task"])
        if task in labels and counts[row["task"]] == 1:
            truth = labels.pop(task)
            would_pass = decision == "match"
            if truth == "reject":
                manual["false_pass" if would_pass else "held_rejection"] += 1
            else:
                manual["matched_approval" if would_pass else "missed_approval"] += 1
    manual["unmatched_or_ambiguous"] = len(labels)
    return dict(
        totals=total,
        reason=bucket,
        prediction=checked,
        method=methods,
        candidate=candidates,
        subsequent_actions=staff,
        explicit_labels=manual,
    )
