"""Exercise the real inbox and its continuation link, using synthetic Flow cases."""
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client

from .test_book_rules import pair, route
from .test_observer import (
    FORWARD,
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
from .test_questions import post, question
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db


def ids(response):
    return [item.payment.pk for item in response.context["page"]]


def claim(client, payment):
    token = question(client, payment).token
    assert post(client, payment, token).status_code == 302


def test_inbox_by_default_shows_my_and_free_questions_only(admin, monkeypatch):
    free, mine, taken = [make_payment(n) for n in ("FREE", "MINE", "OTHER")]
    done = make_payment("DONE", status="sent_to_leasing")
    make_email(done, "sent", kind=FORWARD, attempts=("sent",))
    other = Client()
    other.force_login(User.objects.create_user("colleague", is_staff=True))
    claim(other, taken)
    claim(admin, mine)
    with read_only(monkeypatch):
        desk = admin.get(index(), MONTH)
        assert desk.context["scope"] == "inbox"
        assert desk.context["queue_count"] == 2
        assert ids(desk) == [mine.pk, free.pk]
        assert "Требуют решения" in desk.content.decode()
        assert ids(admin.get(index(), MONTH | {"handler": "mine"})) == [mine.pk]
        assert ids(admin.get(index(), MONTH | {"handler": "free"})) == [free.pk]
        assert set(ids(admin.get(index(), MONTH | {"scope": "all"}))) == {
            free.pk,
            mine.pk,
            taken.pk,
            done.pk,
        }
        assert ids(admin.get(index(), MONTH | {"q": "DONE"})) == [done.pk]


def test_closed_question_continues_in_actual_filtered_queue(admin, monkeypatch):
    current = make_payment("MAIN")
    pair(current)
    claim(admin, current)
    route(current, "email_primary")
    forward_rule(current)
    assert (
        post(
            admin, current, question(admin, current).token, "return", "Сверено"
        ).status_code
        == 302
    )
    make_payment("BEFORE", company="Elsewhere")
    next_case = make_payment("CASE-1", company="Queue")
    make_payment("CASE-2", company="Queue")
    filters = MONTH | {"scope": "inbox", "handler": "free", "q": "CASE-"}
    with read_only(monkeypatch):
        desk = admin.get(index(), filters)
        assert ids(desk)[0] == next_case.pk and len(ids(desk)) == 2
        closed = admin.get(detail(current), filters)
        assert closed.context["row"].question.state == "done"
        target = urlsplit(closed.context["next_question_url"])
        assert target.path == detail(next_case) and target.fragment == "question"
        assert parse_qs(target.query) == {k: [v] for k, v in filters.items()}
        assert (
            admin.get(target.path + "?" + target.query).context["row"].question.state
            == "free"
        )
        empty = admin.get(detail(current), filters | {"q": "ABSENT"})
        assert empty.context["next_question_url"] == ""
