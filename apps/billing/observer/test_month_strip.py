"""The month selector is calendar arithmetic, never a source of extra cases."""
import re
from datetime import date
from html import unescape
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from . import views
from .test_observer import JAN, TODAY, admin, index, local, read_only

pytestmark = pytest.mark.django_db


def test_calendar_slots_cross_year_and_stay_fixed(django_assert_num_queries):
    with django_assert_num_queries(0):
        slots = views._month_strip(JAN, TODAY)
        assert slots == [date(2026, n, 1) for n in (11, 12)] + [
            date(2027, n, 1) for n in (1, 2, 3, 4)
        ]
        for month in slots:
            assert views._month_strip(month, TODAY) == slots
        assert views._month_strip(date(2026, 10, 1), TODAY)[-1] == date(2026, 10, 1)
        assert views._month_strip(date(2027, 5, 1), TODAY)[0] == date(2027, 5, 1)
        assert views._month_strip(date(2, 1, 1), TODAY)[0] == date(2, 1, 1)
        assert views._month_strip(date(9998, 12, 1), TODAY)[-1] == date(9998, 12, 1)


def test_month_links_keep_filters_and_open_only_selected_period(admin, monkeypatch):
    observe = Mock(wraps=views.observe_month)
    monkeypatch.setattr(views, "observe_month", observe)
    filters = {
        "scope": "inbox",
        "handler": "free",
        "owner": "mine",
        "cluster": "2",
        "branch": "5",
        "insurer": "8",
        "q": "А & Б",
    }
    with read_only(monkeypatch):
        response = admin.get(index(), dict(filters, period="2027-01", page="3"))
    observe.assert_called_once_with(JAN, for_display=True)
    text = response.content.decode()
    strip = text.split('aria-label="Месяц платежа">', 1)[1].split("</nav>", 1)[0]
    assert "Декабрь" in strip and "Январь" in strip
    assert strip.count('aria-current="page"') == strip.count("bd-now") == 1
    assert "desk.js?v=20261227-55" in text
    links = [
        parse_qs(urlsplit(unescape(href)).query)
        for href in re.findall('href="([^"]+)"', strip)
    ]
    assert [params.pop("period") for params in links] == [
        ["2026-12"],  # previous
        ["2026-11"],
        ["2026-12"],
        ["2027-01"],
        ["2027-02"],
        ["2027-03"],
        ["2027-04"],
        ["2027-02"],  # next
        ["2026-12"],  # return to this month
    ]
    assert all(params == {k: [v] for k, v in filters.items()} for params in links)
