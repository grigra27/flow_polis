"""Пополнение задач без открытия легаси. Только синтетические платежи."""

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django_celery_beat.schedulers import ModelEntry

from apps.communications.models import OutboundEmail
from apps.policies.models import PaymentSchedule, Policy

from .models import BillingPeriod, BillingTask, BillingTaskEvent
from .observer.test_observer import DUE, TODAY, local, make_payment, read_only
from .services import create_missing_billing_tasks, visible_period_months
from .tasks import backfill_billing_tasks

pytestmark = pytest.mark.django_db


def test_scheduled_backfill_all_visible_months(settings, monkeypatch, mailoutbox):
    name = "billing-backfill-missing"
    entry = ModelEntry.from_entry(name, **settings.CELERY_BEAT_SCHEDULE[name])
    assert entry.task == backfill_billing_tasks.name
    assert entry.schedule.run_every == timedelta(minutes=15)
    months = visible_period_months(TODAY)
    dates = [*months[:-1], date(2027, 6, 30)]
    for due in [date(2026, 10, 31), *dates, date(2027, 7, 1)]:
        make_payment(str(due), due=due, period=False)
    with patch("apps.billing.tasks.sync_period", side_effect=AssertionError):
        assert backfill_billing_tasks.run() == 8
    assert not mailoutbox and not OutboundEmail.objects.exists()
    assert BillingPeriod.objects.count() == BillingTask.objects.count() == 8
    assert BillingTaskEvent.objects.count() == 8
    tasks = BillingTask.objects.order_by("payment_schedule__due_date")
    for task, due in zip(tasks, dates, strict=True):
        assert task.due_date == due
        assert task.period.starts_on == due.replace(day=1)
        assert task.invoice_request_deadline == due - timedelta(days=14)
        event = task.events.get()
        assert event.event_type == BillingTaskEvent.EVENT_CREATED
        assert event.new_status == task.status == BillingTask.STATUS_TO_REQUEST
    with read_only(monkeypatch):
        assert backfill_billing_tasks.run() == 0


def test_backfill_keeps_existing_tasks_and_skips_ineligible():
    existing = make_payment("existing", status=BillingTask.STATUS_REQUESTED)
    wrong = BillingPeriod.objects.create(year=2026, month=11)
    BillingTask.objects.filter(payment_schedule=existing).update(
        period=wrong, invoice_request_deadline=TODAY, comment="Заметка"
    )
    stale = make_payment("stale")
    PaymentSchedule.objects.filter(pk=stale.pk).update(paid_date=TODAY)
    before = list(BillingTask.objects.values())
    paid = make_payment("paid", task=False)
    PaymentSchedule.objects.filter(pk=paid.pk).update(paid_date=TODAY)
    first = make_payment("first", task=False)
    PaymentSchedule.objects.filter(pk=first.pk).update(installment_number=1)
    for field in ("policy_active", "broker_participation"):
        payment = make_payment(field, task=False)
        Policy.objects.filter(pk=payment.policy_id).update(**{field: False})
    dfa = make_payment("dfa", task=False)
    Policy.objects.filter(pk=dfa.policy_id).update(
        dfa_active=False, dfa_deactivation_date=DUE - timedelta(days=1)
    )
    make_payment("archive", due=TODAY, task=False)
    BillingPeriod.objects.filter(month=12).update(status=BillingPeriod.STATUS_ARCHIVED)
    assert create_missing_billing_tasks(TODAY) == 0
    assert list(BillingTask.objects.values()) == before
    assert not BillingTaskEvent.objects.exists()


def test_payment_and_concurrent_task_rechecked_after_selection(monkeypatch):
    first = make_payment("first", task=False)
    second = make_payment("second", task=False)
    third = make_payment("third", task=False)
    create = BillingTask.objects.get_or_create

    def concurrent(**kwargs):
        if kwargs["payment_schedule_id"] == first.pk:
            PaymentSchedule.objects.filter(pk=second.pk).update(paid_date=TODAY)
            create(payment_schedule_id=third.pk, defaults=kwargs["defaults"])
        return create(**kwargs)

    monkeypatch.setattr(BillingTask.objects, "get_or_create", concurrent)
    assert create_missing_billing_tasks(TODAY) == 1
    assert BillingTask.objects.count() == 2
    assert BillingTaskEvent.objects.get().task.payment_schedule_id == first.pk
    assert not BillingTask.objects.filter(payment_schedule=second).exists()


def test_backfill_rolls_back_task_if_event_fails():
    make_payment(period=False)
    with patch.object(BillingTaskEvent, "save", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            create_missing_billing_tasks(TODAY)
    assert not BillingTask.objects.exists()
    assert not BillingPeriod.objects.exists()
