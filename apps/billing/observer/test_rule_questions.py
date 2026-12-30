"""Закрываем адресный вопрос только по подтвержденному правилу своего взноса."""

from datetime import timedelta

import pytest
from django.db import transaction
from django.urls import reverse

from apps.address_book.models import Route
from apps.address_book.services import forward_manager_scope, options
from apps.address_book.test_route_editor import save
from apps.insurers.models import LeasingManager
from ..models import BillyQuestionEvent as Event, BillingPeriod
from . import rule_questions
from .test_addresses import group, reviewer
from .test_book_rules import pair, route
from .test_observer import (
    MONTH,
    detail,
    index,
    TODAY,
    OutboundEmail,
    PaymentSchedule,
    local,
    make_payment,
)
from .test_paid_questions import opened
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("copy", [False, True])
def test_real_rule_form_rechecks_only_selected_operation(
    reviewer, django_capture_on_commit_callbacks, copy
):
    p, other, separate = (
        make_payment(),
        make_payment("B"),
        make_payment("C", city="Омск"),
    )
    pair(p)
    old = opened(p, reason="request_rule", private=True)
    opened(other, reason="duplicate")
    opened(separate, reason="request_rule")
    url = reverse(
        "address_book:index",
        query={
            "tab": "route",
            "purpose": "request",
            "branch": p.policy.branch_id,
            "insurer": p.policy.insurer_id,
        },
    )
    with django_capture_on_commit_callbacks(execute=True):
        cc = ["email_secondary"] if copy else []
        assert save(reviewer, url, to=["email_primary"], cc=cc).status_code == 302
        assert Event.objects.count() == 3
    current = Event.objects.get(version=2)
    assert current.payment_id == p.pk and current.private and not current.open
    assert (
        current.owner_id == old.owner_id and current.checked_at and not current.result
    )
    assert rule_questions.is_automatic(current)
    assert "@" not in current.outcome + current.next_step
    assert rule_questions.close_for_route(Route.objects.get().pk) == 0
    row = reviewer.get(detail(p), MONTH, secure=True).context["row"]
    assert not row.attention and not row.question_reasons
    assert row.destinations == {"request": True, "forward": False}
    assert p.pk not in {
        r.payment.pk for r in reviewer.get(index(), MONTH, secure=True).context["page"]
    }
    assert not OutboundEmail.objects.exists()


def test_request_exception_conflict_and_stale_scope(
    reviewer, django_capture_on_commit_callbacks
):
    p, q = make_payment("A"), make_payment("B")
    i = pair(p)
    decision = group(reviewer)
    assert (
        reviewer.post(
            reverse("digital_employees:addresses"),
            {
                "action": "confirm",
                "token": decision["token"],
                "address": i.email_secondary,
                "members": [p.pk],
            },
            secure=True,
        ).status_code
        == 302
    )
    for item in (p, q):
        opened(item, reason="request_rule")
    with django_capture_on_commit_callbacks(execute=True):
        route(p, "email_primary")
    assert not Event.objects.filter(open=False).exists()
    with django_capture_on_commit_callbacks(execute=True):
        route(p, "email_secondary", version=2)
    assert Event.objects.get(open=False).payment_id == p.pk


@pytest.mark.parametrize("case", ["stale", "expired", "paid", "archived", "rollback"])
def test_request_must_be_current_unique_and_live(
    django_capture_on_commit_callbacks, case
):
    p = make_payment()
    pair(p)
    if case == "paid":
        PaymentSchedule.objects.filter(pk=p.pk).update(paid_date=TODAY)
    opened(p, reason="request_rule")
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            result = route(p, "email_primary", "email_secondary")
            if case == "stale":
                # Invalidate the selected copy before the deferred check runs.
                type(p.policy.insurer).objects.filter(pk=p.policy.insurer_id).update(
                    email_secondary="changed@example.org"
                )
            if case == "expired":
                Route.objects.filter(pk=result.pk).update(
                    until=TODAY - timedelta(days=1)
                )
            if case == "archived":
                BillingPeriod.objects.update(status="archived")
            if case == "rollback":
                transaction.set_rollback(True)
    assert Event.objects.get().open


def test_forward_needs_copy_and_matching_manager(
    django_capture_on_commit_callbacks,
):
    p, q = make_payment("A"), make_payment("B")
    branch = p.policy.branch
    manager = LeasingManager.objects.create(
        branch=branch, name="Один", email="one@example.org"
    )
    backup = LeasingManager.objects.create(
        branch=branch, name="Два", email="other@example.org"
    )
    p.policy.leasing_manager = manager
    p.policy.save()
    for item in (p, q):
        opened(item, reason="forward_rule")
    pool = options("forward", None, branch.pk, manager.pk)
    targets = [
        dict(key=key, role=role, stamp=pool[key]["stamp"])
        for role, key in (("to", "manager"), ("cc", f"fixed:{backup.pk}"))
    ]
    for version in (1, 2):
        with django_capture_on_commit_callbacks(execute=True):
            Route.objects.create(
                scope=forward_manager_scope(branch.pk, manager.pk),
                branch=branch,
                purpose="forward",
                status="active",
                author_id=1,
                version=version,
                targets=targets[:version],
            )
        if version == 1:
            assert not Event.objects.filter(open=False).exists()
    assert Event.objects.get(open=False).payment_id == p.pk
    with django_capture_on_commit_callbacks(execute=True):
        forward_rule(q)
    assert Event.objects.filter(open=False).count() == 2
    assert not OutboundEmail.objects.exists()


def test_payment_arrives_during_resolution(monkeypatch):
    p = make_payment()
    pair(p)
    opened(p, reason="request_rule")
    result = route(p, "email_primary")
    resolve = rule_questions.book_rules.resolve

    def concurrent(*args):
        match = resolve(*args)
        PaymentSchedule.objects.filter(pk=p.pk).update(paid_date=TODAY)
        return match

    monkeypatch.setattr(rule_questions.book_rules, "resolve", concurrent)
    assert rule_questions.close_for_route(result.pk) == 0
    assert Event.objects.get().open


@pytest.mark.skipif(
    not hasattr(Event, "decision_data"), reason="Только для миграции DE-56"
)
def test_rule_check_does_not_lift_existing_delivery_block():
    p = make_payment()
    pair(p)
    Event.objects.create(
        payment_id=p.pk,
        version=1,
        period_code="2027-01",
        reason="request_rule",
        title="Кому писать?",
        owner_id=3,
        owner_name="Оператор",
        since=rule_questions.timezone.now(),
        open=True,
        private=False,
        decision_data={"action": "take", "block_delivery": True},
    )
    current = route(p, "email_primary")
    assert rule_questions.close_for_route(current.pk) == 1
    assert Event.objects.get(version=2).decision_data == {
        "action": "auto_rule",
        "block_delivery": True,
    }
