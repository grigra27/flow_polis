"""План по сроку запроса и действующая очередь по месяцу взноса."""

from datetime import date, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.clients.models import Client

from ..models import BillingPeriod
from . import one_case, one_invoice
from .test_addresses import group, reviewer
from .test_book_rules import pair, route
from .test_invoice_list import signed_payment
from .test_observer import (
    FORWARD,
    MONTH,
    TODAY,
    User,
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)
from .test_paid_questions import opened
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db
DEC = {"period": "2026-12"}


def ready(p):
    pair(p)
    route(p, "email_primary")
    forward_rule(p)


def test_plan_shows_dfa_and_lessee_for_each_payment(admin, monkeypatch):
    current = make_payment("ПОЛИС-85", due=date(2026, 12, 31))
    following = make_payment("ПОЛИС-94")
    ready(current)
    policy = current.policy
    policy.dfa_number = "0317/Л-26"
    policy.client = Client.objects.create(
        client_name="Лизингополучатель <Демо>", alternative_name="Другой псевдоним"
    )
    policy.policyholder = Client.objects.create(client_name="Отдельный страхователь")
    policy.save(update_fields=["dfa_number", "client", "policyholder"])
    following.policy.dfa_number = ""
    following.policy.save(update_fields=["dfa_number"])

    with read_only(monkeypatch):
        html = admin.get(index(), DEC, secure=True).content.decode()
    plan = html.split('id="bd-plan"', 1)[1].split("</section>", 1)[0]
    header, first, second = plan.split("<li>")
    assert "<span>Номер ДФА</span>" in header and "<span>Клиент</span>" in header
    assert detail(current) + "?period=2026-12" in first and "Полис ПОЛИС-85" in first
    assert "Номер ДФА</span> 0317/Л-26" in first
    assert "Клиент</span> Лизингополучатель &lt;Демо&gt;" in first
    assert "Отдельный страхователь" not in plan and "Другой псевдоним" not in plan
    assert detail(following) + "?period=2027-01" in second
    assert "Номер ДФА</span> —" in second and "Клиент</span> Учебная компания" in second


def test_by_deadline_and_cross_year_with_no_address_leak(admin, monkeypatch):
    last = make_payment("END", due=date(2027, 1, 14))
    ready(last)
    make_payment("LATER", due=date(2027, 1, 15))
    today = make_payment("NOW", due=TODAY + timedelta(days=14))
    make_payment("LATE", due=TODAY + timedelta(days=13))
    question = make_payment("HELP", due=date(2027, 1, 3), company="Другой")
    for n, private in enumerate([False, True]):
        opened(make_payment(f"HELD-{n}"), private=private)
    with read_only(monkeypatch):
        page = admin.get(index(), DEC, secure=True)
        plan = page.context["month_plan"]
        assert [
            (x["row"].payment.pk, x["code"], x["stage"], x["date"]) for x in plan
        ] == [
            (today.pk, "2026-12", "today", TODAY),
            (last.pk, "2027-01", "planned", date(2026, 12, 31)),
        ]
        assert not any(x["address"] for x in plan)
        text = page.content.decode()
        assert "one@example.org" not in text
        block = text.split('id="bd-plan"', 1)[1].split("</section>", 1)[0]
        assert block.index("Полис NOW") < block.index("Полис END")
        assert detail(last) + "?period=2027-01" in block
        assert "Полис HELP" not in block and "Полис HELD" not in block
        assert "?period=2027-01&amp;scope=inbox#ob-worklist" in block
        assert page.context["next_questions"] == 1
        assert page.context["queue_count"] == 1
        other = admin.get(index(), MONTH, secure=True)
        assert [r.payment.pk for r in other.context["page"]] == [question.pk]
        assert [
            x["row"].payment.policy.policy_number for x in other.context["month_plan"]
        ] == ["LATER"]
        for x in plan:
            assert (
                admin.get(detail(x["row"].payment), {"period": x["code"]}).status_code
                == 200
            )


def test_only_current_reviewers_see_validated_request_targets(reviewer, monkeypatch):
    p = make_payment("A", due=date(2026, 12, 31))
    q = make_payment("B")
    ready(p)
    route(p, "email_primary", "email_secondary", version=2)
    route(q, "email_secondary", payment=q.pk)
    for secure, enabled, expected in [
        (True, "1", ["one@example.org", "two@example.org"]),
        (False, "1", ["", ""]),
        (True, "0", ["", ""]),
    ]:
        monkeypatch.setenv("BILLY_ADDRESS_REVIEW", enabled)
        with read_only(monkeypatch):
            page = reviewer.get(index(), DEC, secure=secure)
            assert [x["address"] for x in page.context["month_plan"]] == expected
            html = page.content.decode()
            copies = [x["cc"] for x in page.context["month_plan"]]
            assert copies == ([["two@example.org"], []] if expected[0] else [[], []])
            assert ("Копия · two@example.org" in html) == bool(expected[0])
            for address in ("one@example.org", "two@example.org"):
                assert (address in html) == (address in expected)


def test_in_progress_and_exclusions(admin, monkeypatch):
    waiting = make_payment("WAIT", status="requested")
    make_email(waiting, "sent", attempts=("sent",))
    queued = make_payment("QUEUE", due=date(2027, 1, 28))
    make_email(queued, "queued")
    sent = make_payment("SENT", status="sent_to_leasing")
    make_email(sent, "sent", kind=FORWARD, attempts=("sent",))
    paid = make_payment("PAID")
    paid.paid_date = TODAY
    paid.save()
    other = make_payment("MARK")
    other.alliance_paid = True
    other.save()
    make_payment("GAP", task=False)
    closed = make_payment("CLOSED", status="requested")
    make_email(closed, "sent", attempts=("sent",))
    closed.policy.dfa_active = False
    closed.policy.save()
    with read_only(monkeypatch):
        page = admin.get(index(), MONTH)
        assert [
            (x["stage"], x["row"].payment.pk) for x in page.context["month_plan"]
        ] == [
            ("waiting", waiting.pk),
            ("queued", queued.pk),
        ]


def test_verified_receipt_only_for_authorised_viewer(client, monkeypatch, tmp_path):
    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(one_case.ENV, "synthetic")
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    owner = User.objects.create_superuser("owner")
    signed_payment(owner, "SYNTHETIC", ledger)
    forward_rule(make_payment("DEMO", task=False))
    for user, expected in [
        (owner, "received"),
        (User.objects.create_user("staff", is_staff=True), "waiting"),
    ]:
        client.force_login(user)
        with read_only(monkeypatch):
            page = client.get(index(), MONTH, secure=True)
            assert [x["stage"] for x in page.context["month_plan"]] == [expected]
            assert "private@training.example" not in page.content.decode()


def test_no_work_on_archived_or_filtered_lists(admin):
    p = make_payment()
    ready(p)
    for query in [
        {"scope": "all"},
        {"scope": "inbox", "branch": "1"},
        {"handler": "mine"},
        {"q": "x"},
    ]:
        assert "month_plan" not in admin.get(index(), MONTH | query).context
    assert "month_plan" not in admin.get(detail(p), MONTH).context
    assert len(admin.get(index(), DEC).context["month_plan"]) == 1
    BillingPeriod.objects.update(status=BillingPeriod.STATUS_ARCHIVED)
    assert "month_plan" not in admin.get(index(), MONTH).context
    assert not admin.get(index(), DEC).context["month_plan"]
    for code in ["0002-01", "9998-12"]:
        assert not admin.get(index(), {"period": code}).context["month_plan"]


@pytest.mark.parametrize("due", [date(2026, 12, 31), date(2027, 1, 10)])
def test_same_queries_for_one_or_many_payments_in_plan(admin, monkeypatch, due):
    ready(make_payment("FIRST", due=due))

    def measure(count):
        with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
            page = admin.get(index(), DEC)
            assert len(page.context["month_plan"]) == count
        return len(queries)

    measure(1)
    before = measure(1)
    for n in range(26):
        make_payment(f"P-{n}", due=due)
    assert measure(27) == before


def test_post_returns_to_a_card_in_the_signed_group(reviewer):
    p, q = make_payment("A"), make_payment("B")
    insurer = pair(p)
    make_payment("OTHER", company="Другая")
    endpoint = reverse("digital_employees:addresses")
    for action, selected, expected in [("confirm", q.pk, q), ("revoke", 9999, p)]:
        data = dict(
            action=action,
            payment=selected,
            token=group(reviewer)["token"],
            address=insurer.email_primary,
            members=[p.pk, q.pk],
        )
        response = reviewer.post(endpoint, data, secure=True)
        assert response.url == detail(expected) + "?period=2027-01#addresses"


def test_do_not_plan_a_request_blocked_by_a_previous_decision(admin, monkeypatch):
    payment = make_payment("BLOCKED", due=date(2027, 1, 31))
    ready(payment)
    event = opened(payment)
    event.open = False
    event.decision_data = {"block_delivery": True}
    event.save(update_fields=["open", "decision_data"])
    with read_only(monkeypatch):
        response = admin.get(index(), MONTH)
        assert response.context["month_plan"] == []
        assert (
            not admin.get(index(), MONTH | {"scope": "month_billy"})
            .context["page"]
            .paginator.count
        )
        assert (
            admin.get(index(), MONTH | {"scope": "month_all"})
            .context["page"]
            .paginator.count
            == 1
        )
