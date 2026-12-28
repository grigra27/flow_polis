"""Сверка сводки с графиком на синтетических взносах, без записи при чтении."""

from datetime import date

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from ..models import BillingPeriod
from .test_month_plan import ready
from .test_observer import (
    FORWARD,
    MONTH,
    TODAY,
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)
from .test_paid_questions import opened

pytestmark = pytest.mark.django_db


def totals(response):
    return {key: count for key, _, count in response.context["month_summary"]}


def ids(response):
    return [item.payment.pk for item in response.context["page"]]


def sent(number):
    p = make_payment(number, status="sent_to_leasing")
    make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    return p


def test_payment_month_not_request_month_and_exhaustive_groups(admin, monkeypatch):
    early = make_payment("EARLY")
    ready(early)
    late = make_payment("LATE", due=date(2027, 1, 28))
    make_payment("FEB", due=date(2027, 2, 1))
    paid = make_payment("PAID")
    paid.paid_date = TODAY
    paid.save()
    wait = make_payment("WAIT", status="requested")
    make_email(wait, "sent", attempts=("sent",))
    queued = make_payment("QUEUE")
    make_email(queued, "queued")
    gap = make_payment("NO-TASK", task=False)
    missing = make_payment("NO-ROUTE", company="Другая")
    flagged = sent("FLAGGED")
    flagged.alliance_paid = True
    flagged.save()
    done = sent("DONE")
    taken = sent("HELD")
    opened(taken)
    private = make_payment("PRIVATE")
    opened(private, private=True, result="Скрытая запись")
    expected = {
        "month_decision": {gap.pk, missing.pk, flagged.pk, taken.pk, private.pk},
        "month_billy": {early.pk, late.pk, wait.pk, queued.pk},
        "month_sent": {done.pk},
    }
    all_ids = set.union(*expected.values())
    with read_only(monkeypatch):
        desk = admin.get(index(), MONTH)
        text = desk.content.decode()
        assert (
            text.index('class="bd-months"')
            < text.index('id="bd-month-summary"')
            < text.index('id="ob-worklist"')
        )
        assert "Ваши и свободные вопросы" in text and "По дате взноса" in text
        assert set(ids(desk)) == {gap.pk, missing.pk, flagged.pk}
        assert early.pk not in {x["row"].payment.pk for x in desk.context["month_plan"]}
        assert totals(desk) == {
            "month_all": len(all_ids),
            **{k: len(v) for k, v in expected.items()},
        }
        assert set(ids(admin.get(index(), MONTH | {"scope": "all"}))) == all_ids
        for scope, selected in dict(expected, month_all=all_ids).items():
            url = f"?period=2027-01&amp;scope={scope}"
            assert f'href="{url}"' in text
            page = admin.get(index() + url.replace("&amp;", "&"))
            html = page.content.decode()
            assert set(ids(page)) == selected and len(ids(page)) == len(selected)
            assert (
                'aria-current="page"'
                in html.split(f'data-scope="{scope}"', 1)[1].split(">", 1)[0]
            )
            assert "К рабочему столу" in html and 'id="bd-plan"' not in html
            assert "Скрытая запись" not in html and "Учебный сотрудник" not in html
            if scope == "month_decision":
                assert html.count("У коллеги в работе") == 2
                assert detail(private) + url in html
                card = admin.get(detail(private), MONTH | {"scope": scope})
                assert (
                    card.status_code == 200 and index() + url in card.content.decode()
                )


def test_totals_ignore_search_handler_paging_and_remain_current(admin, monkeypatch):
    first = make_payment("FIRST")
    for n in range(29):
        make_payment(f"OTHER-{n}")
    query = MONTH | dict(scope="inbox", q="FIRST", handler="free", page=2)
    with read_only(monkeypatch):
        page = admin.get(index(), query)
        assert ids(page) == [first.pk] and page.context["filtered"]
        assert totals(page)["month_decision"] == totals(page)["month_all"] == 30
        assert "Без учёта фильтров" in page.content.decode()
        assert len(ids(admin.get(index(), MONTH | {"scope": "all"}))) == 25
        summary = admin.get(index(), query | {"scope": "month_decision"})
        assert len(ids(summary)) == 30 and not summary.context["filtered"]
    ready(first)
    with read_only(monkeypatch):
        assert totals(admin.get(index(), query))["month_billy"] == 30
        assert not ids(admin.get(index(), MONTH | {"scope": "month_decision"}))


def test_missing_period_empty_and_archive(admin):
    assert totals(admin.get(index(), MONTH))["month_all"] == 0
    p = make_payment(period=False)
    assert ids(admin.get(index(), MONTH | {"scope": "month_decision"})) == [p.pk]
    BillingPeriod.objects.create(
        year=2027, month=1, status=BillingPeriod.STATUS_ARCHIVED
    )
    archived = admin.get(index(), MONTH | {"scope": "month_billy"})
    assert archived.context["archived"] and not totals(archived)
    assert 'id="bd-month-summary"' not in archived.content.decode()


def test_no_per_row_queries_in_full_month_view(admin, monkeypatch):
    def measure(scope, count):
        with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
            response = admin.get(index(), MONTH | {"scope": scope})
            assert len(ids(response)) == count
        return len(queries)

    def add(n):
        p = make_payment(f"WAIT-{n}", status="requested")
        make_email(p, "sent", attempts=("sent",))
        sent(f"SENT-{n}")
        make_payment(f"READY-{n}")

    add(0)
    ready(make_payment("FIRST"))
    measure("month_all", 4)
    initial = measure("month_all", 4)
    assert initial == measure("all", 4)
    for n in range(1, 11):
        add(n)
    assert initial == measure("month_all", 34)


def test_closed_delivery_block_excludes_routine_but_keeps_completed_transfer(admin):
    blocked = make_payment("BLOCKED")
    ready(blocked)
    transferred = sent("TRANSFERRED")
    for payment in (blocked, transferred):
        event = opened(payment)
        event.open = False
        event.decision_data = {"block_delivery": True}
        event.save()
    assert ids(admin.get(index(), MONTH | {"scope": "month_decision"})) == [blocked.pk]
    assert ids(admin.get(index(), MONTH | {"scope": "month_sent"})) == [transferred.pk]
    assert not ids(admin.get(index(), MONTH | {"scope": "month_billy"}))
