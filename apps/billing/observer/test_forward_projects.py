"""Single-case, scheduler, access and recheck coverage with training receipts only."""
from types import SimpleNamespace

import pytest
from django.urls import reverse

from . import daily, forward_projects, one_case, one_invoice, scheduled_drafts, shadow
from .one_contract import sha
from .test_observer import (
    MONTH,
    TODAY,
    OutboundEmail,
    PaymentSchedule,
    User,
    detail,
    index,
    local,
    make_email,
    FORWARD,
    read_only,
)
from .test_pilot_original import binding
from .test_route_status import forward_rule
from .test_scheduled_drafts import queue
from ..models import BillyQuestionEvent

pytestmark = pytest.mark.django_db
HOST = "polis.insflow.ru"


@pytest.fixture
def case(binding, settings, monkeypatch, client, tmp_path):
    settings.ALLOWED_HOSTS = [HOST, "testserver"]
    settings.COMMUNICATIONS_BCC_EMAILS = "owner.test@gmail.com"
    monkeypatch.setenv(one_case.ENV, "synthetic")
    owner = User.objects.get(username="pilot-case")
    client.force_login(owner)
    client.defaults["HTTP_HOST"] = HOST
    ref, _, _ = binding
    p = PaymentSchedule.objects.get(pk=ref["payment_id"])
    src = "a" * 64
    policy = dict(gmail_sha256=sha(settings.COMMUNICATIONS_BCC_EMAILS), exclude=[])
    args = dict(
        save=True,
        source=src,
        owner_tag=one_invoice.signature(["DE12B", owner.pk, src]),
        forward_policy=policy,
    )

    def run(**changes):
        with read_only(monkeypatch):
            return daily.projects(TODAY, owner, **{**args, **changes})

    def card():
        with read_only(monkeypatch):
            return client.get(detail(p), MONTH, secure=True).context

    def answer(token, action="take"):
        return client.post(
            reverse("digital_employees:question", args=[p.pk]),
            dict(action=action, token=token, result="Проверил"),
            secure=True,
        )

    def independent(other=False):
        parent = sha(OutboundEmail.objects.get(pk=ref["request_id"]).message_id)
        number = shadow.model.normalize_number(
            "DEMO-OTHER" if other else p.policy.policy_number
        )
        shadow.remember(
            dict(task=p.billing_task.pk, rule=dict(parent=parent)),
            False,
            shadow.model.Proposal("baseline", number, int(p.amount * 100)),
            "ocr",
            "preliminary",
            "clear",
            p.policy.policy_number,
            p.amount,
        )

    return SimpleNamespace(
        p=p,
        owner=owner,
        policy=policy,
        run=run,
        card=card,
        answer=answer,
        independent=independent,
        files=lambda: list(tmp_path.glob("*.forward_project_result")),
    )


def test_question_rule_next_slot_exactly_once(case, client, settings):
    c = case
    c.independent()
    q = c.card()["row"].question
    assert q.state == "free" and "Альянс" in q.title
    assert c.answer(q.token).status_code == 302
    assert c.run()["exceptions"] == 1
    mine = c.card()["row"].question
    forward_rule(c.p)
    assert not c.card()["handover"]["prepared"]
    assert c.run()["exceptions"] == 1 and not c.files()
    assert c.answer(mine.token, "return").status_code == 302
    assert c.card()["row"].question.state == "done"
    assert not c.files() and not c.run(forward_policy=None)["created"]
    assert c.run() == dict(due=1, ready=1, created=1, later=0, exceptions=0)
    assert c.run()["created"] == 0
    assert scheduled_drafts.run("draft_list", c.owner, c.policy) == dict(
        ready=[], held=0
    )
    draft = c.card()["handover"]
    assert draft["prepared"] and draft["pilot_to"]
    message = {key: draft[key] for key in ("subject", "body", "body_html")}
    assert message == dict(
        subject=c.p.billing_task.build_alliance_letter_subject(),
        body=c.p.billing_task.build_alliance_letter_text(),
        body_html=c.p.billing_task.build_alliance_letter_html(),
    )
    assert "@" not in draft["body"] and "attachment" not in draft
    assert draft["to"] and draft["cc"]
    envelope = forward_projects._envelope(c.policy["gmail_sha256"], message)
    assert envelope["to"] == [settings.COMMUNICATIONS_BCC_EMAILS]
    assert not envelope["cc"] and not envelope["bcc"] and not envelope["attachments"]
    (marker,) = c.files()
    assert (
        marker.stat().st_size <= 1024
        and b"@" not in marker.read_bytes()
        and b"DEMO" not in marker.read_bytes()
    )
    assert OutboundEmail.objects.count() == 1
    settings.COMMUNICATIONS_BCC_EMAILS = "other.test@gmail.com"
    assert not c.card()["handover"]["prepared"] and not c.run()["ready"]
    client.force_login(User.objects.create_superuser("another"))
    assert not c.card()["handover"]


def test_other_policy_same_amount_blocks_and_opens_question(case, client):
    c = case
    forward_rule(c.p)
    c.independent(other=True)
    assert c.run()["exceptions"] == 1 and not c.files()
    card = c.card()
    listing = client.get(index(), MONTH, secure=True).context["page"][0]
    for row in (card["row"], listing):
        assert (
            row.attention == "help"
            and row.question.state == "free"
            and "оригинал" in row.guidance.question
        )
    assert not card["handover"]


def test_change_of_route_invalidates_previous_key_and_forward_stops(case):
    c = case
    c.independent()
    rule = forward_rule(c.p)
    assert (
        c.run(source="c" * 64)["exceptions"] == 1
        and c.run(owner_tag="b" * 64)["exceptions"] == 1
    )
    assert not c.run(forward_policy=dict(c.policy, exclude=[c.p.pk]))["due"]
    assert not c.files() and c.run()["created"] == 1
    rule.version += 1
    rule.save(update_fields=["version"])
    assert not c.card()["handover"]["prepared"]
    assert c.run()["created"] == 1 and c.card()["handover"]["prepared"]
    make_email(c.p, "sent", kind=FORWARD, attempts=("sent",))
    assert not c.run()["ready"] and not c.card()["handover"]
    assert len(c.files()) == 2


def test_changed_request_is_never_reused(case):
    c = case
    forward_rule(c.p)
    c.independent()
    OutboundEmail.objects.update(subject="Изменено")
    assert c.run()["exceptions"] == 1 and not c.files()
    assert not c.card()["handover"]


def test_open_question_halts_owner_request_reservation(queue):
    q = queue
    q.save()
    q.approve()
    first, second = q.run("draft_list")["ready"]
    BillyQuestionEvent.objects.create(
        payment_id=first["payment"],
        period_code="2027-01",
        version=1,
        reason="request_rule",
        title="Проверьте",
        owner_id=q.owner.pk,
        owner_name="Демо",
        since=q.now,
        open=True,
        private=False,
    )
    assert q.run("draft_reserve", first) == {}
    assert q.run("draft_list")["ready"] == [second]
    assert q.save()["exceptions"] == 1 and not OutboundEmail.objects.exists()
