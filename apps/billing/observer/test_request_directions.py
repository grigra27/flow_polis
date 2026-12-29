"""Synthetic Ingosstrakh invoices. No mailbox, dispatch or real addresses."""
from datetime import date, datetime, UTC
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.address_book import directions, services
from apps.address_book.models import Contact, Channel, Route
from apps.insurers.models import InsuranceType
from ..contact_book import lookup, snapshot, check_retry
from ..mail_builders import build_insurer_request_email_payload
from ..models import BillingTask, BillyQuestionEvent
from . import (
    addresses,
    book_rules,
    daily,
    one_invoice,
    recipient_review,
    rule_questions,
)
from .test_addresses import reviewer
from .test_book_rules import pair
from .test_observer import (
    JAN,
    MONTH,
    OutboundEmail,
    User,
    detail,
    index,
    local,
    make_email,
    make_payment,
)
from .test_paid_questions import opened
from .test_questions import question, post
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db


def case(number, name="КАСКО"):
    p = make_payment(number, company="Ингосстрах", due=date(2027, 1, 29))
    change(p, name)
    return p


def change(p, name):
    p.policy.insurance_type = InsuranceType.objects.get_or_create(name=name)[0]
    p.policy.save(update_fields=["insurance_type"])


def setup_rule(p, code, address, *, payment=None):
    policy = p.policy
    contact = Contact.objects.create(
        status="active", insurer=policy.insurer, directions=[code]
    )
    contact.branches.add(policy.branch)
    channel = Channel.objects.create(
        contact=contact, kind="email", status="active", value=address
    )
    key = f"channel:{channel.pk}"
    pool = services.options(
        "request", policy.insurer_id, policy.branch_id, direction=code
    )
    return Route.objects.create(
        scope=directions.scope(
            f"request:{policy.insurer_id}:{policy.branch_id}:{payment}", code
        ),
        purpose="request",
        insurer_id=policy.insurer_id,
        branch_id=policy.branch_id,
        payment_id=payment,
        version=1,
        author_id=1,
        status="active",
        targets=[dict(role="to", key=key, stamp=pool[key]["stamp"])],
    )


def test_krasnodar_separate_questions_and_absolute_override(reviewer):
    a, b, c = case("A", "Спецтехника"), case("B", "Имущество"), case("C")
    company = pair(a)
    page = reviewer.get(index(), MONTH | {"scope": "addresses"}, secure=True)
    assert {g["direction"]: g["request"] for g in page.context["missing_routes"]} == {
        "equipment": 2,
        "kasko": 1,
    }
    groups = page.context["address_groups"]
    assert len(groups) == 2 and not any(g["options"] for g in groups)
    assert company.email_primary not in page.content.decode()
    listing = reviewer.get(
        index(), MONTH | {"scope": "addresses", "direction": "equipment"}, secure=True
    )
    assert {r.payment.pk for r in listing.context["page"]} == {a.pk, b.pk}
    assert (
        "direction=kasko"
        in reviewer.get(detail(c), MONTH, secure=True).content.decode()
    )
    plan = reviewer.get(reverse("digital_employees:readiness"), secure=True)
    assert plan.context["missing_pairs"] == 2
    for p in (a, b, c):
        opened(p, reason="request_rule")
    equipment = setup_rule(a, "equipment", "equipment@example.org")
    assert rule_questions.close_for_route(equipment.pk) == 2
    assert set(
        BillyQuestionEvent.objects.filter(open=False).values_list(
            "payment_id", flat=True
        )
    ) == {a.pk, b.pk}
    review = reviewer.get(index(), MONTH | {"recipients": "1"}, secure=True)
    assert review.context["confirmed"] == 2
    assert {g["direction"]: g["edit"] for g in review.context["pairs"]} == {
        "kasko": False,
        "equipment": True,
    }
    assert "direction=equipment&amp;edit=1" in review.content.decode()
    setup_rule(c, "kasko", "auto@example.org")
    setup_rule(b, "equipment", "once@example.org", payment=b.pk)
    rules = dict(book_rules.request_rules({p.pk: p for p in (a, b, c)}))
    assert [rules[p.pk]["to"][0] for p in (a, b, c)] == [
        "equipment@example.org",
        "once@example.org",
        "auto@example.org",
    ]
    forward_rule(c)
    assert all(book_rules.forward_ready({p.pk: p for p in (a, b, c)}).values())
    assert not OutboundEmail.objects.exists()


def test_stale_questions_and_groups_after_policy_change(reviewer):
    p = case("A")
    token = question(reviewer, p).token
    change(p, "Имущество")
    assert post(reviewer, p, token).status_code == 409
    assert not BillyQuestionEvent.objects.exists()
    setup_rule(p, "equipment", "team@example.org")
    owner = User.objects.get(username="reviewer")
    group = addresses.groups(JAN, owner)[0]
    change(p, "Спецтехника")
    assert (
        reviewer.post(
            reverse("digital_employees:addresses"),
            dict(
                action="confirm",
                address="team@example.org",
                members=[p.pk],
                token=group["token"],
            ),
            secure=True,
        ).status_code
        == 409
    )
    current = addresses.groups(JAN, owner)[0]
    assert (
        reviewer.post(
            reverse("digital_employees:addresses"),
            dict(
                action="confirm",
                address="team@example.org",
                members=[p.pk],
                token=current["token"],
            ),
            secure=True,
        ).status_code
        == 302
    )
    change(p, "КАСКО")
    setup_rule(p, "kasko", "another@example.org")
    updated = addresses.groups(JAN, owner)[0]
    assert not updated.get("decision") and not updated["items"][0]["rule"]["ready"]
    assert updated["options"] == ["another@example.org"]


def test_contact_ticket_retry_and_deliberate_manual_address(reviewer):
    p = case("A", "Спецтехника")
    company = pair(p)
    setup_rule(p, "equipment", "team@example.org")
    owner = User.objects.get(username="reviewer")
    task = p.billing_task
    content = reviewer.get(task.get_absolute_url(), secure=True).content.decode()
    assert 'data-email-suggest-target="insurerRecipientEmail"' not in content
    assert 'name="recipient_email"' in content and "direction=equipment" in content
    assert company.email_primary not in content
    ticket = lookup(task, "request", owner)["ticket"]
    request = SimpleNamespace(user=owner, POST={"address_pick": ticket})
    payload = build_insurer_request_email_payload(task, ["team@example.org"])
    snapshot(request, task, payload)
    email = SimpleNamespace(
        kind=payload["kind"],
        metadata=payload["metadata"],
        to_addresses=payload["to"],
        cc_addresses=[],
    )
    check_retry(task, email)
    old = BillingTask.objects.select_related(
        "payment_schedule__policy__insurance_type"
    ).get(pk=task.pk)
    change(p, "Имущество")
    with pytest.raises(ValidationError):
        snapshot(request, old, payload)
    task = BillingTask.objects.get(pk=task.pk)
    with pytest.raises(ValidationError):
        snapshot(request, task, payload)
    with pytest.raises(ValidationError):
        check_retry(task, email)
    request.POST = {}
    manual = build_insurer_request_email_payload(task, ["manual@example.org"])
    snapshot(request, task, manual)
    item = manual["metadata"]["address_book"]
    assert item["mode"] == "manual" and item["direction"] == "equipment"
    assert item["to"] == ["manual@example.org"]
    change(p, "Иное")
    assert not book_rules.resolve(p, "request")["ready"]
    assert not OutboundEmail.objects.exists()


def test_history_excludes_mismatched_task_and_other_department():
    a, b = case("A"), case("B", "Спецтехника")
    for p, subject in ((a, a), (b, b), (a, b)):
        sent = make_email(p, "sent", attempts=["sent"], address=f"{p.pk}@example.org")
        sent.subject = subject.billing_task.build_letter_subject()
        sent.save(update_fields=["subject"])
    pair = (a.policy.insurer_id, a.policy.branch_id)
    group = dict(insurer="Ингосстрах", branch="Краснодар")
    groups = {
        (*pair, code): dict(group, direction=code) for code in ("kasko", "equipment")
    }
    notes = recipient_review.history_notes(groups)
    assert all("Запросов в Flow — 1." in value for value in notes.values())
    rows = [dict(value=f"{p.pk}@example.org") for p in (a, b)]
    key = (*pair, "equipment")
    recipient_review.history_notes({key: groups[key]}, visible_rows=rows)
    assert [r["sent_count"] for r in rows] == [0, 1]
    assert "Нет подтверждённых" in recipient_review.history_notes({pair: group})[pair]


def test_same_team_type_change_invalidates_prepared_draft(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    monkeypatch.setattr(timezone, "now", lambda: datetime(2027, 1, 15, 9, tzinfo=UTC))
    owner = User.objects.create_superuser("owner")
    p = case("A", "Спецтехника")
    setup_rule(p, "equipment", "team@example.org")
    today = timezone.localdate()
    assert daily.projects(today, owner, save=True)["created"] == 1
    assert daily.projects(today, owner)["ready"] == 1
    change(p, "Имущество")
    assert daily.projects(today, owner)["ready"] == 0
    assert not OutboundEmail.objects.exists()
