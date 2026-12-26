import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.template import Context, Template

from . import activity


@pytest.fixture
def cache(monkeypatch):
    store = MagicMock()
    monkeypatch.setattr(activity, "store", store)
    return store.return_value.__enter__.return_value


def sample(at):
    return dict(
        slot=int(activity.schedule(at)[0].timestamp()),
        at=int(at.timestamp()),
        checked=4,
        found=1,
        waiting=2,
        uncertain=1,
        created=3,
        exceptions=0,
    )


def test_schedule_and_stale(cache):
    now = datetime.now(activity.MSK).replace(hour=18, minute=12)
    cache.get.return_value = json.dumps(sample(now))
    later = (now + timedelta(days=1)).replace(hour=9, minute=59)
    result = activity.report(later)
    assert result["counts"] == sample(now) and result["next"].endswith("10:00")
    stale = activity.report(later + timedelta(minutes=1))
    assert stale["stale"] and "counts" not in stale and stale["next"].endswith("18:00")


def test_invalid_or_failed(cache):
    now = datetime.now(activity.MSK)
    record = sample(now)
    for bad in (
        None,
        b"",
        b"{",
        b"{}",
        json.dumps(dict(record, checked=5)),
        json.dumps(dict(record, found=True)),
        json.dumps(dict(record, extra=1)),
    ):
        cache.get.return_value = bad
        assert set(activity.report(now)) == {"due", "next"}
    cache.get.return_value = json.dumps(
        dict(slot=record["slot"], at=record["at"], failed=1)
    )
    assert activity.report(now)["failed"]
    cache.get.side_effect = TimeoutError
    assert "counts" not in activity.report(now)


def test_tag(cache, settings):
    settings.DIGITAL_EMPLOYEES_ENABLED = True
    template = Template("{% load billy_activity %}{% billy_activity %}")
    user = SimpleNamespace(
        is_authenticated=True, is_active=True, is_staff=False, is_superuser=False
    )
    context = Context({"request": SimpleNamespace(user=user)})
    assert template.render(context) == ""
    cache.get.assert_not_called()
    user.is_staff = True
    raw = json.dumps(sample(datetime.now(activity.MSK))).encode()
    cache.get.return_value = raw
    activity.publish(raw)
    cache.set.assert_called_once_with(activity.KEY, raw, ex=604800)
    out = template.render(context)
    for phrase in (
        "Что сделал Билли",
        "По всем месяцам",
        "Проверено запросов <b>4",
        "Найдено ответов <b>1",
        "Ждём ответа <b>2",
        "Ответ не подтверждён · 1",
        "Новых проектов писем <b>3",
    ):
        assert phrase in out
    cache.get.return_value = None
    assert "Результат проверки неизвестен" in template.render(context)
