"""Только учебные вопросы и графики. Проверяем сохранение, откат и пропуски."""

import json
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.db import transaction
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone

from apps.policies.models import PaymentSchedule
from ..models import BillyQuestionEvent as Event, BillingTask
from . import paid_questions as paid, questions
from .test_observer import TODAY, User, local, make_payment

pytestmark = pytest.mark.django_db


def opened(p, *, version=1, private=False, reason="duplicate", result=""):
    return Event.objects.create(
        payment_id=p.pk,
        version=version,
        period_code="2027-01",
        reason=reason,
        title="Проверьте письмо",
        owner_id=123,
        owner_name="Учебный сотрудник",
        since=timezone.now(),
        private=private,
        open=True,
        result=result,
    )


def report(*args):
    stream = StringIO()
    call_command("close_paid_billy_questions", *args, stdout=stream)
    return json.loads(stream.getvalue())


def test_inline_payment_closes_after_commit_even_after_task_removal(
    client, django_capture_on_commit_callbacks
):
    p = make_payment()
    old = opened(p, private=True)
    client.force_login(User.objects.create_superuser("editor"))
    link = reverse(
        "policies:update_payment_date", args=[p.policy_id, p.pk, "paid_date"]
    )
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(link, {"value": TODAY.isoformat(), "original": ""})
        assert response.status_code == 204
        assert not BillingTask.objects.filter(payment_schedule=p).exists()
        assert Event.objects.count() == 1
    old.refresh_from_db()
    current = Event.objects.get(version=2)
    assert old.open and not current.open and paid.is_automatic(current)
    assert current.checked_at and not current.result
    assert current.owner_id == old.owner_id and current.since == old.since
    assert current.private and not questions.visible(
        current, SimpleNamespace(pk=124, is_superuser=True)
    )
    assert current.reason == old.reason and current.title == old.title
    assert (
        f"{TODAY:%d.%m.%Y}" in current.outcome and "не исключает" in current.next_step
    )
    assert not paid.close_if_paid(p.pk)
    p.refresh_from_db()
    assert p.paid_date == TODAY
    assert Event.objects.count() == 2


def test_flag_only_unsaved_and_rolled_back_dates_do_not_close(
    django_capture_on_commit_callbacks,
):
    p = make_payment()
    opened(p)
    with django_capture_on_commit_callbacks(execute=True):
        p.alliance_paid = True
        p.save(update_fields=["alliance_paid"])
        with transaction.atomic():
            p.paid_date = TODAY
            p.save(update_fields=["paid_date"])
            transaction.set_rollback(True)
    assert not paid.close_if_paid(p.pk)
    with django_capture_on_commit_callbacks(execute=True):
        row = PaymentSchedule.objects.filter(pk=p.pk)
        row.update(paid_date=TODAY)
        row.update(paid_date=None)
    assert Event.objects.get().open and not paid.reconcile()


@pytest.mark.parametrize("bulk", [True, False])
def test_paid_batch_closes_only_latest_open_questions_then_allows_new_claim(
    django_capture_on_commit_callbacks, bulk
):
    first, second, unpaid = [make_payment(f"DEM-{i}") for i in range(3)]
    for p in (first, second, unpaid):
        opened(p, reason="payment")
    with django_capture_on_commit_callbacks(execute=True):
        if bulk:
            first.paid_date = second.paid_date = TODAY
            PaymentSchedule.objects.bulk_update(
                [first, second, unpaid], ["paid_date"], batch_size=1
            )
        else:
            PaymentSchedule.objects.filter(pk__in=(first.pk, second.pk)).update(
                paid_date=TODAY
            )
    assert set(
        Event.objects.filter(open=False).values_list("payment_id", flat=True)
    ) == {first.pk, second.pk}
    assert BillingTask.objects.count() == 3
    assert paid.reconcile() == 0
    PaymentSchedule.objects.filter(pk=first.pk).update(paid_date=None)
    closed = Event.objects.get(payment_id=first.pk, version=2)
    assert not closed.open and paid.is_automatic(closed)
    opened(first, version=3)
    assert not paid.close_if_paid(first.pk)
    with django_capture_on_commit_callbacks(execute=True):
        PaymentSchedule.objects.filter(pk=first.pk).update(paid_date=TODAY)
    assert not Event.objects.get(payment_id=first.pk, version=4).open


def test_recovery_preview_no_write_then_idempotent_apply(monkeypatch):
    p, unrelated = make_payment("DEMO-A"), make_payment("DEMO-B")
    # Оплаты до появления нового обработчика.
    with monkeypatch.context() as patch:
        patch.setattr(paid, "schedule_check", lambda *a, **kw: None)
        PaymentSchedule.objects.update(paid_date=TODAY)
    opened(p)
    assert report() == dict(mode="preview", eligible=1, closed=0, remaining=1)
    assert Event.objects.get().open
    assert report("--apply") == dict(mode="apply", eligible=1, closed=1, remaining=0)
    assert report("--apply") == dict(mode="apply", eligible=0, closed=0, remaining=0)
    assert not Event.objects.filter(payment_id=unrelated.pk).exists()
    assert Event.objects.count() == 2 and BillingTask.objects.count() == 2


def test_check_failure_does_not_undo_staff_save_or_log_details(
    django_capture_on_commit_callbacks, monkeypatch, caplog
):
    p = make_payment()
    opened(p)

    def broken(*args, **kwargs):
        raise RuntimeError("private-test-marker")

    monkeypatch.setattr(paid, "close_if_paid", broken)
    with django_capture_on_commit_callbacks(execute=True):
        p.paid_date = TODAY
        p.save(update_fields=["paid_date"])
    p.refresh_from_db()
    assert p.paid_date == TODAY and Event.objects.get().open
    assert (
        "private-test-marker" not in caplog.text and "close_paid_billy" in caplog.text
    )


def test_return_in_parallel_preserves_human_result_and_privacy(monkeypatch):
    p = make_payment()
    opened(p)
    PaymentSchedule.objects.filter(pk=p.pk).update(paid_date=TODAY)
    original = QuerySet.get_or_create

    def competing_return(qs, **kwargs):
        if qs.model is Event and kwargs["version"] == 2:
            opened(p, version=2, private=True, result="Проверяю.")
        return original(qs, **kwargs)

    monkeypatch.setattr(QuerySet, "get_or_create", competing_return)
    assert paid.close_if_paid(p.pk)
    assert Event.objects.get(version=2).result == "Проверяю."
    last = Event.objects.get(version=3)
    assert last.private and not last.result and paid.is_automatic(last)
