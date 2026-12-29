"""End-to-end private ledger tests: real Django HTTP, files and MIME, no sockets."""
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from auditlog.models import LogEntry
from django.contrib import admin
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
from django.utils import timezone

from apps.address_book.models import Route
from apps.address_book.services import options
from apps.communications.models import OutboundEmail
from apps.communications.services import (
    CommunicationsQueueError,
    retry_outbound_email,
    send_outbound_email_now,
)
from apps.insurers.models import Insurer, Branch

from . import files, service, worker, tasks, transport
from .common import Problem
from .models import Blob, Operation, Upload, Diagnostic
from .test_transport import pdf, response
from .transport import submit as submit_smtp

pytestmark = pytest.mark.django_db
ROOT = "/internal/mail/v1/"
COPY = "archive@example.invalid"
TO = "office@example.invalid"
OTHER = "second@example.invalid"


def uid():
    return str(uuid4())


def post(client, url, payload, status=200):
    result = client.post(
        ROOT + url, payload, secure=True, content_type="application/json"
    )
    assert result.status_code == status, (result.status_code, result.content[:120])
    assert COPY.encode() not in result.content
    return result.json()


@pytest.fixture
def env(client, settings, monkeypatch):
    # These legacy fixtures use .invalid recipients without a live check endpoint.
    settings.FLOW_MAIL_REVIEW_REQUIRED = False
    cache.clear()
    settings.FLOW_MAIL_API_ENABLED = settings.FLOW_MAIL_CONFIRM_ENABLED = True
    settings.FLOW_MAIL_SEND_ENABLED = True
    settings.FLOW_MAIL_API_TOKEN = uid()
    settings.FLOW_MAIL_ALLOWED_BCC = settings.COMMUNICATIONS_BCC_EMAILS = COPY
    settings.COMMUNICATIONS_FROM_EMAIL = "sender@example.invalid"
    settings.COMMUNICATIONS_FROM_NAME = "Sender"
    settings.COMMUNICATIONS_EMAIL_ENABLED = True
    settings.COMMUNICATIONS_SMTP_USERNAME = "user@example.invalid"
    settings.COMMUNICATIONS_SMTP_HOST = "smtp.example.invalid"
    settings.COMMUNICATIONS_SMTP_PASSWORD = uid()
    client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + settings.FLOW_MAIL_API_TOKEN
    monkeypatch.setattr(tasks.dispatch, "apply_async", Mock())
    monkeypatch.setattr(
        transport, "submit", Mock(side_effect=AssertionError("unplanned submission"))
    )
    monkeypatch.setattr(worker, "check_reminder", Mock(return_value=False))
    branch = Branch.objects.create(branch_name="Branch")
    insurer = Insurer.objects.create(insurer_name="Synthetic", email_primary=TO)
    return dict(
        purpose="quote",
        insurer_ref=insurer.pk,
        branch_ref=branch.pk,
        mapping_version="1",
    )


def rule(pair, **kwargs):
    i = pair["insurer_ref"]
    b = kwargs.pop("branch_id", None)
    key = kwargs.pop("key", "email_primary")
    channel = options("quote", i, b)[key]
    attrs = dict(
        purpose="quote",
        insurer_id=i,
        branch_id=b,
        scope=f"quote:{i}:{b}:None",
        status="active",
        version=1,
        author_id=1,
        targets=[dict(key=key, role="to", stamp=channel["stamp"])],
    )
    return Route.objects.create(**dict(attrs, **kwargs))


def package(
    client,
    env,
    *,
    kind="quote",
    reason="",
    previous=None,
    event="",
    to=None,
    cc=None,
    actor=1,
):
    group = uid()
    resolved = post(client, "resolve", env)
    items = []
    if kind not in ("retry", "reminder"):
        for role, data in [("pdf", pdf()), ("xlsx", response())]:
            upload = client.post(
                ROOT + "uploads",
                dict(
                    actor_id=actor,
                    group_id=group,
                    file=SimpleUploadedFile("internal-test." + role, data),
                ),
                secure=True,
            )
            assert upload.status_code == 201, upload.content[:120]
            items.append(
                dict(upload_id=upload.json()["upload_id"], role=role, request_refs=[7])
            )
    op = dict(
        operation_id=uid(),
        kind=kind,
        insurer_ref=env["insurer_ref"],
        branch_ref=env["branch_ref"],
        mapping_version="1",
        route_revision=resolved["route_revision"],
        to=to or [TO],
        cc=cc or [],
        override_reason="Verified selection",
        subject="Marker-Subject-Secret",
        body="Marker-Body-Secret",
        items=[
            dict(
                request_id=7,
                request_revision="1",
                terms_revision="1",
                position=1,
                summary_id=None,
            )
        ],
        files=items,
        previous_operation_id=previous,
        previous_event_id=event,
        reason_code=reason,
        reason_text="",
    )
    return dict(group_id=group, actor_id=actor, mode="single", operations=[op])


def confirm(preview):
    return dict(
        actor_id=1,
        idempotency_key=uid(),
        revision=preview["revision"],
        preview_token=preview["preview_token"],
        acknowledged_totals=None,
    )


def send(client, payload):
    preview = post(client, "drafts", payload, 201)
    post(client, f'drafts/{payload["group_id"]}/confirm', confirm(preview), 202)
    return payload["operations"][0]["operation_id"]


def receipt(state="accepted", to=(TO,), refused=(), copy="accepted"):
    rows = [
        dict(
            role="to",
            address=value,
            state=("rejected" if value in refused else "accepted"),
            code=550 if value in refused else 250,
        )
        for value in to
    ]
    return dict(state=state, recipients=rows, copy_status=copy, reason_code="")


def outcome(result):
    transport.submit.side_effect = None
    transport.submit.return_value = result


@pytest.mark.parametrize(
    "bcc_code, data_code, state, copy_status",
    [
        (250, 250, "accepted", "accepted"),
        (550, 250, "accepted", "rejected"),
        (250, 451, "failed", "rejected"),
        (250, None, "unknown", "unknown"),
    ],
)
def test_private_smtp_evidence(
    client, env, monkeypatch, bcc_code, data_code, state, copy_status
):
    smtp = Mock()
    private = b"private-reply"
    smtp.mail.return_value = (250, private)
    smtp.rcpt.side_effect = [(251, private), (250, private), (bcc_code, private)]
    if data_code is None:
        smtp.data.side_effect = TimeoutError(private)
    else:
        smtp.data.return_value = (data_code, private)
    monkeypatch.setattr(transport, "_connect", lambda: smtp)
    monkeypatch.setattr(transport, "submit", submit_smtp)
    key = send(client, package(client, env, cc=[OTHER]))
    assert worker.process(key) == state
    assert worker.process(key) == "skipped"
    smtp.data.assert_called_once()
    op = Operation.objects.get(operation_id=key)
    facts = op.events.get(change_seq=op.change_seq).facts
    assert facts["rcpt_codes"] == {"to": [251], "cc": [250], "bcc": [bcc_code]}
    assert facts["data_code"] == data_code
    assert facts["data_command_code"] is None
    assert facts["copy_status"] == copy_status
    assert COPY not in str(facts) and private.decode() not in str(facts)
    response = client.get(ROOT + f"operations/{key}", secure=True)
    assert response.status_code == 200
    assert response.json()["state"] == state
    assert response.json()["copy_status"] == copy_status
    markers = (COPY, private.decode(), "rcpt_codes", "data_code", "data_command_code")
    for marker in markers:
        assert marker.encode() not in response.content


def test_quote_scopes_and_no_bypass(client, env):
    current = post(client, "resolve", env)
    assert current["routing_state"] == "no_rule" and current["contacts"] == [TO]
    assert (
        post(client, "resolve", {**env, "branch_ref": 9999})["routing_state"]
        == "blocked"
    )
    ins = Insurer.objects.get(pk=env["insurer_ref"])
    ins.email_secondary = OTHER
    ins.save()
    rule(env)
    assert post(client, "resolve", env)["to"] == [TO]
    rule(env, branch_id=env["branch_ref"], key="email_secondary")
    assert post(client, "resolve", env)["to"] == [OTHER]
    doc = package(client, env)
    preview = post(client, "drafts", doc, 201)
    rule(env, branch_id=env["branch_ref"], status="revoked", version=2)
    assert post(client, "resolve", env)["routing_state"] == "blocked"
    post(client, "drafts/" + doc["group_id"] + "/confirm", confirm(preview), 409)
    assert not OutboundEmail.objects.exists()


def test_durable_idempotency_real_mime_and_legacy_isolation(
    client, env, admin_user, django_capture_on_commit_callbacks
):
    doc = package(client, env)
    preview = post(client, "drafts", doc, 201)
    assert preview == post(client, "drafts", doc, 201)
    assert not OutboundEmail.objects.exists()
    path = "drafts/" + doc["group_id"] + "/confirm"
    data = confirm(preview)
    post(client, path, dict(data, actor_id=2), 404)
    with django_capture_on_commit_callbacks(execute=True):
        assert post(client, path, data, 202) == post(client, path, data, 202)
    tasks.dispatch.apply_async.assert_called_once()
    post(client, path, confirm(preview), 409)
    op = Operation.objects.get()
    assert op.state == "queued"
    assert send_outbound_email_now(op.anchor_id).startswith("skipped")
    with pytest.raises(CommunicationsQueueError):
        retry_outbound_email(op.anchor)
    assert not op.anchor.recipients.exists()
    view = admin.site._registry[OutboundEmail]
    assert (
        not view.get_queryset(RequestFactory().get("/"))
        .filter(pk=op.anchor_id)
        .exists()
    )
    assert not LogEntry.objects.filter(
        object_repr__contains="Marker-Subject-Secret"
    ).exists()
    outcome(receipt())
    assert worker.process(op.operation_id) == "accepted"
    assert worker.process(op.operation_id) == "skipped"
    transport.submit.assert_called_once()
    assert transport.submit.call_args.kwargs["bcc"] == [COPY]
    assert COPY.encode() not in transport.submit.call_args.args[0]
    assert (
        post(client, f"operations/{op.operation_id}/cancel", {"actor_id": 1}, 409)[
            "state"
        ]
        == "accepted"
    )
    second = package(client, env)
    p = post(client, "drafts", second, 201)
    post(client, "drafts/" + second["group_id"] + "/confirm", confirm(p), 409)


@pytest.mark.parametrize("config", ["", COPY + "," + COPY, "other@example.invalid"])
def test_bad_profile(client, env, settings, config):
    doc = package(client, env)
    settings.COMMUNICATIONS_BCC_EMAILS = config
    post(client, "drafts", doc, 503)
    assert not Operation.objects.exists()


def test_partial_and_retry(client, env):
    key = send(client, package(client, env, to=[TO, OTHER]))
    outcome(receipt("partial", (TO, OTHER), (OTHER,)))
    assert worker.process(key) == "partial"
    refused = package(
        client, env, kind="retry", reason="rejected", previous=key, to=[TO]
    )
    post(client, "drafts", refused, 409)
    refused["operations"][0]["to"] = [OTHER]
    second = send(client, refused)
    outcome(receipt(to=(OTHER,), copy="excluded"))
    assert worker.process(second) == "accepted"
    assert transport.submit.call_args.kwargs["bcc"] == []
    assert transport.submit.call_args.kwargs["to"] == [OTHER]
    assert Blob.objects.count() == 2


def test_unknown_no_retry_and_evidence(client, env, admin_user):
    key = send(client, package(client, env))
    transport.submit.side_effect = TimeoutError("not a public message")
    assert worker.process(key) == "unknown"
    assert Diagnostic.objects.filter(operation_id=key).exists()
    op = Operation.objects.get(operation_id=key)
    assert "not a public" not in str(service.status(op))
    second = package(client, env)
    p = post(client, "drafts", second, 201)
    post(client, "drafts/" + second["group_id"] + "/confirm", confirm(p), 409)
    params = dict(
        state="accepted",
        recipients=receipt()["recipients"],
        copy_status="accepted",
        change_seq=op.change_seq,
    )
    with pytest.raises(Problem):
        worker.reconcile(key, admin_user, evidence="", **params)
    worker.reconcile(key, admin_user, evidence="verified receipt 17", **params)
    assert worker.process(key) == "skipped"
    assert worker.Operation.objects.get(operation_id=key).state == "accepted"
    transport.submit.assert_called_once()


def test_immutable_files_and_role_limits(client, env):
    data = package(client, env)
    op = data["operations"][0]
    for changes in (
        {"to": []},
        {"to": [TO], "cc": [TO.upper()]},
        {"cc": [COPY]},
        {"override_reason": ""},
        {"cc": [f"e{x}@example.invalid" for x in range(11)]},
        {"subject": "line\r\ninjection"},
        {"bcc": []},
        {"files": []},
    ):
        post(client, "drafts", dict(data, operations=[dict(op, **changes)]), 422)
    preview = post(client, "drafts", data, 201)
    key = op["files"][0]["upload_id"]
    url = f"{ROOT}files/{key}?operation_id="
    assert client.get(url + uid(), secure=True).status_code == 404
    record = client.get(url + op["operation_id"], secure=True)
    assert record.content == pdf() and "no-store" in record["Cache-Control"]
    Blob.objects.filter(pk=Upload.objects.get(pk=key).blob_id).update(data=b"tampered")
    post(client, "drafts/" + data["group_id"] + "/confirm", confirm(preview), 409)
    assert Operation.objects.get().state == "draft"


def test_deadlines_and_disabled_worker(client, env, settings):
    key = send(client, package(client, env))
    settings.FLOW_MAIL_SEND_ENABLED = False
    assert worker.process(key) == "skipped"
    op = Operation.objects.get()
    worker.recover_jobs(op.start_by)
    op.refresh_from_db()
    assert op.state == "expired"
    transport.submit.assert_not_called()


def test_late_reminder(client, env):
    key = send(
        client,
        package(client, env, kind="reminder", reason="overdue", event="manual-1"),
    )
    assert worker.process(key) == "cancelled"
    worker.check_reminder.assert_called_once()
    transport.submit.assert_not_called()


def test_recover_broker_lost_and_cancel(
    client, env, django_capture_on_commit_callbacks
):
    tasks.dispatch.apply_async.side_effect = RuntimeError("unavailable")
    with django_capture_on_commit_callbacks(execute=True):
        key = send(client, package(client, env))
    tasks.dispatch.apply_async.side_effect = None
    worker.recover_jobs()
    assert tasks.dispatch.apply_async.call_count == 2
    post(client, f"operations/{key}/cancel", {"actor_id": 1})
    assert worker.process(key) == "skipped"
    transport.submit.assert_not_called()


def test_temporary_cleanup_preserves_shared_confirmed_data(client, env):
    key = send(client, package(client, env))
    second = package(client, env)
    post(client, "drafts", second, 201)
    post(client, "drafts/" + second["group_id"] + "/cancel", {"actor_id": 1})
    now = timezone.now()
    files.purge(now + timedelta(hours=23))
    assert Upload.objects.count() == 4
    files.purge(now + timedelta(hours=24))
    assert Upload.objects.count() == 2
    assert Operation.objects.get(operation_id=key).enclosures.count() == 2


def test_scope_separation(client, env, settings):
    payload = package(client, env)
    settings.FLOW_MAIL_SCOPE_TOKENS = {"prepare": uid()}
    post(client, "drafts", payload, 401)
    settings.FLOW_MAIL_SCOPE_TOKENS = {}
    settings.FLOW_SERVICE_TOKEN = settings.FLOW_MAIL_API_TOKEN
    post(client, "drafts", payload, 401)
    settings.FLOW_MAIL_API_ENABLED = False
    post(client, "drafts", payload, 503)


def test_batch_acknowledgement_and_consent(client, env):
    doc = package(client, env)
    for idx in range(1, 16):
        address = f"r{idx}@example.invalid"
        company = Insurer.objects.create(
            insurer_name=f"Company {idx}", email_primary=address
        )
        route = post(client, "resolve", dict(env, insurer_ref=company.pk))
        doc["operations"].append(
            dict(
                doc["operations"][0],
                insurer_ref=company.pk,
                route_revision=route["route_revision"],
                to=[address],
                operation_id=uid(),
            )
        )
    p = post(client, "drafts", doc, 201)
    assert p["totals"] == dict(letters=16, insurers=16, objects=1, bcc=16)
    url = f'drafts/{doc["group_id"]}/confirm'
    data = confirm(p)
    post(client, url, data, 409)
    post(client, url, dict(data, acknowledged_totals=dict(p["totals"], bcc=0)), 409)
    assert not Operation.objects.filter(state="queued").exists()
    post(client, url, dict(data, acknowledged_totals=p["totals"]), 202)
    assert Operation.objects.filter(state="queued").count() == 16


def test_unknown_after_db_failure_and_stale_claim(client, env, monkeypatch):
    key = send(client, package(client, env))
    codes = {"to": [250], "cc": [], "bcc": [251]}
    outcome(dict(receipt(), rcpt_codes=codes, data_code=250))
    monkeypatch.setattr(
        worker, "finish", Mock(side_effect=RuntimeError("database unavailable"))
    )
    assert worker.process(key) == "unknown"
    facts = Operation.objects.get().events.get(state="unknown").facts
    assert facts["rcpt_codes"] == codes and facts["data_code"] == 250
    assert worker.process(key) == "skipped"
    transport.submit.assert_called_once()


def test_stale_sending_and_preflight_change(client, env, admin_user):
    package_data = package(client, env)
    key = send(client, package_data)
    op = worker.claim(key)
    worker.recover_jobs(op.changed_at + timedelta(minutes=15))
    op.refresh_from_db()
    assert op.state == "unknown"
    assert worker.process(key) == "skipped"
    transport.submit.assert_not_called()
    worker.reconcile(
        key,
        admin_user,
        evidence="No DATA recorded, negative server response confirmed",
        recipients=[dict(role="to", address=TO, state="rejected", code=550)],
        copy_status="not_sent",
        state="failed",
        change_seq=op.change_seq,
    )
    restored = package(client, env, kind="retry", reason="rejected", previous=key)
    replacement = send(client, restored)
    outcome(receipt())
    assert worker.process(replacement) == "accepted"
    transport.submit.assert_called_once()


def test_preflight_does_not_accept_changed_profile(client, env, settings):
    key = send(client, package(client, env))
    settings.COMMUNICATIONS_BCC_EMAILS = (
        settings.FLOW_MAIL_ALLOWED_BCC
    ) = "new@example.invalid"
    assert worker.process(key) == "cancelled"
    transport.submit.assert_not_called()


def test_hidden_contact_rejected_in_manual_entry(client, env):
    from apps.address_book.models import Channel, Contact

    contact = Contact.objects.create(insurer_id=env["insurer_ref"], status="active")
    channel = Channel.objects.create(
        contact=contact, status="active", kind="email", value=OTHER
    )
    doc = package(client, env, to=[OTHER])
    p = post(client, "drafts", doc, 201)
    channel.private = True
    channel.save()
    route = post(client, "resolve", env)
    assert OTHER not in route["contacts"]
    post(client, f'drafts/{doc["group_id"]}/confirm', confirm(p), 409)
    other = package(client, env, to=[OTHER])
    post(client, "drafts", other, 422)


def test_explicit_update_and_resend(client, env):
    first = send(client, package(client, env))
    outcome(receipt())
    assert worker.process(first) == "accepted"
    doc = package(client, env, kind="resend", reason="other", previous=first)
    post(client, "drafts", doc, 422)
    doc["operations"][0]["reason_text"] = "Confirmed request for a second copy"
    second = send(client, doc)
    assert worker.process(second) == "accepted"
    assert transport.submit.call_args.kwargs["bcc"] == [COPY]
    update = package(
        client, env, kind="update", reason="terms_changed", previous=second
    )
    update["operations"][0]["items"][0]["terms_revision"] = "2"
    third = send(client, update)
    assert worker.process(third) == "accepted"
    assert Operation.objects.values("message_id").distinct().count() == 3


def test_quarantine_does_not_cancel_claimed(client, env, settings):
    from django.core.management import call_command
    from django.core.management.base import CommandError

    send(client, package(client, env))
    with pytest.raises(CommandError):
        call_command("flow_mail", "quarantine")
    settings.FLOW_MAIL_CONFIRM_ENABLED = settings.FLOW_MAIL_SEND_ENABLED = False
    call_command("flow_mail", "quarantine")
    assert Operation.objects.get().state == "cancelled"
    transport.submit.assert_not_called()


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_confirmation_and_worker_claim(client, env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connection, connections

    if connection.vendor != "postgresql":
        pytest.skip("requires real SELECT FOR UPDATE")
    data = package(client, env)
    other = package(client, env)
    other["mode"] = "batch_common"
    previews = [post(client, "drafts", v, 201) for v in [data, other]]
    gate = Barrier(2, timeout=30)

    def attempt(p):
        try:
            gate.wait()
            return service.confirm(p["group_id"], confirm(p))["state"]
        except Problem as exc:
            return exc.status
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(attempt, previews))
    assert answers.count("queued") == answers.count(409) == 1
    key = Operation.objects.get(state="queued").operation_id
    outcome(receipt())

    def take(_):
        try:
            gate.wait()
            return worker.process(key)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(take, range(2))) == ["accepted", "skipped"]
    transport.submit.assert_called_once()


def test_preflight_cancellation_allows_new_preview(client, env):
    initial = package(client, env)
    key = send(client, initial)
    rule(env)
    assert worker.process(key) == "cancelled"
    current = Operation.objects.get(operation_id=key)
    assert current.reason_code == "route_changed" and current.smtp_started_at is None
    replacement = send(client, package(client, env))
    outcome(receipt())
    assert worker.process(replacement) == "accepted"
    transport.submit.assert_called_once()


def test_confirm_replay_is_immutable_after_expiry(client, env, monkeypatch):
    doc = package(client, env)
    p = post(client, "drafts", doc, 201)
    key = doc["group_id"]
    path = "drafts/" + key + "/confirm"
    command = confirm(p)
    first = post(client, path, command, 202)
    at = Operation.objects.get().draft.expires_at
    monkeypatch.setattr(timezone, "now", lambda: at)
    assert post(client, path, command, 202) == first
    post(client, path, dict(command, preview_token="changed"), 409)


def test_unconfirmed_preview_expires_exactly_at_deadline(client, env, monkeypatch):
    doc = package(client, env)
    p = post(client, "drafts", doc, 201)
    at = Operation.objects.get().draft.expires_at
    monkeypatch.setattr(timezone, "now", lambda: at)
    post(client, "drafts/" + doc["group_id"] + "/confirm", confirm(p), 410)
    tasks.dispatch.apply_async.assert_not_called()


def test_cli_unknown_requires_operator_and_sequence(
    client, env, admin_user, monkeypatch
):
    import io
    import json
    import sys
    from django.core.management import call_command
    from django.core.management.base import CommandError

    key = send(client, package(client, env))
    transport.submit.side_effect = TimeoutError()
    assert worker.process(key) == "unknown"
    actual = uid()
    admin_user.set_password(actual)
    admin_user.save()
    data = {
        "operation_id": key,
        "operator_id": admin_user.pk,
        "change_seq": Operation.objects.get().change_seq,
        "evidence": "verified external receipt",
        **receipt(),
    }
    data.pop("reason_code")
    for secret, success in [(uid(), False), (actual, True), (actual, False)]:
        raw = json.dumps(dict(data, operator_password=secret))
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        if success:
            call_command("flow_mail", "reconcile")
        else:
            with pytest.raises(CommandError):
                call_command("flow_mail", "reconcile")
    assert Operation.objects.get().state == "accepted"
    transport.submit.assert_called_once()
