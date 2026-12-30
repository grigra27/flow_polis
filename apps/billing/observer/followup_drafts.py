"""A closed staff decision may prepare one director-only draft, never a send."""
from datetime import date

from django.contrib.auth import get_user_model
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from apps.accounts.context_processors import can_manage_digital_employees
from apps.communications.models import OutboundEmail
from apps.policies.models import PaymentSchedule
from ..mail_builders import build_insurer_request_email_payload
from ..models import BillingPeriod, BillingTask, BillingTaskEvent, BillyQuestionEvent
from . import daily, handover, one_case, one_invoice, pilot_letters
from .decisions import stamp
from .forward_projects import claim
from .one_contract import Closed, need, sha
from .one_reply import Book
from .service import REQUEST, observe_month
from .waiting import annotate_waiting

EXPLANATION = {
    "remind": "Напоминаем о нашем предыдущем запросе. Счёт пока не получен.",
    "correction": "Сумма в полученном счёте отличается от графика. Просим проверить сумму и выставить исправленный счёт.",
}
UNAVAILABLE = (
    "Не удалось подтвердить историю запроса. Сверьте переписку и ответ вручную."
)
RESERVED = "По взносу уже начинали подготовку черновика. Проверьте его в Assistant. Второй черновик Билли не создаст."


def _book(parent):
    return Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=parent)))


def _digest(row, receipt):
    p, t = row.payment, row.task
    m = row.letters[0].email
    return one_invoice.signature(
        [
            "billy-followup-v1",
            p.pk,
            p.policy_id,
            t.pk,
            t.period_id,
            t.period.code,
            str(t.period.updated_at),
            str(p.amount),
            str(p.due_date),
            str(p.updated_at),
            p.year_number,
            p.installment_number,
            str(p.policy.updated_at),
            str(t.updated_at),
            str(t.requested_at),
            str(row.deadline),
            str(row.transfer),
            [e.pk for e in row.events],
            m.pk,
            m.message_id,
            m.sent_by_id,
            str(m.sent_at),
            str(m.updated_at),
            m.subject,
            m.body_text,
            m.body_html,
            m.headers,
            m.metadata,
            [
                (a.pk, a.status, str(a.started_at), str(a.finished_at))
                for a in m.attempts
            ],
            list(
                m.recipients.filter(recipient_type__in=("to", "cc"))
                .order_by("pk")
                .values_list("pk", "recipient_type", "address")
            ),
            t.build_letter_subject(),
            t.build_letter_text(),
            receipt,
        ]
    )


def snapshot(row):
    """Bind the click to its exact question, source and latest result, without publishing them."""
    book = _book(sha(row.letters[0].email.message_id))
    book.prefix = "invoice_late_"
    late = book.read("result")
    book.prefix = "invoice_batch_"
    return _digest(row, late or book.read("result"))


def _letter(task, action):
    payload = build_insurer_request_email_payload(task, [])
    body = payload["body_text"]
    tail = "\n\nПросим направить счет для дальнейшей передачи в оплату."
    need(body.count(tail) == 1)
    body = body.replace(tail, "\n\n" + EXPLANATION[action] + tail)
    need(body.startswith("Добрый день.\n\nПросим выставить счет на "))
    need("Не оплачивать" not in body and "ТЕСТ БИЛЛИ" not in payload["subject"] + body)
    return dict(
        subject=payload["subject"],
        body_text=body,
        body_html=task._wrap_letter_html(body),
    )


def _receipt(row, user):
    p, t, mail = row.payment, row.task, row.letters[0].email
    parent = sha(mail.message_id)
    book = _book(parent)
    # Never combine a separate interactive chain or an unfinished late answer.
    for prefix in ("", "invoice_", "invoice_pdf_", "invoice_amount_", "invoice_net_"):
        book.prefix = prefix
        need(book.unused())
    audience = one_invoice.signature(
        [user.pk, "polis.insflow.ru", p.pk, t.period.code, parent]
    )
    record, _ = one_invoice.batch_result(book, audience)
    if book.prefix == "invoice_batch_":
        book.prefix = "invoice_late_"
        need(book.unused())
    if not record:
        return None
    need(record.get("step") == "result" and user.is_superuser)
    cfg = dict(
        owner=user.pk,
        payment=p.pk,
        policy=p.policy_id,
        branch=p.policy.branch_id,
        insurer=p.policy.insurer_id,
        task=t.pk,
        mail=mail.pk,
        period=t.period.code,
        ledger=one_invoice.LEDGER,
        recipient=one_case.recipient_binding(mail),
        rule=dict(parent=parent, source=record["source"], revision=record["revision"]),
    )
    need(one_case.row_snapshot(cfg, row, t.period)[0] == record["revision"])
    return record


def _check(row, action, actor, today):
    need(can_manage_digital_employees(actor) and handover.enabled())
    p, t = row.payment, row.task
    need(daily.in_scope(p.due_date.replace(day=1), today))
    need(t and t.is_actual and t.period.status == BillingPeriod.STATUS_ACTIVE)
    need(
        t.status == BillingTask.STATUS_REQUESTED
        and not t.comment.strip()
        and not t.sent_to_leasing_at
    )
    need(
        p.policy.dfa_active and p.amount > 0 and not p.paid_date and not p.alliance_paid
    )
    need(not any(e.event_type == BillingTaskEvent.EVENT_SYNCED for e in row.events))
    need(
        not PaymentSchedule.objects.filter(policy_id=p.policy_id, due_date=p.due_date)
        .exclude(pk=p.pk)
        .exists()
    )
    need(
        row.source_available
        and row.state == "requested"
        and row.proposal
        and not row.issues
    )
    need(len(row.letters) == 1 and row.requests == 1 and not row.forwards)
    letter = row.letters[0]
    m = letter.email
    need(
        letter.accepted
        and m.kind == REQUEST
        and len(letter.attempts) == 1
        and m.sent_at <= timezone.now()
    )
    need(
        m.message_id
        and not OutboundEmail.objects.filter(message_id=m.message_id)
        .exclude(pk=m.pk)
        .exists()
    )
    need(not m.attachments.exists())
    receipt = _receipt(row, actor)
    if action == "remind":
        need(row.waiting and (receipt is None or receipt["status"] == "absent"))
    else:
        need(
            action == "correction"
            and receipt
            and receipt["status"] == "preliminary"
            and receipt["plan"] == p.amount * 100
            and receipt["bill"] != receipt["plan"]
        )
    draft = _letter(t, action)
    pilot_letters.staff_letter(draft, "request")
    return receipt, draft


def notice(row, action, user):
    """Use only within an already authorised question. No private receipt details."""
    from .scheduled_drafts import _book as reservation

    try:
        last = claim(row.payment.pk)
        if last and (last.decision_data or {}).get("block_delivery"):
            return (
                "Сотрудник подтвердил повторную отправку. Новое письмо заблокировано."
            )
        if not reservation(row.payment.pk).unused():
            return RESERVED
        today = timezone.localdate()
        if not daily.in_scope(row.payment.due_date.replace(day=1), today):
            return "Этот месяц вне расписания Билли. Проверьте запрос вручную."
        if action == "correction" and getattr(row, "invoice_tone", None) != "conflict":
            return UNAVAILABLE
        _check(row, action, user, today)
    except Exception:
        return UNAVAILABLE
    return ""


def _candidate(event, owner, today):
    data = event.decision_data
    need(not data.get("block_delivery"))
    need(data["mode"] == ("waiting" if data["action"] == "remind" else "amount"))
    need(event.checked_at and event.since <= event.checked_at <= timezone.now())
    need(type(data["source"]) is int and data["action"] in EXPLANATION)
    actor = get_user_model().objects.get(pk=event.owner_id)
    month = next(
        m for m in daily.months(today) if m.strftime("%Y-%m") == event.period_code
    )
    _, rows = observe_month(month, payment_id=event.payment_id, show_cc=True)
    (row,) = rows
    need(data["key"] == stamp(row))
    need(
        data.get("review_key") != [data["key"], data.get("invoice_revision")]
        or not data.get("review")
    )
    annotate_waiting(rows, today)
    receipt, draft = _check(row, data["action"], actor, today)
    if event.private or receipt:
        need(actor.pk == owner.pk and actor.is_superuser)
    need(
        data["source"] == row.letters[0].email.pk
        and data["snapshot"] == _digest(row, receipt)
    )
    revision = one_invoice.signature(
        ["billy-followup-draft-v1", owner.pk, event.pk, event.version, data, draft]
    )
    return revision, draft


def collect(today, owner, exclude, pending):
    """Rebuild on both list and reserve. Never replace an ordinary draft or a claim."""
    periods = [m.strftime("%Y-%m") for m in daily.months(today)]
    latest = BillyQuestionEvent.objects.filter(
        payment_id=OuterRef("payment_id")
    ).order_by("-version")
    events = (
        BillyQuestionEvent.objects.filter(
            decision_data__action__in=tuple(EXPLANATION),
            period_code__in=periods,
            open=False,
            version=Subquery(latest.values("version")[:1]),
        )
        .exclude(payment_id__in=exclude)
        .order_by("payment_id")
    )
    held = 0
    for event in events:
        pk = event.payment_id
        if (event.decision_data or {}).get("block_delivery"):
            held += int(pending.pop(pk, None) is not None)
            continue
        if pk in pending:
            # Conflicting first and follow-up requests must not compete for one slot.
            del pending[pk]
            held += 1
            continue
        try:
            # An expired decision should not raise an alarm on every later run.
            if date.fromisoformat(event.decision_data["until"]) < today:
                continue
            pending[pk] = _candidate(event, owner, today)
        except (
            Closed,
            StopIteration,
            OSError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            get_user_model().DoesNotExist,
        ):
            held += 1
    return held
