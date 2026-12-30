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
from apps.insurers.models import LeasingManager
from .contact_book import lookup
from .observer.book_rules import forward_ready, resolve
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


@pytest.mark.parametrize("primary", ["branch:0", "fixed", "manager", "same_mailbox"])
def test_policy_manager_is_backup(client, forward, settings, primary):
    task, user, rule, url = forward
    payment = task.payment_schedule
    manager = LeasingManager.objects.create(
        branch_id=rule.branch_id, name="Куратор", email=CC
    )
    payment.policy.leasing_manager = manager
    payment.policy.save()
    settings.ALLIANCE_BACKUP_MANAGER_ID = manager.pk
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {rule.branch_id: [TO, CC.upper()]}
    pool = options("forward", None, rule.branch_id, manager.pk)
    key = {"fixed": f"fixed:{manager.pk}", "same_mailbox": "branch:1"}.get(
        primary, primary
    )
    rule.targets = [
        dict(role=role, key=k, stamp=pool[k]["stamp"])
        for role, k in (("cc", "backup"), ("to", key))
    ]
    rule.save()
    expected_cc = [CC] if primary == "branch:0" else []
    answer = resolve(payment, "forward")
    assert answer["ready"] and answer["to"] == [pool[key]["value"]]
    assert answer["cc"] == expected_cc
    assert forward_ready({payment.pk: payment}) == {payment.pk: True}
    pick = lookup(task, "forward", user)
    assert pick["ticket"] and pick["cc"] == expected_cc
    html = client.get(task.get_absolute_url()).content.decode()
    assert f'data-book-cc="{", ".join(expected_cc)}"' in html
    assert Route.objects.get(pk=rule.pk).targets == rule.targets
    manager.email = "changed@example.org"
    manager.save()
    assert not resolve(payment, "forward")["ready"]
    assert "ticket" not in lookup(task, "forward", user)
    assert not OutboundEmail.objects.exists()


def test_backup_preserves_other_addresses_and_rejects_other_duplicates(
    forward, settings
):
    task, user, rule, _ = forward
    payment = task.payment_schedule
    manager = LeasingManager.objects.create(
        branch_id=rule.branch_id, name="Куратор", email=CC
    )
    payment.policy.leasing_manager = manager
    payment.policy.save()
    settings.ALLIANCE_BACKUP_MANAGER_ID = manager.pk
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {rule.branch_id: [TO, "team@example.org"]}
    pool = options("forward", None, rule.branch_id, manager.pk)
    rule.targets = [
        dict(role=role, key=k, stamp=pool[k]["stamp"])
        for role, k in (
            ("to", "branch:0"),
            ("to", "manager"),
            ("cc", "backup"),
            ("cc", "branch:1"),
        )
    ]
    rule.save()
    pick = lookup(task, "forward", user)
    assert pick["to"] == [TO, CC] and pick["cc"] == ["team@example.org"]
    for role, key in (("cc", "backup"), ("to", "manager"), ("cc", "branch:0")):
        rule.targets.append(dict(role=role, key=key, stamp=pool[key]["stamp"]))
        rule.save()
        assert not resolve(payment, "forward")["ready"]
        rule.targets.pop()
    rule.targets[2]["stamp"][1] += 1
    rule.save()
    assert not resolve(payment, "forward")["ready"]


def test_personal_backup_rule_editor_and_signed_pick(client, forward, settings):
    task, user, branch_rule, url = forward
    payment = task.payment_schedule
    manager = LeasingManager.objects.create(
        branch_id=branch_rule.branch_id, name="Куратор", email="manager@example.org"
    )
    other = LeasingManager.objects.create(
        branch_id=branch_rule.branch_id, name="Другой", email=manager.email
    )
    payment.policy.leasing_manager = manager
    payment.policy.save()
    settings.ALLIANCE_BACKUP_MANAGER_ID = manager.pk
    base = f"/address-book/?tab=route&purpose=forward&branch={branch_rule.branch_id}"
    editor = f"{base}&manager={manager.pk}"

    def submit(path, to=None, action="active"):
        form = client.get(path).context
        data = dict(signature=form["signature"], action=action, replace="yes")
        if to:
            data.update(to=to)
        return client.post(path, data).status_code

    assert submit(base, ["backup"]) == 400
    assert submit(f"{base}&manager={other.pk}", ["manager"]) == 400
    assert submit(editor, ["branch:0"]) == 400
    assert submit(editor, ["manager", "branch:0"]) == 400
    assert submit(editor, [f"fixed:{manager.pk}"]) == 400
    assert 'data-manager-is-backup="1"' in client.get(editor).content.decode()
    assert submit(editor, ["manager"]) == 302
    assert submit(editor, action="blocked") == 302
    assert not resolve(payment, "forward")["ready"]
    assert submit(editor, action="enable") == 302
    pick = lookup(task, "forward", user)
    assert pick["to"] == [manager.email] and not pick["cc"] and pick["ticket"]
    assert resolve(payment, "forward")["backup_in_to"]
    assert post(client, url, manager.email, CC, pick["ticket"]).status_code == 302
    assert not OutboundEmail.objects.exists()
    settings.ALLIANCE_BACKUP_MANAGER_ID = other.pk
    assert "ticket" not in lookup(task, "forward", user)
    assert post(client, url, manager.email, "", pick["ticket"]).status_code == 302
    assert not OutboundEmail.objects.exists()
    settings.ALLIANCE_BACKUP_MANAGER_ID = manager.pk
    assert post(client, url, manager.email, "", pick["ticket"]).status_code == 302
    email = OutboundEmail.objects.get()
    assert email.to_addresses == [manager.email] and not email.cc_addresses
    assert email.metadata["address_book"]["mode"] == "book"
