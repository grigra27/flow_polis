from datetime import date, datetime, UTC

import pytest
from django.db import connection
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.address_book.models import Channel, Contact
from ..models import BillingPeriod, BillingTaskEvent, BillyQuestionEvent
from . import journey
from .service import FORWARD
from .test_book_rules import route, pair
from .test_observer import (
    User,
    admin,
    detail,
    index,
    local,
    make_payment,
    make_email,
    read_only,
)
from .test_questions import question, post
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db


def screen(client, monkeypatch, **filters):
    with read_only(monkeypatch):
        page = client.get(reverse("digital_employees:readiness"), filters, secure=True)
        assert page.status_code == 200
        assert (
            "no-store" in page["Cache-Control"]
            and page["Referrer-Policy"] == "no-referrer"
        )
        return page


def test_queue_uses_real_horizon_and_groups_before_pagination(admin, monkeypatch):
    first = make_payment("P1", "Север", due=date(2027, 1, 29))
    for i in (2, 3):
        make_payment(f"P{i}", "Север", due=date(2027, 1, 29))
    for i in range(4):
        make_payment(f"Q{i}", f"Центр-{i}", due=date(2027, 1, 30))
    for i in range(17):
        p = make_payment(f"S{i}", status="sent_to_leasing")
        make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    make_payment("OUTSIDE", due=date(2027, 2, 10))
    response = screen(admin, monkeypatch, period="2026-12", handler="mine", q="other")
    text = response.content.decode()
    c = response.context
    assert c["totals"]["total"] == 24 and c["totals"]["forwarded"] == 17
    assert c["totals"]["later"] == 7 and c["totals"]["missing"] == 7
    assert c["missing_pairs"] == len(c["pairs"]) == 5
    assert c["pairs"][0]["missing"] == 3
    assert c["first"]["date"] == date(2027, 1, 15)
    assert c["first"]["status"] == "free"
    assert c["upcoming"]["count"] == 1 and "OUTSIDE" not in text
    assert detail(first) + "?period=2027-01#question" in text
    query = f"insurer={first.policy.insurer_id}&amp;branch={first.policy.branch_id}"
    assert f"tab=route&amp;purpose=request&amp;{query}" in text
    assert f"tab=contacts&amp;{query}" in text and "Где уточнить адреса" not in text
    assert "Gmail" in text and "без копий" in text
    assert "hidden-body" not in text and "requests@insurer.example" not in text
    assert reverse("digital_employees:readiness") in admin.get(index()).content.decode()


def test_date_sync_and_paid_mark_block_regardless_of_routes(admin, monkeypatch):
    due = date(2027, 2, 12)
    sync = make_payment("Перенос", due=due)
    pair(sync)
    route(sync, "email_primary")
    yes = make_payment("Точно", due=due)
    no = make_payment("Оплата", due=due)
    no.alliance_paid = True
    no.save(update_fields=["alliance_paid"])
    BillingTaskEvent.objects.create(
        task=sync.billing_task, event_type=BillingTaskEvent.EVENT_SYNCED
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2027, 1, 31, 8, tzinfo=UTC))
    admin.force_login(User.objects.get(username="demo"))
    page = screen(admin, monkeypatch)
    assert page.context["totals"]["due"] == 3
    assert page.context["totals"]["blocked"] == 2
    assert page.context["totals"]["future"] == 2
    assert page.context["totals"]["missing"] == 0
    by_id = {case["pk"]: case for case in page.context["pairs"][0]["cases"]}
    assert "Срок менялся" in by_id[sync.pk]["reason"]
    assert "оплаты" in by_id[no.pk]["reason"]
    assert not by_id[yes.pk]["reason"] and by_id[yes.pk]["future"]
    assert "one@example.org" not in page.content.decode()


def test_question_visibility_and_current_rule(admin, monkeypatch):
    p = make_payment()
    pair(p)
    assert post(admin, p, question(admin, p).token).status_code == 302
    assert screen(admin, monkeypatch).context["first"]["status"] == "mine"
    admin.force_login(User.objects.create_user("other", is_staff=True))
    assert screen(admin, monkeypatch).context["first"]["owner"] == "demo"
    BillyQuestionEvent.objects.update(
        private=True, owner_name="PRIVATE-USER", result="PRIVATE-ENTRY"
    )
    text = screen(admin, monkeypatch).content.decode()
    assert "PRIVATE" not in text
    route(p, "email_primary")
    assert screen(admin, monkeypatch).context["totals"]["missing"] == 0
    forward_rule(p)
    assert not screen(admin, monkeypatch).context["first"]["future"]


def test_queue_access_and_inactive_month(client, settings, monkeypatch):
    url = reverse("digital_employees:readiness")
    assert client.get(url).status_code == 302
    client.force_login(User.objects.create_user("ordinary"))
    assert client.get(url).status_code == 403
    client.force_login(User.objects.create_user("staff", is_staff=True))
    make_payment()
    BillingPeriod.objects.update(status=BillingPeriod.STATUS_ARCHIVED)
    assert not screen(client, monkeypatch).context["pairs"]
    settings.DIGITAL_EMPLOYEES_ENABLED = False
    assert client.get(url).status_code == 404


def test_same_pair_query_budget(admin, monkeypatch):
    p = make_payment()
    pair(p)
    route(p, "email_primary")
    forward_rule(p)

    def measure():
        with CaptureQueriesContext(connection) as queries:
            screen(admin, monkeypatch)
        return len(queries)

    measure()
    few = measure()
    for i in range(26):
        make_payment(f"Другой-{i}")
    many = measure()
    assert many == few
    print("readiness SQL for 1 and 27:", few, many)


@pytest.mark.parametrize("state", ["missing", "draft", "unconfirmed", "stale"])
def test_pdf_is_only_confirmed_for_completed_private_draft(state):
    from types import SimpleNamespace

    row = SimpleNamespace(
        requests=1, forwards=0, state="requested", source_available=True
    )
    project = dict(
        prepared=True, original_state=state, original_notice="Проверка документа"
    )
    journey.annotate(row, project)
    shown = render_to_string("billing/observer/handover.html", {"handover": project})
    assert "Проверка документа" in shown
    assert ("ob-file-confirmed" in shown) == (state == "draft")
    assert any(
        x.label == "Черновик в Assistant" and x.state == "confirmed"
        for x in row.journey
    ) == (state == "draft")


def test_manual_reply_notice_is_not_a_request_blocker(admin, monkeypatch):
    p = make_payment()
    pair(p)
    other = make_payment("Внутренний")
    route(other, "email_primary")
    contact = Contact.objects.create(status="active", insurer=p.policy.insurer)
    channel = Channel.objects.create(
        contact=contact, kind="email", status="active", value="outside@example.org"
    )
    route(p, f"channel:{channel.pk}", payment=p.pk)
    response = screen(admin, monkeypatch)
    assert response.context["totals"]["missing"] == 0
    cases = {item["pk"]: item for item in response.context["pairs"][0]["cases"]}
    assert cases[p.pk]["manual"] and not cases[other.pk]["manual"]
    assert "вручную" in response.content.decode()
    with read_only(monkeypatch):
        desk = admin.get(index(), {"period": "2027-01", "scope": "all"})
        card = admin.get(detail(p), {"period": "2027-01"})
        clean = admin.get(detail(other), {"period": "2027-01"})
    assert card.context["row"].destinations["request"] is True
    assert "проверьте ответ вручную" in card.content.decode()
    assert "Не повторяйте запрос" in card.content.decode()
    assert "Ответ проверьте вручную" in desk.content.decode()
    assert "проверьте ответ вручную" not in clean.content.decode()
    for page in (response, card, desk, clean):
        assert "outside@example.org" not in page.content.decode()


def test_missing_future_route_does_not_promote_waiting_request(admin, monkeypatch):
    later = make_payment("Срок впереди", due=date(2027, 1, 31))
    earlier = make_payment(
        "Срочная передача", city="Речной", due=date(2027, 1, 4), status="requested"
    )
    make_email(earlier, "sent", attempts=("sent",))
    response = screen(admin, monkeypatch)
    assert response.context["first"]["pk"] == later.pk
    assert response.context["totals"]["future"] == 2
    assert all(
        c["pk"] != earlier.pk
        for group in response.context["pairs"]
        for c in group["cases"]
    )
    forward_rule(earlier)
    updated = screen(admin, monkeypatch).context
    assert updated["first"]["pk"] == later.pk and updated["totals"]["future"] == 1


def test_group_links_open_without_exposing_recipients(admin, monkeypatch):
    from html import unescape
    import re

    p = make_payment("LINK")
    pair(p)
    forward = screen(admin, monkeypatch).content.decode()
    prefix = reverse("address_book:index")
    urls = {
        unescape(h)
        for h in re.findall('href="([^"]*)"', forward)
        if h.startswith(prefix + "?tab=")
    }
    assert len(urls) == 3
    for target in urls:
        assert admin.get(target).status_code == 200
    assert (
        'id="question"' in admin.get(detail(p), {"period": "2027-01"}).content.decode()
    )
