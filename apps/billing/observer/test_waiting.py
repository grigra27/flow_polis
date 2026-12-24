"""Read-only reminders use the original request and only the visible result."""
from datetime import UTC, date, datetime, timedelta

import pytest
from django.template.loader import render_to_string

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


def step(row):
    return render_to_string("billing/observer/step.html", {"item": row})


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
            html = step(row)
            assert html.count("Ждём ответа") == 1 and phrase in html
            assert "27.12.2026" in html
            assert ("служебную почту сегодня" in html) == (today >= row.transfer)
            assert ("срок прошёл" in html) == (today > row.transfer)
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
    html = step(row)
    assert row.next_action in html
    assert ("Ждём ответа" in html) == (status in (None, "absent"))
    assert ("в проверенной служебной почте" in html) == (status == "absent")
    if status is None:
        assert "здесь не показан" in html and "Прямого ответа" not in html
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
        assert "Сверьте адресатов" in step(row)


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
        assert "Сверка не завершена." in step(row)
        annotate_waiting(rows, TODAY)
        assert not row.waiting


def test_past_address_never_overrides_duplicate():
    p = make_payment(status="sent_to_leasing")
    make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    _, rows = observe_month(JAN)
    (row,) = rows
    row.address_info_only = True
    text = step(row)
    assert "Уточнять адрес для прошлого запроса не нужно" in text
    assert "Доставка не подтверждена" in text
    make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    _, rows = observe_month(JAN)
    (row,) = rows
    row.address_info_only = True
    assert "Сверьте адресатов" in step(row) and "Уточнять адрес" not in step(row)
