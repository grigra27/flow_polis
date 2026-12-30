"""Synthetic decisions and private ledger only. No transport or real data."""
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from ..models import BillyQuestionEvent as Event
from . import followup_drafts as followup, one_invoice, scheduled_drafts as drafts
from .decisions import stamp
from .one_contract import sha
from .service import observe_month
from .test_observer import (
    JAN,
    TODAY,
    local,
    User,
    make_payment,
    make_email,
    read_only,
    OutboundEmail,
    PaymentSchedule,
)
from .test_pilot_original import binding
from .test_scheduled_drafts import queue
from .waiting import annotate_waiting

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(settings, monkeypatch, tmp_path):
    settings.COMMUNICATIONS_BCC_EMAILS = "owner.demo@gmail.com"
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path.resolve()))
    tmp_path.chmod(0o700)
    return User.objects.create_superuser("director")


def grant():
    return dict(gmail_sha256=sha("owner.demo@gmail.com"), exclude=[])


def fresh(pk):
    (row,) = observe_month(JAN, payment_id=pk)[1]
    annotate_waiting([row], TODAY)
    return row


def decide(row, actor, action="remind", version=1, private=False, opened=False):
    return Event.objects.create(
        payment_id=row.payment.pk,
        period_code="2027-01",
        version=version,
        owner_id=actor.pk,
        since=timezone.now(),
        checked_at=timezone.now(),
        open=opened,
        private=private,
        decision_data=dict(
            action=action,
            key=stamp(row),
            mode="waiting" if action == "remind" else "amount",
            until=(TODAY + timedelta(days=1)).isoformat(),
            source=row.letters[0].email.pk,
            snapshot=followup.snapshot(row),
        ),
    )


@pytest.fixture
def reminder(owner):
    p = make_payment(status="requested")
    actor = User.objects.create_user("reviewer", is_staff=True)
    mail = make_email(p, "sent", attempts=("sent",), author=actor)
    mail.message_id = "<first@example.test>"
    mail.save()
    row = fresh(p.pk)
    assert not followup.notice(row, "remind", actor)
    assert followup.notice(row, "correction", actor)
    return decide(row, actor)


def test_single_reminder_and_no_second_reservation(owner, reminder, monkeypatch):
    with read_only(monkeypatch):
        (item,) = drafts.run("draft_list", owner, grant())["ready"]
        assert (
            drafts.run("draft_reserve", owner, grant(), item | {"revision": "c" * 64})
            == {}
        )
        data = drafts.run("draft_reserve", owner, grant(), item)
        assert set(data) == {"case", "subject", "body", "body_html"} and "@" not in str(
            data
        )
        assert "Напоминаем" in data["body"] and "Напоминаем" in data["body_html"]
        assert drafts.run("draft_reserve", owner, grant(), item) == {}
        assert (
            followup.notice(fresh(reminder.payment_id), "remind", owner)
            == followup.RESERVED
        )
        drafts.run("draft_result", owner, grant(), dict(item, receipt="c" * 64))
        assert drafts.run("draft_list", owner, grant()) == dict(ready=[], held=0)
        assert OutboundEmail.objects.count() == 1


@pytest.mark.parametrize(
    "change",
    [
        "amount",
        "date",
        "source",
        "letter",
        "duplicate",
        "reply",
        "excluded",
        "revoked",
        "reopened",
        "reserved",
        "paid",
    ],
)
def test_change_before_reservation(owner, reminder, change, tmp_path):
    pk = reminder.payment_id
    row = fresh(pk)
    policy = grant()
    (item,) = drafts.run("draft_list", owner, policy)["ready"]
    if change == "amount":
        PaymentSchedule.objects.filter(pk=pk).update(amount=1)
    if change == "date":
        PaymentSchedule.objects.filter(pk=pk).update(
            due_date=row.payment.due_date + timedelta(days=1)
        )
    if change == "source":
        reminder.decision_data["source"] += 1
        reminder.save()
    if change == "letter":
        OutboundEmail.objects.update(body_text="changed")
    if change == "duplicate":
        make_email(row.payment, "sent", attempts=("sent",))
    if change == "reply":
        (
            tmp_path / (sha(row.letters[0].email.message_id) + ".invoice_batch_start")
        ).write_text("{}")
    if change == "excluded":
        policy["exclude"].append(pk)
    if change == "revoked":
        User.objects.filter(pk=reminder.owner_id).update(is_staff=False)
    if change == "reopened":
        decide(row, owner, version=2, opened=True)
    if change == "reserved":
        drafts._save(drafts._book(pk), "start", "a" * 64, gmail=policy["gmail_sha256"])
    if change == "paid":
        PaymentSchedule.objects.filter(pk=pk).update(paid_date=TODAY)
    assert drafts.run("draft_reserve", owner, policy, item) == {}
    assert not drafts.run("draft_list", owner, policy)["ready"]
    assert len(list(tmp_path.glob("*.owner_draft_*"))) == int(change == "reserved")


def change_result(path, **values):
    data = json.loads(path.read_text())
    data.pop("signature")
    data.update(values)
    data["signature"] = one_invoice.signature(data)
    path.write_text(json.dumps(data, separators=(",", ":")))


@pytest.mark.parametrize("change", [True, False])
def test_only_visible_signed_mismatch_qualifies(owner, binding, change):
    ref, _, path = binding
    actor = User.objects.get(username="pilot-case")
    row = fresh(ref["payment_id"])
    row.invoice_tone = "conflict"
    assert followup.notice(row, "correction", actor)
    change_result(path, bill=3000000)
    assert not followup.notice(row, "correction", actor)
    assert followup.notice(row, "correction", owner)
    assert followup.notice(row, "remind", actor)
    decide(row, actor, "correction", private=True)
    assert not drafts.run("draft_list", owner, grant())["ready"]
    (item,) = drafts.run("draft_list", actor, grant())["ready"]
    if change:
        change_result(path, bill=3100000)
        assert drafts.run("draft_reserve", actor, grant(), item) == {}
        assert not drafts.run("draft_list", actor, grant())["ready"]
    else:
        data = drafts.run("draft_reserve", actor, grant(), item)
        assert "исправленный счёт" in data["body"]
        assert "исправленный счёт" in data["body_html"]
        assert "@" not in str(data)


@pytest.mark.parametrize(
    "action", ["check", "manual", "wait", "received", "invoice_valid", "take"]
)
def test_later_decision_does_not_reissue(owner, reminder, action):
    (first,) = drafts.run("draft_list", owner, grant())["ready"]
    reminder.pk = None
    reminder.version += 1
    reminder.decision_data = {"action": action}
    reminder.save()
    assert drafts.run("draft_reserve", owner, grant(), first) == {}
    assert drafts.run("draft_list", owner, grant()) == dict(ready=[], held=0)


@pytest.mark.parametrize(
    "change",
    [
        {"block_delivery": True},
        {"key": "b" * 64},
        {"mode": "amount"},
        {"until": "2026-12-15"},
    ],
)
def test_blocked_or_stale_decision(owner, reminder, change):
    reminder.decision_data.update(change)
    reminder.save()
    assert not drafts.run("draft_list", owner, grant())["ready"]
    if "block_delivery" in change:
        assert "заблокировано" in followup.notice(
            fresh(reminder.payment_id), "remind", owner
        )


def test_closed_regular_question_does_not_take_a_first_request_slot(queue):
    Event.objects.create(
        payment_id=queue.a.pk,
        period_code="2027-01",
        version=1,
        owner_id=queue.owner.pk,
        since=timezone.now(),
        checked_at=timezone.now(),
        open=False,
        private=False,
        decision_data={"action": "check"},
    )
    assert queue.save()["created"] == 2
    queue.approve()
    batch = queue.run("draft_list")
    assert batch["held"] == 0
    assert {item["payment"] for item in batch["ready"]} == {queue.a.pk, queue.b.pk}


def test_reminder_enters_queue_only_by_visible_button(owner, client, monkeypatch):
    from .test_observer import detail, MONTH
    from .test_questions import post

    p = make_payment(status="requested")
    actor = User.objects.create_user("check-reminder", is_staff=True)
    mail = make_email(p, "sent", attempts=("sent",), author=actor)
    mail.message_id = "<from-card@example.test>"
    mail.save()
    client.force_login(actor)
    day = timezone.now() + timedelta(days=3)
    monkeypatch.setattr(timezone, "now", lambda: day)
    res = client.get(detail(p), MONTH, secure=True)
    assert (
        'value="remind"' in res.content.decode()
        and 'value="take"' not in res.content.decode()
    )
    html = res.content.decode()
    assert "Подготовить напоминание" in html and "Счёт уже получен" in html
    assert "Когда обещали прислать счёт?" in html
    assert "Вернуть в очередь в эту дату" in html
    picker = html.split('name="until"', 1)[1].split(">", 1)[0]
    assert "min=" in picker and "required" in picker and "value=" not in picker
    for choice in ("received", "remind"):
        assert (
            "formnovalidate" in html.split(f'value="{choice}"', 1)[1].split(">", 1)[0]
        )
    assert "только на Gmail директора" in html and "Страховщику письмо не уйдёт" in html
    assert drafts.run("draft_list", owner, grant())["ready"] == []
    token = res.context["row"].question.direct
    assert post(client, p, token, "decide", choice="remind").status_code == 302
    assert post(client, p, token, "decide", choice="remind").status_code == 409
    (target,) = drafts.run("draft_list", owner, grant())["ready"]
    data = drafts.run("draft_reserve", owner, grant(), target)
    assert "Напоминаем" in data["body"]
    assert drafts.run("draft_list", owner, grant())["ready"] == []


@pytest.mark.parametrize("answer", ["manual", "invoice_valid", "correction"])
def test_invoice_actions_from_real_card(
    owner, binding, client, settings, monkeypatch, answer
):
    from .test_observer import detail, MONTH
    from . import one_case
    from django.urls import reverse

    monkeypatch.setenv(one_case.ENV, "synthetic")
    settings.ALLOWED_HOSTS = ["polis.insflow.ru"]
    ref, _, path = binding
    change_result(path, bill=3000000)
    actor = User.objects.get(username="pilot-case")
    client.force_login(actor)
    p = PaymentSchedule.objects.get(pk=ref["payment_id"])

    def view():
        return client.get(detail(p), MONTH, secure=True, HTTP_HOST="polis.insflow.ru")

    res = view()
    assert res.context["row"].invoice_tone == "conflict"
    html = res.content.decode()
    assert "Сумма в счёте верна?" in html and "Сумма верна, сверю график" in html
    assert "Подготовить запрос об исправлении" in html and "Проверю вручную" in html
    assert (
        "Сумма в графике сама не изменится" in html
        and "только на Gmail директора" in html
    )
    assert (
        'value="take"' not in res.content.decode()
        and 'value="correction"' in res.content.decode()
    )
    decision = reverse("digital_employees:question", args=[p.pk])
    token = res.context["row"].question.direct
    assert (
        client.post(
            decision,
            dict(action="decide", token=token, choice=answer),
            secure=True,
            HTTP_HOST="polis.insflow.ru",
        ).status_code
        == 302
    )
    assert PaymentSchedule.objects.get(pk=p.pk).amount == p.amount
    if answer == "correction":
        (target,) = drafts.run("draft_list", actor, grant())["ready"]
        assert (
            "исправленный счёт"
            in drafts.run("draft_reserve", actor, grant(), target)["body"]
        )
    else:
        assert view().context["row"].question.state == "mine"
        assert not drafts.run("draft_list", actor, grant())["ready"]
        assert view().context["row"].question.mode == "review"
        change_result(path, bill=3200000)
        assert view().context["row"].question.mode == "amount"
