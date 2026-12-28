from datetime import date, timedelta

import pytest
from django.urls import reverse

from apps.address_book.models import Channel, Contact
from .test_addresses import group, reviewer
from .test_attention import totals
from .test_book_rules import pair, route
from .test_observer import (
    MONTH,
    User,
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)


pytestmark = pytest.mark.django_db


def forward_rule(p, *, payment=None):
    c = Contact.objects.create(status="active", branch=p.policy.branch)
    keys = []
    for name in ("to", "copy"):
        target = Channel.objects.create(
            contact=c, kind="email", status="active", value=f"{name}@example.org"
        )
        keys.append(f"channel:{target.pk}")
    return route(p, *keys, purpose="forward", payment=payment)


def test_february_reconciliation_before_pagination(admin, monkeypatch):
    due = date(2027, 2, 10)
    ready = [make_payment(f"A-{i}", "Казань", company="A", due=due) for i in range(5)]
    pair(ready[0])
    route(ready[0], "email_primary")
    forward_rule(ready[0])
    missing = [make_payment(f"B-{i}", company="B", due=due) for i in range(26)]
    pair(missing[0])
    missed = [make_payment(f"C-{i}", company="C", due=due) for i in range(9)]
    manual = make_payment("check", due=due)
    manual.alliance_paid = True
    manual.save(update_fields=["alliance_paid"])
    query = {"period": "2027-02"}
    with read_only(monkeypatch):
        result = admin.get(index(), query | {"scope": "addresses"})
        assert totals(result) == dict(help=1, addresses=35, info=0, waiting=0)
        assert [i["request"] for i in result.context["missing_routes"]] == [26, 9]
        assert not any(i["forward"] for i in result.context["missing_routes"])
        assert result.context["page"].paginator.count == 35
        assert "ближайший срок 27.01.2027" in result.content.decode()
        for p, expected in ((ready[0], True), (missed[0], False)):
            page = admin.get(index(), query | {"q": p.policy.policy_number})
            card = admin.get(detail(p), query)
            for row in (page.context["page"][0], card.context["row"]):
                assert row.destinations == dict(request=expected, forward=expected)
                assert row.attention == ("" if expected else "addresses")
            for response in (page, card):
                html = response.content.decode()
                assert "Адресат не подтверждён" not in html
                assert ("адрес выбран" in html) == expected
                assert (
                    "адресаты выбраны" not in html and "уточните адресатов" not in html
                )
                assert "@example.org" not in html
                assert "address_groups" not in response.context


def test_approval_exclusion_and_independent_forwarding(reviewer, monkeypatch):
    p, q = make_payment("A"), make_payment("B")
    insurer = pair(p)
    route(p, "email_primary")
    forward_rule(q, payment=q.pk)
    request = group(reviewer)
    assert (
        reviewer.post(
            reverse("digital_employees:addresses"),
            {
                "token": request["token"],
                "action": "confirm",
                "members": [p.pk],
                "address": insurer.email_primary,
            },
            secure=True,
        ).status_code
        == 302
    )
    for user in (None, User.objects.create_user("desk", is_staff=True)):
        if user:
            reviewer.force_login(user)
        with read_only(monkeypatch):
            inbox = reviewer.get(index(), MONTH, secure=True)
            assert [r.payment.pk for r in inbox.context["page"]] == [q.pk]
            result = reviewer.get(index(), MONTH | {"scope": "all"}, secure=True)
            rows = {r.payment.pk: r for r in result.context["page"]}
            assert rows[p.pk].destinations == dict(request=True, forward=False)
            assert rows[q.pk].destinations == dict(request=False, forward=True)
            assert not rows[p.pk].attention and rows[q.pk].attention == "addresses"
            assert all(not r.forward_due for r in rows.values())
            for payment in (p, q):
                card = reviewer.get(detail(payment), MONTH, secure=True)
                assert card.context["row"].destinations == rows[payment.pk].destinations
            if user:
                assert "@example.org" not in result.content.decode()
            else:
                assert result.context["address_groups"][0]["items"][0]["project"][
                    "to"
                ] == [insurer.email_primary]


@pytest.mark.parametrize("elapsed", [1, 2])
def test_visible_two_day_reminder(admin, monkeypatch, elapsed):
    p = make_payment(status="requested")
    email = make_email(p, "sent", attempts=("sent",))
    stamp = email.sent_at - timedelta(days=elapsed)
    email.sent_at = email.sending_started_at = stamp
    email.save(update_fields=["sent_at", "sending_started_at"])
    email.delivery_attempts.update(started_at=stamp, finished_at=stamp)
    with read_only(monkeypatch):
        page = admin.get(index(), MONTH)
        card = admin.get(detail(p), MONTH)
        assert totals(page)["waiting"] == 1
        assert totals(page)["help"] == int(elapsed == 2)
        for response in (page, card):
            text = response.content.decode()
            assert ("Счёт пришёл напрямую?" in text) == (elapsed == 2)
            assert "Прямого ответа пока нет" not in text
