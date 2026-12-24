from datetime import date

import pytest

from . import one_case, one_invoice
from .book_rules import MULTIPLE
from .test_invoice_list import signed_payment
from .test_observer import (
    FORWARD,
    MONTH,
    User,
    admin,
    counts,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db
DEC = {"period": "2026-12"}


def totals(page):
    return {k: count for k, _, count in page.context["attention_counters"]}


def two_addresses(p):
    insurer = p.policy.insurer
    insurer.email_primary = "first@example.test"
    insurer.email_secondary = "second@example.test"
    insurer.save()


def forward(number, due, *, duplicate=False):
    p = make_payment(number, due=due, status="sent_to_leasing")
    for _ in range(2 if duplicate else 1):
        make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    return p


def test_december_priority_and_original_review(admin, monkeypatch):
    due = date(2026, 12, 26)
    sent = [forward(f"S{i}", due) for i in range(8)]
    two_addresses(sent[0])
    pending = [make_payment(f"P{i}", due=due) for i in range(2)]
    for p in pending:
        p.billing_task.comment = "private-demo-comment"
        p.billing_task.save()
    duplicates = [forward(f"D{i}", due, duplicate=True) for i in range(2)]
    with read_only(monkeypatch):
        page = admin.get(index(), DEC)
        assert counts(page) == (12, 12, 0, 12)
        assert totals(page) == dict(help=4, addresses=0, info=8, waiting=0)
        assert [r.payment.pk for r in page.context["page"]][:4] == [
            p.pk for p in duplicates + pending
        ]
        urgent = admin.get(index(), DEC | {"scope": "help"})
        assert len(urgent.context["page"]) == 4
        assert "Срок запроса прошёл" in urgent.content.decode()
        assert "private-demo-comment" not in urgent.content.decode()
        assert len(admin.get(index(), DEC | {"scope": "review"}).context["page"]) == 12
        only = admin.get(index(), DEC | {"scope": "info"})
        assert len(only.context["page"]) == 8
        card = admin.get(detail(sent[0]), DEC | {"scope": "info"})
        assert card.context["row"].issues == [MULTIPLE]
        for res in (only, card):
            text = res.content.decode()
            assert "Для сведения" in text and "Повторно не отправляйте" in text
            assert "Сверьте историю отправок вручную" not in text
        risk = admin.get(detail(duplicates[0]), DEC).context["row"]
        assert not risk.address_info_only and risk.attention == "help"


def test_future_address_search_and_payment_warning(admin, monkeypatch):
    due = date(2027, 1, 29)
    future = [make_payment(f"TEST-{n}", due=due) for n in range(7)]
    two_addresses(future[0])
    forward("INFO", due)
    p = forward("PAID", due)
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    query = MONTH | {
        "scope": "addresses",
        "q": "TEST",
        "cluster": "1",
        "state": "pending",
    }
    with read_only(monkeypatch):
        page = admin.get(index(), MONTH)
        assert totals(page) == dict(help=1, addresses=7, info=1, waiting=0)
        assert page.context["page"][0].payment.pk == p.pk
        card = admin.get(detail(p), MONTH)
        assert card.context["row"].attention == "help"
        assert "дата оплаты не заполнена" in card.content.decode()
        group = admin.get(index(), query)
        assert totals(group) == dict(help=0, addresses=7, info=0, waiting=0)
        assert len(group.context["page"]) == 7
        for response in (group, admin.get(detail(future[0]), query)):
            text = response.content.decode()
            for part in ("scope=addresses", "q=TEST", "cluster=1", "state=pending"):
                assert part in text
            assert "Уточнить адреса" in text


def test_urgent_waiting_is_also_help(admin, monkeypatch):
    payment = make_payment("DUE", due=date(2026, 12, 29), status="requested")
    make_email(payment, "sent", attempts=("sent",))
    with read_only(monkeypatch):
        for scope in ("waiting", "help"):
            response = admin.get(index(), DEC | {"scope": scope})
            assert totals(response) == dict(help=1, addresses=0, info=0, waiting=1)
            assert [r.payment.pk for r in response.context["page"]] == [payment.pk]
        row = admin.get(detail(payment), DEC).context["row"]
        assert row.waiting.urgent and row.attention == "help"


def test_waiting_filter_uses_visible_results_before_pagination(
    client, monkeypatch, tmp_path
):
    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(one_case.ENV, "synthetic")
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    owner = User.objects.create_superuser("owner")
    client.force_login(owner)
    signed_payment(owner, "DONE", ledger, second="other@example.test")
    signed_payment(owner, "PAIR", ledger, second="other@example.test", waiting=True)
    monkeypatch.setattr("apps.billing.observer.views.PAGE_SIZE", 1)
    with read_only(monkeypatch):
        result = client.get(index(), MONTH | {"scope": "waiting"}, secure=True)
        assert totals(result)["waiting"] == 1
        assert result.context["page"].paginator.count == 1
        assert result.context["page"][0].payment.policy.policy_number == "PAIR"
        assert "private@training.example" not in result.content.decode()
        done = client.get(index(), MONTH | {"q": "DONE"}, secure=True)
        assert totals(done)["waiting"] == 0
        assert done.context["page"][0].waiting is None
    client.force_login(User.objects.create_user("staff", is_staff=True))
    with read_only(monkeypatch):
        public = client.get(index(), MONTH, secure=True)
        assert totals(public)["waiting"] == 2
        assert "Предварительно совпадает" not in public.content.decode()


def test_changed_case_is_not_a_waiting_reminder(client, monkeypatch, tmp_path):
    from .test_observer import OutboundEmailAttachment

    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(one_case.ENV, "synthetic")
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    owner = User.objects.create_superuser("review")
    client.force_login(owner)
    mail = signed_payment(owner, "CHANGED", ledger, waiting=True)
    OutboundEmailAttachment.objects.create(
        email=mail, file="test.pdf", original_filename="training.pdf"
    )
    card_url = detail(mail.content_object.payment_schedule)
    with read_only(monkeypatch):
        page = client.get(index(), MONTH | {"scope": "help"}, secure=True)
        assert totals(page) == dict(help=1, addresses=0, info=0, waiting=0)
        card = client.get(card_url, MONTH, secure=True)
        for row in (page.context["page"][0], card.context["row"]):
            assert row.attention == "help" and row.waiting is None
