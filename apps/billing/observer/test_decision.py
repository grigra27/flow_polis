"""Visibility checks for Billy's question panel. No mail or live data."""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string


@pytest.mark.parametrize(
    "state,expected",
    [("mine", "return"), ("free", "take"), ("other", ""), ("done", "next")],
)
def test_only_the_action_for_the_current_question_is_visible(rf, state, expected):
    request = rf.get("/?handler=mine&period=2027-01")
    request.user = AnonymousUser()
    html = render_to_string(
        "billing/observer/question.html",
        dict(
            code="2027-01",
            payment_id=1,
            question=dict(state=state, token="synthetic"),
            next_question_url="/next/",
        ),
        request=request,
    )
    assert ('value="take"' in html) == (expected == "take")
    assert ('value="return"' in html) == (expected == "return")
    assert ('name="result"' in html) == (expected == "return")
    assert ('name="csrfmiddlewaretoken"' in html) == (expected in ("take", "return"))
    assert ('href="/next/"' in html) == (expected == "next")
    assert ("Следующий вопрос" in html) == (expected == "next")
    if expected in ("take", "return"):
        assert 'name="token" value="synthetic"' in html
        assert "handler=mine" in html and "period=2027-01" in html
