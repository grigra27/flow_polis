"""Первый запрос не зависит от передачи. Проверки каждого этапа остаются в силе."""
from datetime import datetime, UTC

import pytest

from .test_confirmation import approve

from .test_forward_projects import case, binding
from .test_forward_original import transfer
from .one_contract import Closed
from .test_observer import (
    MONTH,
    OutboundEmail,
    index,
    detail,
    local,
    make_email,
    make_payment,
    read_only,
)
from .test_paid_questions import opened
from .test_route_status import forward_rule
from .test_scheduled_drafts import queue

pytestmark = pytest.mark.django_db


def test_request_visible_then_prepared_without_forward(queue, client, monkeypatch):
    q = queue
    client.force_login(q.owner)
    q.now = datetime(2027, 1, 17, 8, tzinfo=UTC)
    with read_only(monkeypatch):
        page = client.get(index(), MONTH, secure=True)
        plan = [i for i in page.context["month_plan"] if i["row"].payment.pk == q.b.pk]
        assert len(plan) == 1 and plan[0]["stage"] == "planned"
        assert not page.context["next_questions"]
        row = client.get(detail(q.b), {"period": "2027-02"}, secure=True).context["row"]
        assert row.destinations == {"request": True, "forward": False}
        assert not row.question and not row.can_forward_rule and not row.forward_due
        assert "Альянс" not in str(row.guidance)
    q.now = datetime(2027, 1, 18, 8, tzinfo=UTC)
    assert q.save()["created"] == 2
    q.approve()
    targets = q.run("draft_list")["ready"]
    target = next(t for t in targets if t["payment"] == q.b.pk)
    forward_rule(q.b)
    assert q.save()["created"] == 0
    assert q.run("draft_list")["ready"] == targets
    letter = q.run("draft_reserve", target)
    assert set(letter) == {"case", "subject", "body", "body_html"} and "@" not in str(
        letter
    )
    assert q.run("draft_reserve", target) == {}
    assert not OutboundEmail.objects.exists()


def test_waiting_has_no_transfer_issue_and_a_claim_still_blocks(
    queue, client, monkeypatch
):
    q = queue
    client.force_login(q.owner)
    held = opened(q.b, reason="forward_rule", private=True)
    assert q.save()["created"] == 1
    q.approve(q.a)
    assert [t["payment"] for t in q.run("draft_list")["ready"]] == [q.a.pk]
    assert held.open
    p = make_payment("WAIT", due=q.a.due_date, status="requested")
    make_email(p, "sent", attempts=("sent",))
    with read_only(monkeypatch):
        row = client.get(detail(p), MONTH, secure=True).context["row"]
        assert row.waiting and not row.forward_due and not row.can_forward_rule
        assert "forward_rule" not in row.question_reasons
        assert not any(s.label == "Адресаты в Альянсе" for s in row.journey)
        assert "Получатели в Альянсе" not in row.guidance.why


def test_received_invoice_requires_current_rule_on_each_check(case):
    c = case
    c.independent()
    row = c.card()["row"]
    assert row.forward_due and row.question.mode == "forward_rule"
    assert row.guidance.target == "forward_rule" and row.can_forward_rule
    assert not c.run()["ready"] and not c.files()
    rule = forward_rule(c.p)
    assert c.run()["ready"] == 1 and c.card()["handover"]["prepared"]
    rule.status = "revoked"
    rule.save(update_fields=["status"])
    assert not c.run()["ready"]
    card = c.card()
    assert (
        card["row"].question.mode == "forward_rule" and not card["handover"]["prepared"]
    )
    assert len(c.files()) == 1


def test_original_cannot_be_selected_after_rule_revocation(transfer, client):
    assert transfer.run()["created"] == 1
    approve(client, transfer.p, "forward")
    assert transfer.snap()
    transfer.rule.status = "revoked"
    transfer.rule.save(update_fields=["status"])
    with pytest.raises(Closed):
        transfer.snap()
