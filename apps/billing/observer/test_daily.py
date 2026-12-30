from datetime import date, datetime, UTC
from django.utils import timezone
import pytest

from . import daily, one_invoice
from .test_book_rules import route, pair
from .test_observer import make_payment, local, detail, User, OutboundEmail, make_email

pytestmark = pytest.mark.django_db


def test_month_window():
    assert daily.months(date(2026, 12, 31)) == (date(2027, 1, 1),)
    assert daily.months(date(2027, 1, 1)) == (date(2027, 1, 1), date(2027, 2, 1))
    assert daily.months(date(2027, 2, 1)) == (
        date(2027, 1, 1),
        date(2027, 2, 1),
        date(2027, 3, 1),
    )
    assert daily.in_scope(date(2028, 1, 1), date(2027, 12, 31))


def test_project_due_once_and_visible_only_while_current(tmp_path, monkeypatch, client):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    user = User.objects.create_superuser("owner")
    p = make_payment(due=date(2027, 2, 1))
    pair(p)
    route(p, "email_primary")
    today = date(2027, 1, 18)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2027, 1, 18, 8, tzinfo=UTC))
    assert daily.projects(date(2027, 1, 17), user)["later"] == 1
    assert daily.projects(today, user, save=True) == dict(
        ready=1, due=1, later=0, created=1, exceptions=0
    )
    assert daily.projects(today, user, save=True)["created"] == 0
    (receipt,) = tmp_path.iterdir()
    assert b"@" not in receipt.read_bytes() and not OutboundEmail.objects.exists()

    def marked():
        response = client.get(detail(p), {"period": "2027-02"}, secure=True)
        assert response.status_code == 200
        return (
            "Билли подготовил проект письма по расписанию. Страховщику письмо не отправляется."
            in response.content.decode()
        )

    client.force_login(user)
    assert marked()
    client.force_login(User.objects.create_superuser("another"))
    assert not marked()
    client.force_login(user)
    p.billing_task.comment = "external"
    p.billing_task.save()
    assert not marked() and daily.projects(today, user, save=True)["exceptions"] == 1
    assert list(tmp_path.iterdir()) == [receipt]


def test_exclusions(monkeypatch, tmp_path):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    user = User.objects.create_superuser("owner")
    monkeypatch.setattr(timezone, "now", lambda: datetime(2027, 1, 5, 9, tzinfo=UTC))
    p = make_payment("a")
    pair(p)
    assert daily.projects(date(2027, 1, 5), user, save=True)["exceptions"] == 1
    request = route(p, "email_primary", "email_secondary")
    request.targets[1]["role"] = "to"
    request.save(update_fields=["targets"])
    assert daily.projects(date(2027, 1, 5), user, save=True)["exceptions"] == 1
    assert not list(tmp_path.iterdir())
    route(p, "email_primary", "email_secondary", version=2)
    assert daily.projects(date(2027, 1, 5), user, save=True)["created"] == 1
    assert not OutboundEmail.objects.exists()
    make_email(p, OutboundEmail.STATUS_DRAFT)
    assert daily.projects(date(2027, 1, 5), user, save=True)["ready"] == 0
