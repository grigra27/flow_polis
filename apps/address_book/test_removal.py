"""Synthetic data only. No dispatch, network or master record changes."""
import json

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from .directory import directory
from .forms import ContactForm
from .models import Channel, Contact, Route, SourceRecord
from .services import suggest
from .test_guide import guide  # noqa: F401
from .test_yonote import run, source  # noqa: F401

pytestmark = pytest.mark.django_db
BOOK = "/address-book/"
REMOVED = BOOK + "removed/"


def links(c):
    return [reverse("address_book:" + op, args=[c.pk]) for op in ("remove", "restore")]


def form(client, url):
    response = client.get(url)
    assert response.status_code == 200
    assert "csrfmiddlewaretoken" in response.content.decode()
    return {
        "signature": response.context["signature"],
        "version": response.context["card"].version,
    }


def test_edit_permission_confirmation_and_replay(client, guide):
    _, c, email, branch = guide
    delete, restore = links(c)
    admin = User.objects.get(username="guide")
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(admin)
    data = form(strict, delete)
    assert strict.post(delete, data).status_code == 403
    assert (
        strict.put(
            delete, HTTP_X_CSRFTOKEN=strict.cookies["csrftoken"].value
        ).status_code
        == 405
    )
    assert client.get(restore).status_code == 404
    assert client.get(BOOK + f"contact/i{c.insurer_id}/remove/").status_code == 404
    assert "archived" not in dict(ContactForm().fields["status"].choices)
    client.force_login(User.objects.create_user("limited", is_staff=True))
    for url in [delete, restore, REMOVED]:
        assert client.get(url).status_code == 403
    assert client.post(delete, data).status_code == 403
    assert client.post(restore, data).status_code == 403
    assert not c.sources.exists()
    client.force_login(admin)
    assert client.post(delete, {"signature": data["signature"]}).status_code == 409
    assert client.post(delete, dict(data, signature="")).status_code == 409
    email.label = "Изменено"
    email.save()
    assert client.post(delete, data).status_code == 409
    data = form(strict, delete)
    data["csrfmiddlewaretoken"] = strict.cookies["csrftoken"].value
    assert strict.post(delete, data).status_code == 302
    assert strict.post(delete, data).status_code == 409
    assert strict.post(restore, data).status_code == 409
    assert strict.post(restore, form(strict, restore)).status_code == 403
    assert c.name in client.get(REMOVED).content.decode()
    assert client.get(BOOK + f"?contact={c.pk}").status_code == 404
    assert client.get(BOOK + f"contact/{c.pk}/").status_code == 404
    assert c.sources.count() == 1
    rollback = Contact.objects.create(status="archived", private=True, source="yonote")
    assert client.get(links(rollback)[1]).status_code == 404


@pytest.mark.parametrize("role", ["to", "cc"])
def test_no_fallback_no_reactivation_after_restore(client, guide, role):
    url, c, email, branch = guide
    delete, restore = links(c)
    c.branches.add(branch)
    key = f"channel:{email.pk}"

    def save(path, **recipients):
        data = dict(
            signature=client.get(path).context["signature"],
            action="active",
            replace="yes",
            **recipients,
        )
        assert client.post(path, data).status_code == 302

    save(url, to="email_primary")
    old = form(client, delete)
    path = url + f"&branch={branch.pk}"
    recipients = {"to": key} if role == "to" else {"to": "email_primary", "cc": key}
    save(path, **recipients)
    assert client.post(delete, old).status_code == 409
    assert client.get(delete).context["rule_count"] == 1
    args = dict(purpose="request", insurer_id=c.insurer_id, branch_id=branch.pk)
    assert suggest(**args)[role] == [email.value]
    edit = BOOK + f"contact/{c.pk}/"
    old_editor = client.get(edit).context["signature"]
    assert client.post(delete, form(client, delete)).status_code == 302
    assert client.post(edit, {"signature": old_editor}).status_code == 409
    assert client.get(url).status_code == 404
    answer = suggest(**args)
    assert not answer["ready"] and not answer["to"] and not answer["cc"]
    assert "сохраните правило" in answer["reason"]
    assert suggest(purpose="request", insurer_id=c.insurer_id)["to"] == [
        "main@example.test"
    ]
    assert Route.objects.count() == 2
    back = form(client, restore)
    assert client.post(restore, back).status_code == 302
    assert client.post(restore, back).status_code == 409
    c.refresh_from_db()
    email.refresh_from_db()
    assert c.status == email.status == "review"
    assert c.version == 3 and c.branches.get() == branch
    assert client.post(edit, {"signature": old_editor}).status_code == 409
    assert c.sources.filter(source="audit").count() == 2
    check = client.get(BOOK, {"tab": "review", "contact": c.pk})
    assert (
        client.post(
            reverse("address_book:review_contact", args=[c.pk]),
            {"action": "confirm", "signature": check.context["review_signature"]},
        ).status_code
        == 302
    )
    assert not suggest(**args)["ready"]
    save(path, **recipients)
    assert suggest(**args)[role] == [email.value]


def test_queue_sources_privacy_and_stale_confirmation(client, guide):
    _, c, email, branch = guide
    c.status = "review"
    c.private = True
    c.save()
    ch = Channel.objects.create(
        contact=c, kind="phone", value="123", private=True, status="archived"
    )
    src = SourceRecord.objects.create(
        contact=c,
        source="yonote",
        key="synthetic",
        flags=["Все территории без уточнения"],
    )
    delete, restore = links(c)
    queue = BOOK + "?tab=review"
    page = client.get(queue)
    assert delete + "?origin=review" in page.content.decode()
    decision = {"action": "confirm", "signature": page.context["review_signature"]}
    url = reverse("address_book:review_contact", args=[c.pk])
    action = delete + "?origin=review"
    assert client.post(action, form(client, action)).url == queue
    assert client.get(queue).context["total"] == 0
    assert client.post(url, decision).status_code == 409
    for reviewer in (False, True):
        assert not directory(reviewer=reviewer, query=email.value)
    for suffix in ("all", "yonote", "yonote&group=all"):
        assert not client.get(queue + "&queue=" + suffix).context["queue"]
    assert client.get(queue + f"&source={src.pk}").status_code == 404
    assert (
        client.post(BOOK + f"review/{src.pk}/", {"status": "accepted"}).status_code
        == 404
    )
    assert client.post(restore, form(client, restore)).status_code == 302
    assert client.post(url, decision).status_code == 409
    c.refresh_from_db()
    src.refresh_from_db()
    ch.refresh_from_db()
    assert c.private and ch.private and ch.status == "archived"
    assert src.status == "review" and src.contact_id == c.pk
    assert not directory(reviewer=False, query=email.value)


def test_same_and_revised_import_cannot_resurrect(client, guide, source):
    folder, file = source
    run(folder, True, run(folder)["plan"])
    c = Contact.objects.get(name="Первый Тест")
    delete, restore = links(c)
    n = Contact.objects.count()
    assert client.post(delete, form(client, delete)).status_code == 302
    assert run(folder, True, run(folder)["plan"])["written"] == 0
    content = json.loads(file.read_text())
    content["rowsData"][0]["values"]["a"] = "revision@example.test"
    file.write_text(json.dumps(content))
    change = run(folder)
    assert change["counts"]["new_contacts"] == 0
    run(folder, True, change["plan"])
    assert (
        Contact.objects.count() == n and c.sources.filter(source="yonote").count() == 2
    )
    assert not Channel.objects.filter(value="revision@example.test").exists()
    c.refresh_from_db()
    assert c.status == "archived"
