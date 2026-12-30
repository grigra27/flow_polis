"""Two independent approvals in the pilot. No email backend, real address or PDF."""
import pytest
from django.urls import reverse

from .test_scheduled_drafts import queue, local, User, OutboundEmail
from ..models import BillyLetterApproval as Event

pytestmark = pytest.mark.django_db


def url(payment, name="installment"):
    return (
        reverse("policies:" + name, args=[payment.pk])
        + "?period="
        + payment.due_date.strftime("%Y-%m")
    )


def submit(client, payment, token, decision="approve"):
    return client.post(
        url(payment, "installment_confirm"),
        {"token": token, "decision": decision},
        secure=True,
    )


def approve(client, payment, kind="request", decision="approve"):
    response = client.get(url(payment), secure=True)
    assert response.status_code == 200
    letter = response.context["confirmation"]
    assert letter["kind"] == kind and letter["status"] in ("new", "changed")
    assert submit(client, payment, letter["token"], decision).status_code == 302
    assert Event.objects.filter(
        payment_id=payment.pk, kind=kind, digest=letter["digest"], decision=decision
    ).exists()
    return letter["token"]


def test_claim_only_after_approval_no_send_and_no_duplicate(queue, client):
    q = queue
    client.force_login(q.owner)
    q.save()
    assert not q.run("draft_list")["ready"]
    url_list = reverse("policies:installments") + "?period=2027-01&scope=confirmation"
    assert client.get(url_list, secure=True).context["confirmation_count"] == 1
    token = approve(client, q.a)
    assert submit(client, q.a, token).status_code == 302
    assert Event.objects.count() == 1
    assert client.get(url_list, secure=True).context["confirmation_count"] == 0
    (first,) = q.run("draft_list")["ready"]
    q.a.paid_date = q.now.date()
    q.a.save(update_fields=["paid_date"])
    assert q.run("draft_reserve", first) == {}
    assert not OutboundEmail.objects.exists()


def test_stale_browser_and_author(queue, client):
    q = queue
    client.force_login(q.owner)
    token = client.get(url(q.a), secure=True).context["confirmation"]["token"]
    assert submit(client, q.b, token).status_code == 403
    assert submit(client, q.a, "bad").status_code == 400
    q.a.amount += 1
    q.a.save(update_fields=["amount"])
    assert submit(client, q.a, token).status_code == 302
    assert not Event.objects.exists()
    q.save()
    approve(client, q.a)
    (first,) = q.run("draft_list")["ready"]
    client.force_login(User.objects.create_user("reader", is_staff=True))
    assert submit(client, q.a, token).status_code == 403
    assert not client.get(url(q.a), secure=True).context.get("confirmation")
    User.objects.filter(pk=q.owner.pk).update(is_superuser=False)
    from .approval import accepted

    assert not accepted(q.a.pk, "request", Event.objects.get().digest)


def test_done_manually_blocks_pilot(queue, client):
    q = queue
    client.force_login(q.owner)
    q.save()
    approve(client, q.a, decision="manual")
    assert not q.run("draft_list")["ready"]
    assert (
        client.get(url(q.a), secure=True).context["confirmation"]["status"] == "manual"
    )
    assert not OutboundEmail.objects.exists()


def test_staff_and_scheduler_have_separate_identities(queue, client):
    q = queue
    author = User.objects.create_superuser("reviewer")
    client.force_login(author)
    approve(client, q.a)
    q.save()
    (candidate,) = q.run("draft_list")["ready"]
    User.objects.filter(pk=author.pk).update(is_active=False)
    assert q.run("draft_reserve", candidate) == {}
    assert not q.run("draft_list")["ready"]
    client.force_login(q.owner)
    assert (
        client.get(url(q.a), secure=True).context["confirmation"]["status"] == "changed"
    )
    approve(client, q.a)
    assert q.run("draft_reserve", candidate)["subject"]
    assert q.run("draft_reserve", candidate) == {}


def test_payment_already_handled_by_staff_blocks_confirmed_pilot(queue, client):
    from .test_observer import make_email

    q = queue
    q.approve(q.a)
    q.save()
    (candidate,) = q.run("draft_list")["ready"]
    make_email(q.a, "sent", attempts=("sent",))
    assert q.run("draft_reserve", candidate) == {}
    assert not q.run("draft_list")["ready"]
    assert OutboundEmail.objects.count() == 1


def test_rescheduled_requires_fresh_explicit_review(queue, client):
    from datetime import timedelta

    q = queue
    client.force_login(q.owner)
    approve(client, q.a)
    q.save()
    (first,) = q.run("draft_list")["ready"]
    q.a.due_date += timedelta(days=1)
    q.a.save(update_fields=["due_date"])
    assert q.run("draft_reserve", first) == {}
    assert q.save()["created"] == 0
    page = client.get(url(q.a), secure=True)
    letter = page.context["confirmation"]
    assert letter["status"] == "changed" and letter["rescheduled"]
    assert "Запроса не было" in page.content.decode()
    old = letter["token"]
    assert submit(client, q.a, old).status_code == 400
    assert submit(client, q.a, old, "reviewed").status_code == 302
    assert q.save()["created"] == 1
    (second,) = q.run("draft_list")["ready"]
    assert first != second
    q.a.due_date -= timedelta(days=1)
    q.a.save(update_fields=["due_date"])
    assert submit(client, q.a, old, "reviewed").status_code == 302
    assert q.run("draft_reserve", second) == {}
    assert q.run("draft_list")["ready"] == []
    assert Event.objects.count() == 2
    approve(client, q.a, decision="reviewed")
    assert q.save()["created"] == 1
    (final,) = q.run("draft_list")["ready"]
    assert q.run("draft_reserve", final)["subject"]
    assert not q.run("draft_reserve", final)
    assert not OutboundEmail.objects.exists()
