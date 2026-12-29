"""Owner pilot, with synthetic addresses and fake network boundaries only."""
from io import StringIO
from unittest.mock import MagicMock, Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.communications.models import OutboundEmail
from config.settings import _mail_owner_settings
from . import history, tasks, transport, worker
from .models import Item, Operation, Pair
from .test_service import confirm, env, outcome, package, post, receipt, send, uid
from .transport import submit as submit_smtp

pytestmark = pytest.mark.django_db
TARGET = "chosen@example.test"
SECOND = "another@example.test"
COPY = "control@example.test"


@pytest.fixture
def pilot(env, settings, monkeypatch):
    settings.FLOW_MAIL_OWNER_ONLY = True
    settings.FLOW_MAIL_OWNER_ID = 1
    settings.FLOW_MAIL_CHECK_TOKEN = uid()
    settings.FLOW_MAIL_CHECK_BASE_URL = "https://source.example.test"
    settings.FLOW_MAIL_ALLOWED_BCC = settings.COMMUNICATIONS_BCC_EMAILS = COPY
    settings.COMMUNICATIONS_SMTP_USE_TLS = True
    settings.COMMUNICATIONS_SMTP_USE_SSL = False
    session = MagicMock()
    monkeypatch.setattr(worker.requests, "Session", session)
    http = session.return_value.__enter__.return_value
    http.post.return_value.status_code = 200
    http.post.return_value.json.return_value = {"allowed": True}
    return http


def test_owner_environment():
    assert _mail_owner_settings("false", "") == (False, None)
    assert _mail_owner_settings("true", "1") == (True, 1)
    for flag, actor in [
        ("true", ""),
        ("true", "0"),
        ("true", "-1"),
        ("true", " 1"),
        ("true", "01"),
        ("true", "1.5"),
        ("true", "1\n"),
        ("true", "١"),
        ("true", str(2**63)),
        ("true", "7" * 6000),
        ("", "1"),
        ("tru", "1"),
    ]:
        assert _mail_owner_settings(flag, actor) == (True, None)


@pytest.mark.parametrize("owner", [None, False, True, -1, 0, "1", 1.0, 2**63])
def test_invalid_owner_configuration_blocks_confirmation(
    client, env, pilot, settings, owner
):
    settings.FLOW_MAIL_OWNER_ID = owner
    doc = package(client, env, to=[TARGET])
    preview = post(client, "drafts", doc, 201)
    with pytest.raises(CommandError):
        call_command("flow_mail", "check_config")
    url = f'drafts/{doc["group_id"]}/confirm'
    assert post(client, url, confirm(preview), 409)["code"] == "owner_only"
    assert not Pair.objects.exists()
    tasks.dispatch.apply_async.assert_not_called()
    transport.submit.assert_not_called()


@pytest.mark.parametrize(
    "actor,to,cc,error",
    [
        (2, TARGET, [], "owner_only"),
        (1, "probe@EXAMPLE.INVALID", [], "invalid_recipient"),
        (1, TARGET, ["probe@a.example.invalid"], "invalid_recipient"),
    ],
)
def test_reject_before_reservation(
    client, env, pilot, monkeypatch, actor, to, cc, error
):
    lock = Mock(side_effect=AssertionError("no reservation allowed"))
    monkeypatch.setattr(history, "lock_pairs", lock)
    doc = package(
        client, env, kind="reminder", reason="overdue", event="manual", to=[to], cc=cc
    )
    doc["actor_id"] = actor
    preview = post(client, "drafts", doc, 201)
    action = dict(confirm(preview), actor_id=actor)
    url = f'drafts/{doc["group_id"]}/confirm'
    assert post(client, url, action, 409)["code"] == error
    if actor != 1:
        post(client, url, confirm(preview), 404)
    lock.assert_not_called()
    assert not Pair.objects.exists() and not Item.objects.exists()
    op = Operation.objects.get()
    assert op.state == "draft" and not op.anchor_id and not op.draft.confirmed_at
    assert not OutboundEmail.objects.exists()
    tasks.dispatch.apply_async.assert_not_called()
    pilot.post.assert_not_called()
    transport.submit.assert_not_called()


def test_owner_send_and_retry_check_each_permission_without_second_bcc(
    client, env, pilot, django_capture_on_commit_callbacks, settings
):
    call_command("flow_mail", "check_config", stdout=StringIO())
    with django_capture_on_commit_callbacks(execute=True):
        key = send(client, package(client, env, to=[TARGET, SECOND]))
    tasks.dispatch.apply_async.assert_called_once_with(
        args=(key,), queue="flow_mail", retry=False
    )
    outcome(receipt("partial", (TARGET, SECOND), (SECOND,)))
    assert worker.process(key) == "partial"
    assert pilot.trust_env is False
    pilot.post.assert_called_once_with(
        f"https://source.example.test/internal/mail/v1/operations/{key}/check",
        json={"actor_id": 1, "operation_id": key},
        headers={"Authorization": "Bearer " + settings.FLOW_MAIL_CHECK_TOKEN},
        timeout=(3, 5),
        verify=True,
        allow_redirects=False,
    )
    assert transport.submit.call_args.kwargs["bcc"] == [COPY]
    assert COPY.encode() not in transport.submit.call_args.args[0]
    retry = send(
        client,
        package(
            client, env, kind="retry", reason="rejected", previous=key, to=[SECOND]
        ),
    )
    outcome(receipt(to=(SECOND,), copy="excluded"))
    assert worker.process(retry) == "accepted"
    assert transport.submit.call_args.kwargs["bcc"] == []
    assert pilot.post.call_count == 2 and transport.submit.call_count == 2
    assert pilot.post.call_args.kwargs["json"]["operation_id"] == retry
    assert worker.process(retry) == "skipped"


@pytest.mark.parametrize("role", ["to", "cc"])
def test_hidden_copy_never_visible(client, env, pilot, role):
    doc = package(client, env, to=[TARGET])
    doc["operations"][0][role] = [COPY.upper()]
    assert post(client, "drafts", doc, 422)["code"] == "recipient_forbidden"


@pytest.mark.parametrize(
    "status,data",
    [
        (403, {"allowed": True}),
        (302, {"allowed": True}),
        (200, {"allowed": False}),
        (200, {"allowed": 1}),
        (200, {"allowed": "true"}),
        (200, {}),
        (200, {"allowed": True, "extra": True}),
        (200, None),
        (None, None),
    ],
)
def test_pilot_requires_live_permission(client, env, pilot, status, data):
    key = send(client, package(client, env, to=[TARGET]))
    if status is None:
        pilot.post.side_effect = TimeoutError
    else:
        pilot.post.return_value.status_code = status
        pilot.post.return_value.json.return_value = data
    assert worker.process(key) == "cancelled"
    op = Operation.objects.get()
    assert (
        op.reason_code == "operation_not_allowed"
        and op.checked_at
        and not op.smtp_started_at
    )
    assert worker.process(key) == "skipped"
    pilot.post.assert_called_once()
    transport.submit.assert_not_called()


@pytest.mark.parametrize(
    "field",
    [
        "FLOW_MAIL_OWNER_ID",
        "FLOW_MAIL_SEND_ENABLED",
        "FLOW_MAIL_API_ENABLED",
        "COMMUNICATIONS_BCC_EMAILS",
    ],
)
def test_pilot_recheck_before_smtp(client, env, pilot, settings, field):
    key = send(client, package(client, env, to=[TARGET]))

    def change(*args, **kwargs):
        setattr(
            settings, field, SECOND if field == "COMMUNICATIONS_BCC_EMAILS" else False
        )
        return {"allowed": True}

    pilot.post.return_value.json.side_effect = change
    assert worker.process(key) == "cancelled"
    assert not Operation.objects.get().smtp_started_at
    transport.submit.assert_not_called()


@pytest.mark.parametrize("owner", [2, None])
def test_pilot_filter_recovery_and_stale_wakeup(client, env, pilot, settings, owner):
    key = send(client, package(client, env, to=[TARGET]))
    settings.FLOW_MAIL_OWNER_ID = owner
    tasks.publish_group([key])
    worker.recover_jobs()
    tasks.dispatch.apply_async.assert_not_called()
    assert worker.process(key) == "skipped"
    op = Operation.objects.get()
    assert op.state == "cancelled" and not op.published_at and not op.smtp_started_at
    pilot.post.assert_not_called()
    transport.submit.assert_not_called()


def test_pilot_queued_invalid_previously_confirmed(client, env, pilot, settings):
    settings.FLOW_MAIL_OWNER_ONLY = False
    key = send(client, package(client, env))
    settings.FLOW_MAIL_OWNER_ONLY = True
    assert worker.process(key) == "cancelled"
    assert Operation.objects.get().reason_code == "invalid_recipient"
    pilot.post.assert_not_called()
    transport.submit.assert_not_called()


def test_pilot_reminder_still_uses_stricter_check(client, env, pilot):
    key = send(
        client,
        package(
            client, env, kind="reminder", reason="overdue", event="manual", to=[TARGET]
        ),
    )
    assert worker.process(key) == "cancelled"
    worker.check_reminder.assert_called_once()
    pilot.post.assert_not_called()
    transport.submit.assert_not_called()


def test_pilot_cannot_confirm_expired_preview(client, env, pilot, monkeypatch):
    doc = package(client, env, to=[TARGET])
    preview = post(client, "drafts", doc, 201)
    expires_at = Operation.objects.get().draft.expires_at
    monkeypatch.setattr(timezone, "now", lambda: expires_at)
    url = f'drafts/{doc["group_id"]}/confirm'
    assert post(client, url, confirm(preview), 410)["code"] == "preview_expired"
    assert not Pair.objects.exists()
    tasks.dispatch.apply_async.assert_not_called()


def test_transport_rejects_missing_or_wrong_pilot_actor(pilot, monkeypatch):
    connect = Mock(side_effect=AssertionError("SMTP must not start"))
    monkeypatch.setattr(transport, "_connect", connect)
    for actor in (None, 2, True, "1"):
        result = submit_smtp(
            b"Subject: test\r\n\r\n",
            sender="sender@example.test",
            to=[TARGET],
            cc=[],
            bcc=[COPY],
            actor_id=actor,
        )
        assert result["state"] == "failed" and result["reason_code"] == "owner_only"
    connect.assert_not_called()


def test_owner_reaches_scripted_smtp_only_once(client, env, pilot, monkeypatch):
    smtp = Mock()
    smtp.mail.return_value = smtp.rcpt.return_value = smtp.data.return_value = (
        250,
        b"ok",
    )
    monkeypatch.setattr(transport, "_connect", lambda: smtp)
    monkeypatch.setattr(transport, "submit", submit_smtp)
    key = send(client, package(client, env, to=[TARGET], cc=[SECOND]))
    assert worker.process(key) == "accepted"
    assert worker.process(key) == "skipped"
    pilot.post.assert_called_once()
    assert [call.args[0] for call in smtp.rcpt.call_args_list] == [TARGET, SECOND, COPY]
    smtp.data.assert_called_once()
    assert COPY.encode() not in smtp.data.call_args.args[0]


@pytest.mark.parametrize("allowed", [False, True])
def test_staff_live_check_before_submit(client, env, pilot, settings, allowed):
    settings.FLOW_MAIL_OWNER_ONLY = False
    settings.FLOW_MAIL_REVIEW_REQUIRED = True
    pilot.post.return_value.json.return_value = {"allowed": allowed}
    doc = package(client, env, actor=7, to=[TARGET])
    preview = post(client, "drafts", doc, 201)
    post(
        client,
        f'drafts/{doc["group_id"]}/confirm',
        dict(confirm(preview), actor_id=7),
        202,
    )
    key = doc["operations"][0]["operation_id"]
    outcome(receipt(to=(TARGET,)))
    assert worker.process(key) == ("accepted" if allowed else "cancelled")
    assert pilot.post.call_args.kwargs["json"] == {"operation_id": key, "actor_id": 7}
    assert transport.submit.call_count == int(allowed)
    if allowed:
        assert transport.submit.call_args.kwargs["bcc"] == [COPY]
    else:
        assert Operation.objects.get().smtp_started_at is None


def test_staff_preview_domain_stays_preview(client, env, pilot, settings):
    settings.FLOW_MAIL_OWNER_ONLY = False
    settings.FLOW_MAIL_REVIEW_REQUIRED = True
    doc = package(client, env, actor=7, to=[TARGET], cc=["preview@example.invalid"])
    preview = post(client, "drafts", doc, 201)
    result = post(
        client,
        f'drafts/{doc["group_id"]}/confirm',
        dict(confirm(preview), actor_id=7),
        409,
    )
    assert result["code"] == "invalid_recipient"
    tasks.dispatch.apply_async.assert_not_called()
    transport.submit.assert_not_called()
