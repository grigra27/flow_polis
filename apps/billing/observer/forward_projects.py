"""Scheduled, read-only Flow previews. No transport, approval, file or draft access."""
from django.utils import timezone
from .decisions import delivery_blocked

from ..models import BillyQuestionEvent
from . import book_rules, one_invoice, pilot_letters, pilot_original, shadow
from .one_contract import Closed, HEX, fingerprint, need, sha
from .one_reply import Book

PREFIX = "forward_project_"
BLOCKED = (
    "Проверьте по оригиналу номер полиса и сумму. Результат чтения не подтверждён."
)


def claim(payment_id):
    return (
        BillyQuestionEvent.objects.filter(payment_id=payment_id)
        .order_by("-version")
        .first()
    )


def independent(row, record, parent, late):
    """DE-39 can veto a decision, never promote a failed or missing primary reading."""
    need(record["pdf"] in ("strict", "layout", "ocr"))
    key = fingerprint(["billy-shadow-v1", parent, late])
    observation = shadow._book(key).read("result")
    if observation is None:
        return None
    signature = observation.pop("signature")
    p = row.payment
    need(
        signature == one_invoice.signature(observation)
        and observation["key"] == key
        and observation["v"] == 1
        and observation["task"] == row.task.pk
        and observation["late"] is late
        and observation["method"] == record["pdf"]
        and observation["official"] == record["status"]
        and observation["detail"] == record["detail"]
        and observation["prediction"] == "match"
        and observation["number"]
        == shadow._proof(
            key, "number", shadow.model.normalize_number(p.policy.policy_number)
        )
        and observation["amount"] == shadow._proof(key, "amount", record["bill"])
        and record["bill"] == record["plan"] == p.amount * 100
    )
    return signature


def _receipt(row, user):
    # Same audience as the scheduled invoice and the operator's original check.
    parent = sha(row.letters[0].email.message_id)
    audience = one_invoice.signature(
        [
            user.pk,
            "polis.insflow.ru",
            row.payment.pk,
            row.payment.due_date.strftime("%Y-%m"),
            parent,
        ]
    )
    book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=parent)))
    record, view = one_invoice.batch_result(book, audience)
    if not record or record.get("status") == "absent":
        return None
    need(
        record.get("status") == "preliminary"
        and record["detail"] == "clear"
        and view["equal"]
    )
    check = independent(row, record, parent, book.prefix == "invoice_late_")
    return record, check


def _book(row, user, receipt, rule, version, message):
    record, check = receipt
    need(rule["ready"] and rule["to"] and rule["rule_id"])
    # The key changes when a route changes, even with the same invoice.
    key = one_invoice.signature(
        [
            "flow-forward-v2",
            user.pk,
            row.payment.pk,
            row.task.pk,
            row.letters[0].email.pk,
            record["signature"],
            check,
            rule,
            version,
            message,
        ]
    )
    book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=key)))
    book.prefix = PREFIX
    return book


def _envelope(pin, message):
    """A rule can never supply pilot headers. Both renderings are signed as a unit."""
    need(set(message) == {"subject", "body", "body_html"})
    return dict(
        to=[pilot_letters.director(pin)],
        cc=[],
        bcc=[],
        attachments=[],
        **message,
    )


def _verify(book, saved, source, message):
    item = dict(saved)
    signature = item.pop("signature")
    need(set(item) == {"project", "source", "gmail_sha256", "letter", "at"})
    need(
        signature == one_invoice.signature(item)
        and item["project"] == book.parent
        and item["source"] == source
        and HEX.fullmatch(item["gmail_sha256"])
    )
    letter = _envelope(item["gmail_sha256"], message)
    need(item["letter"] == one_invoice.signature(letter))
    return letter


def prepare(row, user, policy, source, owner_tag, *, save, duplicate=False):
    """Return None when still waiting, False for a current project, True on creation."""
    p, t = row.payment, row.task
    need(
        set(policy) == {"gmail_sha256", "exclude"}
        and isinstance(policy["exclude"], list)
        and all(type(item) is int and item > 0 for item in policy["exclude"])
    )
    if p.pk in policy["exclude"]:
        return None
    receipt = _receipt(row, user)
    if not receipt:
        return None
    need(not duplicate)
    entry = claim(p.pk)
    need(not delivery_blocked(entry))
    record, _ = receipt
    need(source == record["source"] and HEX.fullmatch(policy["gmail_sha256"]))
    need(pilot_letters.handover.enabled())
    # Reconstruct the original request from the database and all signed receipt
    # stages. This is a preflight. It never opens the physical attachment.
    target, parent, *_ = pilot_original.current(
        p.pk, row.letters[0].email.pk, user.pk, source, owner_tag
    )
    need(
        target["receipt"] == fingerprint(record)
        and parent == row.letters[0].email.message_id
    )
    rule = book_rules.resolve(p, "forward")
    message = pilot_letters.forward_letter(t)
    book = _book(
        row,
        user,
        receipt,
        rule,
        entry.version if entry else 0,
        message,
    )
    saved = book.read("result")
    created = saved is None
    if created:
        if not save:
            return None
        data = dict(
            project=book.parent,
            source=source,
            gmail_sha256=policy["gmail_sha256"],
            letter=one_invoice.signature(_envelope(policy["gmail_sha256"], message)),
            at=timezone.now().isoformat(timespec="seconds"),
        )
        book.save("result", dict(data, signature=one_invoice.signature(data)))
        saved = book.read("result")
    _verify(book, saved, source, message)
    need(saved["gmail_sha256"] == policy["gmail_sha256"])
    if save:
        from .review_transfer import publish

        publish(row, rule, entry.version if entry else 0, message, book.parent, source)
    return created


def annotate(user, row, draft):
    """After the viewer-specific signed receipt and fresh snapshot have succeeded."""
    from . import forward_original

    state = forward_original.status(row.payment.pk)
    if state == "draft":
        state = "stale"  # only a revalidated, identical project can report success
    draft.update(
        prepared=False,
        pilot_to=False,
        notice="",
        original_state=state,
        original_notice=forward_original.NOTICES[state],
    )
    entry = claim(row.payment.pk)
    if delivery_blocked(entry):
        draft["notice"] = "Подготовка приостановлена, пока сотрудник разбирает вопрос."
        return
    if not draft["rule"]["ready"]:
        return
    try:
        receipt = _receipt(row, user)
        need(receipt)
        message = {k: draft[k] for k in ("subject", "body", "body_html")}
        book = _book(
            row,
            user,
            receipt,
            draft["rule"],
            entry.version if entry else 0,
            message,
        )
        saved = book.read("result")
        if not saved:
            draft[
                "notice"
            ] = "Для текущих данных проект ещё не подготовлен. Билли проверит их по расписанию."
            return
        letter = _verify(book, saved, receipt[0]["source"], message)
        from apps.policies.models import PaymentSchedule

        need(
            not PaymentSchedule.objects.filter(
                policy_id=row.payment.policy_id,
                due_date=row.payment.due_date,
                paid_date__isnull=True,
            )
            .exclude(pk=row.payment.pk)
            .exists()
        )
        pilot_letters.forward_month(row.payment.pk)
        from apps.core.date_utils import previous_business_day

        need(previous_business_day(row.payment.due_date) >= timezone.localdate())
    except (Closed, OSError, ValueError, TypeError, KeyError, AttributeError):
        draft[
            "notice"
        ] = "Подготовка проекта не подтверждена. Сверьте ответ и данные взноса."
        return
    state = forward_original.status(row.payment.pk, book.parent)
    draft.update(
        original_state=state,
        original_notice=forward_original.NOTICES[state],
        approval_digest=book.parent,
        prepared=True,
        pilot_to=True,
        subject=letter["subject"],
        body=letter["body"],
        body_html=letter["body_html"],
    )
    return book.parent
