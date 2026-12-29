"""Release invariants. Synthetic users, local transport and in-memory broker doubles."""
import logging
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib import admin
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, transaction
from django.test import RequestFactory
from django.utils import timezone

from apps.address_book.models import Route
from apps.billing.models import BillingTask, ProlongationBatch
from apps.communications import services as legacy
from apps.communications.models import (
    EmailDeliveryAttempt,
    OutboundEmail,
    OutboundEmailAttachment,
    OutboundEmailRecipient,
)
from apps.core.logging_filters import SQLQueryFilter, SensitiveDataFilter
from apps.insurers.models import Insurer
from . import files, tasks, transport, worker
from .models import Diagnostic, Event, Operation, Upload
from .test_service import (
    COPY,
    TO,
    OTHER,
    ROOT,
    confirm,
    env,
    outcome,
    package,
    post,
    receipt,
    rule,
    send,
    uid,
)

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("reminder", [True, False])
def test_manual_without_directory_contact(client, env, reminder):
    Insurer.objects.filter(pk=env["insurer_ref"]).update(email_primary="")
    routing = post(client, "resolve", env)
    assert routing["routing_state"] == "no_rule" and not routing["contacts"]
    args = dict(kind="reminder", reason="overdue", event="manual-1") if reminder else {}
    doc = package(client, env, **args)
    op = doc["operations"][0]
    op["override_reason"] = ""
    assert post(client, "drafts", doc, 422)["code"] == "override_reason_required"
    op["override_reason"] = "Manually checked"
    worker.check_reminder.return_value = True
    outcome(receipt())
    key = send(client, doc)
    assert worker.process(key) == "accepted"
    assert worker.check_reminder.call_count == int(reminder)
    assert not Route.objects.exists()


def test_billing_rule_does_not_authorize_quote(client, env):
    i, b = env["insurer_ref"], env["branch_ref"]
    Insurer.objects.filter(pk=i).update(email_secondary=OTHER)
    rule(env, purpose="request", scope=f"request:{i}:None:None")
    assert post(client, "resolve", env)["routing_state"] == "no_rule"
    rule(env)
    assert post(client, "resolve", env)["to"] == [TO]
    rule(env, branch_id=b, key="email_secondary")
    choice = post(client, "resolve", env)
    assert choice["to"] == [OTHER] and not choice["cc"]
    doc = package(client, env, to=[OTHER])
    preview = post(client, "drafts", doc, 201)
    rule(env, branch_id=b, version=2, status="revoked")
    assert post(client, "resolve", env)["routing_state"] == "blocked"
    post(client, f'drafts/{doc["group_id"]}/confirm', confirm(preview), 409)
    forged = package(client, env)
    forged["operations"][0]["route_revision"] = choice["route_revision"]
    assert post(client, "drafts", forged, 409)["code"] == "route_blocked"
    transport.submit.assert_not_called()


def test_reused_scope_denied_and_offline_gate(client, env, settings):
    settings.FLOW_MAIL_CHECK_BASE_URL = "https://service.invalid"
    settings.FLOW_MAIL_CHECK_TOKEN = uid()
    settings.COMMUNICATIONS_SMTP_USE_TLS = True
    settings.COMMUNICATIONS_SMTP_USE_SSL = False
    token = uid()
    settings.FLOW_MAIL_SCOPE_TOKENS = {"read": token, "resolve": token}
    client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + token
    post(client, "resolve", env, 401)
    with pytest.raises(CommandError):
        call_command("flow_mail", "check_config")
    settings.FLOW_MAIL_SCOPE_TOKENS = {"resolve": token}
    post(client, "resolve", env)
    assert client.get(ROOT + "operations/" + uid(), secure=True).status_code == 401
    assert client.post(ROOT + "resolve", env).status_code == 403
    output = StringIO()
    call_command("flow_mail", "check_config", stdout=output)
    assert token not in output.getvalue()
    settings.FLOW_MAIL_API_TOKEN = token
    post(client, "resolve", env, 401)


def test_private_history_and_no_legacy_children(client, env, admin_user):
    key = send(client, package(client, env))
    op = Operation.objects.get(operation_id=key)
    event = op.events.first()
    with pytest.raises(ValueError):
        event.save()
    with pytest.raises(ValueError):
        event.delete()
    with pytest.raises(ValueError):
        op.events.update(state="accepted")
    with pytest.raises(ValueError):
        op.events.all().delete()
    if connection.vendor == "postgresql":
        for sql in (
            "DELETE FROM flow_mail_event WHERE id=%s",
            "UPDATE flow_mail_event SET state='failed' WHERE id=%s",
        ):
            with pytest.raises(
                DatabaseError, match="immutable_event"
            ), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql, [event.pk])
    assert Event.objects.filter(operation=op).count() == 2
    with pytest.raises(legacy.CommunicationsQueueError):
        legacy.attach_uploaded_file(op.anchor, None)
    request = RequestFactory().get("/")
    request.user = admin_user
    for child in [
        OutboundEmailRecipient(email=op.anchor, address=TO),
        OutboundEmailAttachment(email=op.anchor, original_filename="private.pdf"),
        EmailDeliveryAttempt(email=op.anchor, attempt_number=1, status="failed"),
    ]:
        cls = type(child)
        cls.objects.bulk_create([child])
        panel = admin.site._registry[cls]
        assert panel.get_object(request, str(child.pk)) is None
        assert not panel.get_queryset(request).exists()
    assert legacy.send_outbound_email_now(op.anchor_id).startswith("skipped")
    transport.submit.assert_not_called()


def test_protected_files_and_no_cleanup_of_confirmed_versions(client, env, settings):
    key = send(client, package(client, env))
    op = Operation.objects.get(operation_id=key)
    item = op.enclosures.first().upload
    path = ROOT + f"files/{item.pk}?operation_id="
    assert client.get(path + uid(), secure=True).status_code == 404
    settings.FLOW_MAIL_SCOPE_TOKENS = {"read": uid()}
    assert client.get(path + key, secure=True).status_code == 401
    settings.FLOW_MAIL_SCOPE_TOKENS = {}
    outcome(receipt())
    assert worker.process(key) == "accepted"
    files.purge(timezone.now() + timedelta(days=365 * 12))
    assert Upload.objects.count() == 2
    resp = client.get(path + key, secure=True)
    assert resp.status_code == 200 and "no-store" in resp["Cache-Control"]
    assert resp.content == bytes(item.blob.data)


def test_alert_sanitization_and_cleanup(
    client, env, django_capture_on_commit_callbacks, caplog
):
    key = send(client, package(client, env))
    secret = "private-reply-secret"  # pragma: allowlist secret
    transport.submit.side_effect = TimeoutError(secret)
    with caplog.at_level(
        logging.WARNING, logger="apps.flow_mail.worker"
    ), django_capture_on_commit_callbacks(execute=True):
        assert worker.process(key) == "unknown"
    assert key in caplog.text and "state=unknown" in caplog.text
    output = StringIO()
    call_command("flow_mail", "status", stdout=output)
    assert "unknown=1" in output.getvalue() and key in output.getvalue()
    for marker in (secret, TO, COPY, "Marker-Body-Secret", "internal-test.pdf"):
        assert marker not in caplog.text + output.getvalue()
    record = logging.LogRecord(
        "django.request", logging.ERROR, "", 0, secret, (TO,), None
    )
    record.request = RequestFactory().get(ROOT + "drafts", {"private": secret})
    assert SensitiveDataFilter().filter(record)
    assert not record.request and secret not in record.getMessage()
    record.sql = "INSERT INTO flow_mail_operation VALUES (" + secret + ")"
    assert not SQLQueryFilter().filter(record)
    Diagnostic.objects.update(created_at=timezone.now() - timedelta(days=31))
    call_command("flow_mail", "cleanup", stdout=StringIO())
    assert not Diagnostic.objects.exists()
    assert Event.objects.filter(state="unknown").exists()


def test_after_commit_outage_prioritizes_unpublished(
    client, env, django_capture_on_commit_callbacks
):
    payload = package(client, env)
    other = Insurer.objects.create(insurer_name="Second", email_primary=OTHER)
    revision = post(client, "resolve", dict(env, insurer_ref=other.pk))
    payload["operations"].append(
        dict(
            payload["operations"][0],
            operation_id=uid(),
            insurer_ref=other.pk,
            to=[OTHER],
            route_revision=revision["route_revision"],
        )
    )
    tasks.dispatch.apply_async.side_effect = [None, TimeoutError("secret")]
    with django_capture_on_commit_callbacks(execute=True):
        send(client, payload)
        tasks.dispatch.apply_async.assert_not_called()
    missed = Operation.objects.get(published_at=None)
    tasks.dispatch.apply_async.side_effect = None
    worker.recover_jobs()
    assert tasks.dispatch.apply_async.call_count == 3
    assert tasks.dispatch.apply_async.call_args.kwargs["args"] == (
        str(missed.operation_id),
    )
    assert (
        Operation.objects.filter(state="queued", published_at__isnull=False).count()
        == 2
    )
    transport.submit.assert_not_called()


@pytest.mark.parametrize(
    "kind,model",
    [
        (OutboundEmail.KIND_BILLING_INSURER_REQUEST, BillingTask),
        (OutboundEmail.KIND_BILLING_ALLIANCE_FORWARD, BillingTask),
        (OutboundEmail.KIND_PROLONGATION_FORWARD, ProlongationBatch),
    ],
)
def test_same_numeric_id_preserves_legacy_guard(client, env, kind, model):
    key = send(client, package(client, env))
    op = Operation.objects.get(operation_id=key)
    content = ContentType.objects.get_for_model(model)
    legacy._ensure_no_recent_duplicate(kind, content, op.pk)
    old = OutboundEmail.objects.create(
        kind=kind,
        object_id=op.pk,
        content_type=content,
        account=op.anchor.account,
        subject="synthetic",
        message_id=f"<{uid()}@example.invalid>",
    )
    with pytest.raises(legacy.CommunicationsQueueError):
        legacy._ensure_no_recent_duplicate(kind, content, op.pk)
    outcome(receipt())
    assert worker.process(key) == "accepted"
    old.refresh_from_db()
    assert old.status == "draft"
    assert op.anchor.content_type_id != old.content_type_id
