from datetime import date

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .test_addresses import reviewer
from .test_book_rules import pair, route
from .test_observer import (
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db
FILTER = {"period": "2027-01", "recipients": "1"}


def test_cross_month_rules_and_permissions(reviewer, monkeypatch):
    p = make_payment("JAN", due=date(2027, 1, 29))
    q = make_payment("FEB", due=date(2027, 2, 14))
    make_payment("LATE", due=date(2027, 2, 15))
    make_payment("PAST", due=date(2027, 1, 14))
    make_payment("DONE", due=date(2027, 1, 31), status="requested")
    insurer = pair(p)
    assert reviewer.get(index(), FILTER).status_code == 403
    with read_only(monkeypatch):
        page = reviewer.get(index(), FILTER, secure=True)
        assert page.status_code == 200
        assert page.context["total"] == 2 and not page.context["confirmed"]
        assert len(page.context["pairs"]) == 1
        text = page.content.decode()
        assert "15.01" in text and "31.01" in text
        assert (
            detail(q) + "?period=2027-02" in text
            and detail(p) + "?period=2027-01" in text
        )
        assert "Нет подтверждённых запросов" in text
        assert "new=1#route-editor" in text
        assert insurer.email_primary not in text
        assert (
            "Адресаты по сроку запроса"
            in reviewer.get(
                index(), {"period": "2027-01"}, secure=True
            ).content.decode()
        )
    route(p, "email_primary")
    route(q, "email_secondary", payment=q.pk)
    page = reviewer.get(index(), FILTER, secure=True)
    assert page.context["confirmed"] == 2
    assert [c["address"] for c in page.context["pairs"][0]["cases"]] == [
        insurer.email_primary,
        insurer.email_secondary,
    ]
    assert "edit=1#route-editor" in page.content.decode()
    rule = reviewer.get(
        reverse("address_book:index"),
        dict(
            tab="route",
            purpose="request",
            branch=p.policy.branch_id,
            insurer=insurer.pk,
            edit=1,
        ),
        secure=True,
    )
    assert rule.status_code == 200
    monkeypatch.setenv("BILLY_ADDRESS_REVIEW", "0")
    assert reviewer.get(index(), FILTER, secure=True).status_code == 403


def test_only_address_reviewer(admin):
    assert admin.get(index(), FILTER, secure=True).status_code == 403
    assert "recipients=1" not in admin.get(index(), secure=True).content.decode()


def test_history_is_not_a_rule_and_cost_per_pair(reviewer, monkeypatch):
    for i in range(5):
        p = make_payment(f"old{i}", due=date(2027, 1, 28), status="requested")
        email = make_email(p, "sent", attempts=("sent",))
        email.subject = f"Запрос — Договор — old{i} — Краснодар — Вектор"
        email.save(update_fields=["subject"])
    make_payment("now", due=date(2027, 1, 28))

    def count():
        with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
            page = reviewer.get(index(), FILTER, secure=True)
            text = page.content.decode()
            assert not page.context["confirmed"]
            assert "История не заменяет правило" in text
            assert "requests@insurer.example" not in text and "hidden-body" not in text
        return len(queries)

    count()  # Warm Django permissions and content types before comparing.
    first = count()
    for n in range(6):
        make_payment(f"other{n}", due=date(2027, 1, 30))
    assert count() == first
