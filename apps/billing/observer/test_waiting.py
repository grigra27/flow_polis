"""Read-only reminders use the original request and only the visible result."""
from datetime import UTC, date, datetime, timedelta

import pytest
from . import attention, guidance, invoice_list

from .handover import advise
from .service import FORWARD, observe_month
from .test_observer import (
    JAN,
    TODAY,
    OutboundEmailRecipient,
    local,
    make_email,
    make_payment,
)
from .waiting import annotate_waiting

pytestmark = pytest.mark.django_db


def step(row, today=TODAY, receipt=None):
    """Exercise the shared presentation logic without depending on the old partial."""
    if receipt and receipt.get("status"):
        invoice_list.display_result(row, receipt)
    attention.classify(row, today, invoice_tone=getattr(row, "invoice_tone", None))
    guidance.annotate(
        row,
        today,
        archived=bool(row.task and row.task.period.status == "archived"),
        viewer_id=None,
    )
    tip = row.guidance
    return " ".join(
        (tip.question, tip.why, tip.action, getattr(row, "response_note", ""))
    )


def requested():
    p = make_payment(status="requested")
    return make_email(p, "sent", attempts=("sent",))


def test_moscow_midnight_and_deadline(django_assert_num_queries):
    email = requested()
    OutboundEmailRecipient.objects.create(email=email, address="other@example.org")
    # At 21:00 UTC the day has already changed in Moscow. A task timestamp
    # is not required, nor does the number of To addresses affect the age.
    sent = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
    email.sent_at = email.sending_started_at = sent
    email.save(update_fields=["sent_at", "sending_started_at"])
    email.delivery_attempts.update(started_at=sent, finished_at=sent)
    _, rows = observe_month(JAN)
    (row,) = rows
    assert row.requests == 1
    with django_assert_num_queries(0):
        for today, days, phrase in (
            (TODAY, 0, "сегодня"),
            (TODAY + timedelta(days=1), 1, "1 день"),
            (TODAY + timedelta(days=3), 3, "3 дня"),
            (row.transfer, 11, "11 дней"),
            (row.transfer + timedelta(days=1), 12, "12 дней"),
        ):
            annotate_waiting(rows, today)
            assert row.waiting.days == days
            assert row.waiting.urgent == (today >= row.transfer)
            assert row.waiting.overdue == (today > row.transfer)
            html = step(row, today)
            assert row.waiting and phrase in html
            assert html.count("Ждём ответа") == int(days < 2 and today < row.transfer)
            assert ("Проверьте, не пришёл ли счёт напрямую." in html) == (
                days >= 2 and today < row.transfer
            )
            assert row.attention == (
                "help" if days >= 2 or today >= row.transfer else "waiting"
            )
            assert attention.groups([row])["waiting"][1] == [row]
            assert "27.12.2026" in html
            assert ("служебную почту сегодня" in html) == (today >= row.transfer)
            assert ("Срок передачи в Альянс прошёл" in html) == (today > row.transfer)
            assert "повторно" in html and "other@example.org" not in html
        annotate_waiting(rows, TODAY - timedelta(days=1))
        assert row.waiting is None


@pytest.mark.parametrize(
    "status",
    [None, "absent", "same", "different", "policy", "stale", "review", "unconfirmed"],
)
def test_only_visible_absence_keeps_waiting(status):
    requested()
    _, rows = observe_month(JAN)
    (row,) = rows
    annotate_waiting(rows, TODAY)
    receipt = dict(status=status, equal=status == "same") if status else None
    advise(row, receipt, JAN)
    annotate_waiting(rows, TODAY)
    html = step(row, receipt=receipt)
    assert row.guidance.question and row.guidance.action
    if status and status != "absent":
        assert row.guidance.target == "invoice"
        assert (row.attention == "help") == (status != "same")
    assert ("Ждём ответа" in html) == (status in (None, "absent"))
    assert ("в проверенной служебной почте" in html) == (status == "absent")
    if status is None:
        assert "здесь не показан" in row.next_action and "Прямого ответа" not in html
        assert "Следующая проверка" not in html and "повторно" in html
    if status == "absent":
        assert "Следующая проверка" in html and "Не отправляйте запрос повторно" in html


@pytest.mark.parametrize(
    "case", ["duplicate", "forward", "failed", "marked", "archive", "draft"]
)
def test_risk_priority(case):
    p = make_payment(status="requested")
    if case != "marked":
        make_email(p, "sent", attempts=("sent",))
    if case == "duplicate":
        make_email(p, "sent", attempts=("sent",))
    elif case == "forward":
        make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    elif case == "failed":
        make_email(p, "failed", attempts=("failed",))
    elif case == "archive":
        period = p.billing_task.period
        period.status = period.STATUS_ARCHIVED
        period.save(update_fields=["status"])
    elif case == "draft":
        make_email(p, "draft")
    _, rows = observe_month(JAN)
    annotate_waiting(rows, TODAY)
    (row,) = rows
    assert row.waiting is None and "Ждём ответа" not in step(row)
    if case == "duplicate":
        assert "Сверьте получателей" in step(row)


def test_waiting_works_before_and_after_visible_result(django_assert_num_queries):
    requested()
    _, rows = observe_month(JAN)
    (row,) = rows
    with django_assert_num_queries(0):
        advise(row, {"status": "absent"}, JAN)
        annotate_waiting(rows, TODAY)
        assert row.waiting and "Следующая проверка" in step(row)
        advise(row, {"invoice": True, "ticket": "training"}, JAN)
        assert not row.waiting and "Ждём ответа" not in step(row)
        assert "Сверьте счёт из ответа" in step(row)
        advise(row, {"invoice": True, "message": "Сверка не завершена."}, JAN)
        assert "Сверка не завершена." in row.next_action
        assert "Следующая проверка" not in step(row)
        assert "Ждём ответа" not in step(row)
        annotate_waiting(rows, TODAY)
        assert not row.waiting


def test_past_address_never_overrides_duplicate():
    p = make_payment(status="sent_to_leasing")
    make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    _, rows = observe_month(JAN)
    (row,) = rows
    from .book_rules import MULTIPLE

    row.issues.append(MULTIPLE)
    annotate_waiting(rows, TODAY)
    text = step(row)
    assert "Уточнять прежний адрес страховщика не нужно" in text
    assert "Получение письма не подтверждено" in text
    make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    _, rows = observe_month(JAN)
    (row,) = rows
    row.issues.append(MULTIPLE)
    annotate_waiting(rows, TODAY)
    assert "Сверьте получателей" in step(row) and "Уточнять прежний адрес" not in step(
        row
    )
