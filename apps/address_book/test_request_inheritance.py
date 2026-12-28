from datetime import date, timedelta

import pytest
from django.db import transaction
from django.utils import timezone

from apps.billing.models import BillyQuestionEvent as Event
from apps.billing.observer import book_rules, rule_questions
from apps.billing.observer.test_addresses import reviewer
from apps.billing.observer.test_book_rules import pair, route
from apps.billing.observer.test_observer import OutboundEmail, local, make_payment
from apps.billing.observer.test_paid_questions import opened
from apps.billing.observer.test_recipient_review import FILTER, index
from apps.billing.observer.test_route_status import forward_rule
from apps.insurers.models import LeasingManager
from .models import Route
from .services import forward_manager_scope, suggest
from .test_route_catalog import add

pytestmark = pytest.mark.django_db


def stop(rule, status="deleted"):
    return Route.objects.create(
        purpose=rule.purpose,
        insurer_id=rule.insurer_id,
        branch_id=rule.branch_id,
        payment_id=rule.payment_id,
        scope=rule.scope,
        version=rule.version + 1,
        status=status,
        until=rule.until,
        targets=[],
        author_id=1,
    )


@pytest.mark.parametrize("status", ["blocked", "deleted"])
def test_only_affected_requests_inherit_after_commit(
    status, django_capture_on_commit_callbacks
):
    p, exception, other = (
        make_payment("A"),
        make_payment("B"),
        make_payment("C", city="Омск"),
    )
    insurer = pair(p)
    common = add(insurer)
    branch = route(p, "email_secondary")
    precise = route(exception, "email_secondary", payment=exception.pk)
    for item in (p, exception, other):
        opened(item, reason="request_rule")
    assert book_rules.resolve(p, "request")["rule_id"] == branch.pk
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            change = stop(branch, status)
            assert not Event.objects.filter(open=False).exists()
    assert Event.objects.get(open=False).payment_id == p.pk
    assert rule_questions.close_for_route(change.pk) == 0
    answers = dict(book_rules.request_rules({item.pk: item for item in (p, exception)}))
    assert answers[p.pk]["rule_id"] == common.pk
    assert answers[p.pk]["to"] == [insurer.email_primary]
    assert answers[exception.pk]["rule_id"] == precise.pk
    assert not OutboundEmail.objects.exists()


@pytest.mark.parametrize("purpose", ["quote", "request"])
def test_deleted_history_never_restores_old_revisions(purpose):
    p = make_payment()
    i = pair(p)
    b = p.policy.branch
    common = add(i, purpose=purpose)
    branch = add(i, b, purpose=purpose, keys=("email_secondary",))
    args = dict(purpose=purpose, insurer_id=i.pk, branch_id=b.pk)
    stop(branch)
    assert suggest(**args)["rule_id"] == common.pk
    stop(common)
    assert suggest(**args)["rule_id"] is None
    blocked = add(i, b, version=3, keys=(), purpose=purpose, status="blocked")
    add(i, purpose=purpose, version=3)
    assert suggest(**args)["rule_id"] == blocked.pk and not suggest(**args)["ready"]


@pytest.mark.parametrize(
    "case",
    [
        "revoked",
        "expired",
        "quote",
        "explicit",
        "stale",
        "invalid_common",
        "duplicate_common",
        "malformed_common",
    ],
)
def test_no_fallback_on_protected_scope(case):
    p = make_payment()
    i = pair(p)
    b = p.policy.branch
    purpose = "quote" if case == "quote" else "request"
    common = add(i, purpose=purpose)
    if case == "duplicate_common":
        common.pk = None
        common.scope += ":duplicate"
        common.save()
    if case == "malformed_common":
        common.targets = [None]
        common.save()
    if case == "explicit":
        add(i, b, keys=(), status="blocked")
    else:
        until = timezone.localdate() - timedelta(days=1) if case == "expired" else None
        rule = add(i, b, purpose=purpose, keys=("email_secondary",), until=until)
        if case != "stale":
            stop(rule, "revoked" if case == "revoked" else "blocked")
        i.email_secondary = ""
        if case == "invalid_common":
            i.email_primary = ""
        i.save()
    assert not suggest(purpose=purpose, insurer_id=i.pk, branch_id=b.pk)["ready"]


def test_deleted_forward_manager_only_rechecks_affected_payment(
    django_capture_on_commit_callbacks,
):
    p, q = make_payment("A"), make_payment("B")
    branch = p.policy.branch
    manager = LeasingManager.objects.create(
        branch=branch, name="Учебный", email="one@example.org"
    )
    p.policy.leasing_manager = manager
    p.policy.save()
    common = forward_rule(p)
    exact = Route.objects.create(
        scope=forward_manager_scope(branch.pk, manager.pk),
        purpose="forward",
        branch=branch,
        version=1,
        status="active",
        targets=common.targets,
        author_id=1,
    )
    for item in (p, q):
        opened(item, reason="forward_rule")
    with django_capture_on_commit_callbacks(execute=True):
        stop(exact)
    assert Event.objects.get(open=False).payment_id == p.pk
    assert book_rules.resolve(p, "forward")["rule_id"] == common.pk


def test_no_check_after_rollback_or_unchanged_winner(
    django_capture_on_commit_callbacks,
):
    p = make_payment()
    i = pair(p)
    add(i)
    rule = stop(route(p, "email_secondary"), "blocked")
    opened(p, reason="request_rule")
    with django_capture_on_commit_callbacks(execute=True):
        stop(rule)
        with transaction.atomic():
            route(p, "email_secondary", version=4)
            transaction.set_rollback(True)
    assert Event.objects.get().open
    assert rule_questions.close_for_route(rule.pk) == 0


def test_review_does_not_link_to_deleted_rule(reviewer):
    p = make_payment(due=date(2027, 1, 28))
    pair(p)
    stop(route(p, "email_primary"))
    page = reviewer.get(index(), FILTER, secure=True)
    assert not page.context["pairs"][0]["edit"]


def test_billy_uses_shared_mailbox_without_claiming_a_sent_request(reviewer):
    from .models import Channel, Contact
    from apps.billing.observer.test_observer import MONTH, detail

    p = make_payment()
    insurer = pair(p)
    card = Contact.objects.create(name="Все города", insurer=insurer, status="active")
    address = Channel.objects.create(
        contact=card, kind="email", status="active", value="shared@example.org"
    )
    local_rule = route(p, "email_primary")
    add(insurer, keys=(f"channel:{address.pk}",))
    stop(local_rule, "blocked")
    page = reviewer.get(detail(p), MONTH, secure=True)
    assert page.status_code == 200
    row = page.context["row"]
    assert row.destinations["request"] and "request_rule" not in row.question_reasons
    assert "В Flow нет отметки об отправке запроса" in page.content.decode()
    assert f"Кому · {address.value}" in page.content.decode()
    assert "Адресат не подтверждён" not in page.content.decode()
    assert not OutboundEmail.objects.exists()
