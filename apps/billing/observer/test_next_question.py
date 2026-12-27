"""Continue from the result without writing to the queue, mail or employee tasks."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from ..models import BillyQuestionEvent as Event
from . import questions, views
from .test_observer import (
    JAN,
    MONTH,
    TODAY,
    User,
    admin,
    detail,
    local,
    make_payment,
    read_only,
)
from .test_questions import post, question
from .test_book_rules import pair, route
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db


def ordered(monkeypatch, rows):
    provider = Mock(return_value=rows)
    monkeypatch.setattr(views, "actionable_rows", provider, raising=False)
    return provider


def item(payment, state):
    return SimpleNamespace(
        payment=payment, question=questions.Question(state) if state else None
    )


@pytest.mark.parametrize("departed", [False, True])
def test_continue_in_filtered_order_only_after_close(admin, monkeypatch, departed):
    current = make_payment("DEMO-1")
    pair(current)
    provider = ordered(monkeypatch, [])
    assert post(admin, current, question(admin, current).token).status_code == 302
    token = question(admin, current).token
    if departed:
        current.paid_date = TODAY
        current.save(update_fields=["paid_date"])
    else:
        route(current, "email_primary")
        forward_rule(current)
    assert post(admin, current, token, "return", "Исправлено").status_code == 302
    provider.assert_not_called()
    older = make_payment("DEMO-2")
    next_one = make_payment("DEMO-3")
    outside = make_payment("DEMO-4", due=date(2027, 2, 10))
    actor = User.objects.get(username="demo")
    hidden = questions.state(
        actor,
        SimpleNamespace(open=True, private=True, owner_id=actor.pk + 1),
        SimpleNamespace(attention="help"),
    )
    assert hidden.state == "other" and not hidden.holder
    provider.return_value = [
        item(current, "free"),
        item(older, None),
        item(older, "done"),
        item(older, "other"),
        SimpleNamespace(payment=older, question=hidden),
        item(outside, "mine"),
        item(next_one, "mine"),
        item(older, "mine"),
    ]
    filters = MONTH | {
        "scope": "help",
        "handler": "mine",
        "owner": "free",
        "q": "А & Б",
        "page": "3",
    }
    saved = list(Event.objects.values())
    with read_only(monkeypatch):
        response = admin.get(detail(current), filters, secure=True)
    assert response.status_code == 200
    ctx = response.context
    assert (ctx["question"] if departed else ctx["row"].question).state == "done"
    link = urlsplit(ctx["next_question_url"])
    assert (
        not link.netloc
        and link.path == detail(next_one)
        and link.fragment == "question"
    )
    assert parse_qs(link.query) == {k: [v] for k, v in filters.items()}
    provider.assert_called_once_with(response.wsgi_request, JAN, TODAY)
    assert list(Event.objects.values()) == saved


def test_free_private_visible_and_empty_queue(rf, monkeypatch):
    r = rf.get("/", {"handler": "free"})
    ctx = dict(today=TODAY, month=JAN, code=MONTH["period"])
    done = questions.Question("done")
    target = make_payment()
    provider = ordered(monkeypatch, [])
    lookup = lambda: questions._next_question_url(r, ctx, target.pk + 1, done)
    assert not lookup()
    provider.return_value = [item(target, "other")]
    assert not lookup()
    display = item(target, "free")
    display.invoice_status = "preliminary"
    provider.return_value = [display]
    link = urlsplit(lookup())
    assert link.path == detail(target)
    assert parse_qs(link.query) == {"period": [MONTH["period"]], "handler": ["free"]}
    provider.side_effect = RuntimeError("optional list unavailable")
    assert not lookup()
