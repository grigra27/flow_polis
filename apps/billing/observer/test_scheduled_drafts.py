from datetime import UTC, datetime, date
from types import SimpleNamespace

import pytest
from django.utils import timezone

from . import daily, one_invoice, scheduled_drafts as drafts
from .one_contract import Closed, sha
from .test_book_rules import route, pair
from .test_observer import make_payment, local, detail, User, OutboundEmail

pytestmark = pytest.mark.django_db


@pytest.fixture
def queue(monkeypatch, tmp_path, settings, client):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    owner = User.objects.create_superuser("demo-owner")
    settings.COMMUNICATIONS_BCC_EMAILS = "owner.demo@gmail.com"
    cfg = dict(gmail_sha256=sha(settings.COMMUNICATIONS_BCC_EMAILS), exclude=[])
    a = make_payment("DEMO-1", due=date(2027, 1, 29))
    b = make_payment("DEMO-2", due=date(2027, 2, 1))
    pair(a)
    rule = route(a, "email_primary")
    q = SimpleNamespace(
        owner=owner,
        a=a,
        b=b,
        rule=rule,
        cfg=cfg,
        now=datetime(2027, 1, 18, 8, tzinfo=UTC),
    )
    monkeypatch.setattr(timezone, "now", lambda: q.now)
    q.run = lambda mode, target=None: drafts.run(mode, owner, cfg, target)
    q.save = lambda: daily.projects(timezone.localdate(), owner, save=True)

    def approve_requests(*payments):
        from .test_confirmation import approve

        client.force_login(owner)
        for p in payments or (a, b):
            approve(client, p)

    q.approve = approve_requests
    return q


def test_two_months_one_claim_each_even_after_timeout(queue, tmp_path, client):
    q = queue
    client.force_login(q.owner)
    q.now = datetime(2026, 12, 30, 9, tzinfo=UTC)
    response = client.get(detail(q.b), {"period": "2027-02"}, secure=True)
    assert (
        response.status_code == 200
        and "Просмотр не создаёт черновик" in response.content.decode()
    )
    assert not list(tmp_path.iterdir())
    q.now = datetime(2027, 1, 18, 9, tzinfo=UTC)
    assert q.run("draft_list") == dict(ready=[], held=0)
    assert q.save()["created"] == 2
    q.approve()
    first, second = q.run("draft_list")["ready"]
    assert {first["payment"], second["payment"]} == {q.a.pk, q.b.pk}
    result = q.run("draft_reserve", first)
    assert set(result) == {"case", "subject", "body", "body_html"} and "@" not in str(
        result
    )
    payment = next(p for p in [q.a, q.b] if p.pk == first["payment"])
    assert result["subject"] == payment.billing_task.build_letter_subject()
    assert result["body"] == payment.billing_task.build_letter_text()
    assert result["body_html"] == payment.billing_task.build_letter_html()
    assert result["body"].count("С Уважением,") == 1
    assert q.run("draft_reserve", first) == {}
    assert q.run("draft_list") == dict(ready=[second], held=1)
    q.run("draft_reserve", second)
    assert q.run("draft_result", dict(second, receipt="a" * 64)) == {"confirmed": True}
    assert q.run("draft_list") == dict(ready=[], held=1)
    assert not q.save()["created"] and not OutboundEmail.objects.exists()
    assert "не подтверждено" in drafts.label(**first)
    assert "создал черновик" in drafts.label(**second)
    assert all(
        b"@" not in f.read_bytes() and b"DEMO" not in f.read_bytes()
        for f in tmp_path.iterdir()
    )


def test_change_blocks_old_candidate_and_any_repeat(queue):
    q = queue
    q.save()
    q.approve()
    first, second = q.run("draft_list")["ready"]
    q.run("draft_reserve", first)
    q.rule.status = "revoked"
    q.rule.save()
    route(q.a, "email_secondary", version=2)
    assert q.run("draft_reserve", second) == {}
    q.save()
    q.approve(q.b)
    result = q.run("draft_list")
    assert result["held"] == 1 and len(result["ready"]) == 1
    assert result["ready"][0]["payment"] == second["payment"]
    assert result["ready"][0]["revision"] != second["revision"]
    q.b.billing_task.comment = "Сотрудник уже запросил"
    q.b.billing_task.save()
    assert q.run("draft_reserve", result["ready"][0]) == {}
    assert q.run("draft_list") == dict(ready=[], held=1)


def test_recipient_pin_and_prior_pilot(queue, tmp_path):
    q = queue
    q.save()
    q.approve()
    q.cfg["exclude"] = [q.a.pk]
    assert [x["payment"] for x in q.run("draft_list")["ready"]] == [q.b.pk]
    q.cfg["gmail_sha256"] = "0" * 64
    with pytest.raises(Closed):
        q.run("draft_list")
    assert not list(tmp_path.glob("*.owner_draft_*"))


def test_request_with_copy_binds_rule_but_does_not_export_addresses(queue):
    q = queue
    route(q.a, "email_primary", "email_secondary", version=2)
    assert q.save()["created"] == 2
    q.approve()
    first, second = q.run("draft_list")["ready"]
    data = q.run("draft_reserve", first)
    assert set(data) == {"case", "subject", "body", "body_html"}
    assert "@" not in str(data)
    assert q.run("draft_reserve", first) == {}
    route(q.a, "email_primary", version=3)
    assert q.run("draft_reserve", second) == {}
    q.save()
    q.approve(q.b)
    ready = q.run("draft_list")
    assert ready["held"] == 1
    assert [r["payment"] for r in ready["ready"]] == [second["payment"]]
    assert ready["ready"][0]["revision"] != second["revision"]
    assert not OutboundEmail.objects.exists()
