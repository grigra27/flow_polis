"""Manual Alliance form, signed roles and local delivery without SMTP or Celery."""
import secrets

import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail.backends.locmem import EmailBackend
from django.urls import reverse
from django.utils import timezone

from apps.address_book.models import Route
from apps.address_book.services import options
from apps.communications.models import OutboundEmail
from apps.communications.services import (
    CommunicationsQueueError,
    create_outbound_email,
    send_outbound_email_now,
)
from .contact_book import lookup
from .observer.test_observer import make_payment, User

pytestmark = pytest.mark.django_db
TO = "leasing@example.org"
CC = "curator@example.org"
HIDDEN = "hidden@example.org"


@pytest.fixture
def forward(client, settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT = tmp_path
    settings.COMMUNICATIONS_EMAIL_ENABLED = True
    settings.COMMUNICATIONS_RESTRICT_TO_SUPERUSER = True
    settings.COMMUNICATIONS_SMTP_HOST = "smtp.invalid"
    settings.COMMUNICATIONS_SMTP_USERNAME = "sender@example.org"
    settings.COMMUNICATIONS_SMTP_PASSWORD = secrets.token_urlsafe(12)
    settings.COMMUNICATIONS_BCC_EMAILS = HIDDEN
    monkeypatch.setattr(
        "apps.communications.providers.smtp.get_connection", lambda **kw: EmailBackend()
    )
    monkeypatch.setattr(
        "apps.communications.services._dispatch_send",
        lambda pk: pytest.fail("unexpected dispatch"),
    )
    user = User.objects.create_superuser("test-forward")
    client.force_login(user)
    p = make_payment(status="requested")
    task = p.billing_task
    task.requested_at = timezone.now()
    task.save()
    branch = p.policy.branch_id
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {branch: [TO, CC]}
    pool = options("forward", None, branch)
    rule = Route.objects.create(
        scope=f"forward:None:{branch}:None",
        purpose="forward",
        branch_id=branch,
        version=1,
        author_id=user.pk,
        status="active",
        targets=[
            dict(role=role, key=key, stamp=pool[key]["stamp"])
            for role, key in (("to", "branch:0"), ("cc", "branch:1"))
        ],
    )
    url = reverse("policies:scheduled_payment_send_alliance_email", args=[task.pk])
    return task, user, rule, url


def post(client, url, to=TO, cc=CC, ticket=""):
    return client.post(
        url,
        dict(
            recipient_email=to,
            cc_email=cc,
            address_pick=ticket,
            invoice_file=SimpleUploadedFile(
                "invoice.pdf", b"%PDF-1.4\ntraining", content_type="application/pdf"
            ),
        ),
    )


@pytest.mark.parametrize("mode", ["book", "manual", "without"])
def test_forward_delivery_roles(client, forward, mode):
    task, user, rule, url = forward
    html = client.get(task.get_absolute_url()).content.decode()
    assert "Подставить получателей" in html and 'name="cc_email"' in html
    assert "Запрос счёта в СК" in html and "Передача счёта в Альянс" in html
    assert HIDDEN not in html and not OutboundEmail.objects.exists()
    ticket = lookup(task, "forward", user)["ticket"] if mode == "book" else ""
    copies = {
        "book": [CC],
        "manual": ["copy@example.org", "team@example.org"],
        "without": [],
    }[mode]
    assert post(client, url, cc="; ".join(copies), ticket=ticket).status_code == 302
    email = OutboundEmail.objects.get()
    assert email.status == OutboundEmail.STATUS_QUEUED
    assert email.to_addresses == [TO] and email.cc_addresses == copies
    data = email.metadata["address_book"]
    assert data["to"] == [TO] and data["cc"] == copies
    assert data["mode"] == ("book" if ticket else "manual")
    assert data["version"] == (1 if ticket else None)
    assert data["rule_id"] == (rule.pk if ticket else None)
    send_outbound_email_now(email.pk)
    (message,) = mail.outbox
    assert message.to == [TO] and sorted(message.cc) == sorted(copies)
    assert message.bcc == [HIDDEN] and message.attachments[0][0] == "invoice.pdf"
    assert "Bcc" not in message.message()
    html = client.get(task.get_absolute_url()).content.decode()
    history = html.split("История отправок из системы")[1].split("</details>")[0]
    assert TO in history and HIDDEN not in html and "Подставить получателей" not in html
    assert ("Копия · " in history) == bool(copies)
    if copies:
        assert "Копия · " + ", ".join(copies) in history


@pytest.mark.parametrize(
    "change",
    [
        "swap",
        "remove",
        "new_version",
        "user",
        "bad_ticket",
        "changed_channel",
        "revoked",
    ],
)
def test_signed_pair_rejected(client, forward, settings, change):
    task, user, rule, url = forward
    ticket = lookup(task, "forward", user)["ticket"]
    to, cc = TO, CC
    if change == "swap":
        to, cc = cc, to
    if change == "remove":
        cc = ""
    if change == "new_version":
        rule.pk = None
        rule.version += 1
        rule.save()
    if change == "user":
        client.force_login(User.objects.create_superuser("different"))
    if change == "bad_ticket":
        ticket += "x"
    if change == "changed_channel":
        settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
            rule.branch_id: [TO, "new@example.org"]
        }
    if change == "revoked":
        rule.status = "revoked"
        rule.save()
    assert post(client, url, to, cc, ticket).status_code == 302
    assert not OutboundEmail.objects.exists()


def test_forward_rights_and_manual_validation(client, forward):
    task, user, rule, url = forward
    for cc in [TO.upper(), "bad-email", CC + "; " + TO]:
        assert post(client, url, cc=cc).status_code == 302
    client.force_login(User.objects.create_user("reader"))
    html = client.get(task.get_absolute_url()).content.decode()
    assert 'name="cc_email"' not in html and "Подставить получателей" not in html
    assert post(client, url).status_code == 403
    assert not OutboundEmail.objects.exists()


def test_cc_limited_to_forward_and_disjoint(forward):
    task, *_ = forward
    for kind, copy in [
        (OutboundEmail.KIND_BILLING_INSURER_REQUEST, CC),
        (OutboundEmail.KIND_BILLING_ALLIANCE_FORWARD, TO.upper()),
    ]:
        with pytest.raises(CommunicationsQueueError):
            create_outbound_email(
                kind=kind,
                content_object=task,
                subject="test",
                body_text="test",
                to=[TO],
                cc=[copy],
            )
    assert not OutboundEmail.objects.exists()
