"""Only synthetic fixtures. No mail dispatch or live data."""
import io
import json

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import reverse

from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import make_payment

from .models import Channel, Contact, Route, SourceRecord
from .services import suggest
from .test_guide import guide  # noqa: F401
from .test_yonote import run, source  # noqa: F401

pytestmark = pytest.mark.django_db
BOOK = "/address-book/"


def delete_url(c):
    return reverse("address_book:remove", args=[c.pk])


def form(client, url):
    response = client.get(url)
    assert response.status_code == 200
    assert "Удалить навсегда" in response.content.decode()
    return dict(
        signature=response.context["signature"],
        version=response.context["card"].version,
    )


def test_permissions_csrf_stale_and_physical_deletion(client, guide):
    _, c, email, branch = guide
    c.branches.add(branch)
    c.private = True
    c.save()
    Channel.objects.create(contact=c, kind="phone", status="archived", value="123")
    record = SourceRecord.objects.create(
        key="audit:1", source="audit", contact=c, raw={"old": "private@example.test"}
    )
    other = Contact.objects.create(status="active")
    shared = Channel.objects.create(contact=other, kind="email", value=email.value)
    delete = delete_url(c)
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
    for old in [
        BOOK + "removed/",
        BOOK + f"contact/{c.pk}/restore/",
        BOOK + f"contact/i{c.insurer_id}/remove/",
    ]:
        assert client.get(old).status_code == client.post(old, data).status_code == 404
    client.force_login(User.objects.create_user("limited", is_staff=True))
    assert (
        client.get(delete).status_code == client.post(delete, data).status_code == 403
    )
    client.force_login(User.objects.create_superuser("other"))
    assert client.post(delete, data).status_code == 409
    client.force_login(admin)
    assert client.post(delete, {"signature": data["signature"]}).status_code == 409
    assert client.post(delete, dict(data, signature="")).status_code == 409
    email.label = "Изменено"
    email.save()
    assert client.post(delete, data).status_code == 409
    data = form(client, delete)
    record.raw = {"name": "new"}
    record.save()
    assert client.post(delete, data).status_code == 409
    data = form(strict, delete)
    data["csrfmiddlewaretoken"] = strict.cookies["csrftoken"].value
    assert strict.post(delete, data).url == BOOK
    assert strict.post(delete, data).status_code == 409
    assert client.get(delete).status_code == 404
    assert not Contact.objects.filter(pk=c.pk).exists()
    assert not Contact.branches.through.objects.exists()
    assert not SourceRecord.objects.exists()
    assert Channel.objects.get() == shared and Contact.objects.get() == other
    c.insurer.refresh_from_db()
    branch.refresh_from_db()


@pytest.mark.parametrize("role", ["to", "cc"])
def test_active_rule_must_be_changed_first(client, guide, role):
    url, c, email, branch = guide
    c.branches.add(branch)
    key = f"channel:{email.pk}"
    delete = delete_url(c)
    old = form(client, delete)
    path = url + f"&branch={branch.pk}"
    recipients = {"to": key} if role == "to" else {"to": "email_primary", "cc": key}
    data = dict(
        signature=client.get(path).context["signature"], action="active", **recipients
    )
    assert client.post(path, data).status_code == 302
    assert client.post(delete, old).status_code == 409
    args = dict(purpose="request", insurer_id=c.insurer_id, branch_id=branch.pk)
    answer = suggest(**args)
    assert answer[role] == [email.value]
    page = client.get(delete)
    assert "Удалить навсегда" not in page.content.decode()
    assert len(page.context["rules"]) == 1
    assert (
        client.post(delete, dict(old, signature=page.context["signature"])).status_code
        == 409
    )
    assert suggest(**args) == answer
    edit = BOOK + "?" + page.context["rules"][0].query
    data = dict(signature=client.get(edit).context["signature"], action="blocked")
    assert client.post(edit, data).status_code == 302
    before = list(Route.objects.order_by("pk").values())
    assert client.post(delete, form(client, delete)).status_code == 302
    assert not suggest(**args)["ready"]
    assert list(Route.objects.order_by("pk").values()) == before


def test_history_dependencies_and_matching_membership(client, guide):
    p = make_payment()
    src, card, ch, rule = history_rule(p)
    card.status = ch.status = "active"
    card.save()
    ch.save()
    args = dict(purpose="request", insurer_id=rule.insurer_id, branch_id=rule.branch_id)
    assert suggest(**args)["ready"]
    page = client.get(delete_url(card))
    assert len(page.context["rules"]) == 1
    assert (
        client.post(
            delete_url(card),
            dict(signature=page.context["signature"], version=card.version),
        ).status_code
        == 409
    )
    assert suggest(**args)["ready"]
    extra = Contact.objects.create(
        insurer=card.insurer, branch=card.branch, status="active"
    )
    Channel.objects.create(contact=extra, kind="email", value=ch.value, status="active")
    assert not suggest(**args)["ready"]
    assert client.get(delete_url(extra)).context["rules"]
    extra.branch = None
    extra.save()
    delete = delete_url(extra)
    assert client.post(delete, form(client, delete)).status_code == 302
    assert suggest(**args)["ready"]
    assert Route.objects.get() == rule and SourceRecord.objects.get() == src


def archive(c, action=Contact.REMOVED):
    c.status = "archived"
    c.save()
    return SourceRecord.objects.create(
        key=f"audit:{c.pk}:{action}",
        source="audit",
        contact=c,
        status="accepted",
        data=dict(action=action),
        raw=dict(before=c.name),
    )


def purge(*args):
    output = io.StringIO()
    call_command("purge_removed_contacts", *args, stdout=output)
    return json.loads(output.getvalue())


def test_exact_preview_excludes_rollbacks_and_rejects_changed_batch(guide):
    _, c, email, _ = guide
    archive(c)
    rollback = Contact.objects.create(source="yonote", status="archived", private=True)
    edited = Contact.objects.create()
    archive(edited, "Изменение")
    before = purge()
    assert before["contacts"] == before["channels"] == before["sources"] == 1
    assert (
        before["deleted"] == 0
        and c.name not in str(before)
        and email.value not in str(before)
    )
    assert Contact.objects.count() == 3
    with pytest.raises(CommandError):
        purge("--apply")
    email.label = "new"
    email.save()
    with pytest.raises(CommandError):
        purge("--apply", "--plan", before["plan"])
    assert Contact.objects.count() == 3
    assert purge("--apply", "--plan", purge()["plan"])["deleted"] == 1
    assert set(Contact.objects.all()) == {rollback, edited}
    assert purge()["contacts"] == 0
    with pytest.raises(CommandError):
        purge("--apply", "--plan", before["plan"])


def test_cleanup_refuses_any_dependency(guide):
    _, c, email, branch = guide
    archive(c)
    other = Contact.objects.create()
    archive(other)
    Route.objects.create(
        purpose="request",
        insurer=c.insurer,
        branch=branch,
        status="active",
        scope="request",
        version=1,
        author_id=1,
        targets=[{"key": f"channel:{email.pk}", "role": "cc"}],
    )
    plan = purge()
    assert plan["blocking_rules"] == 1
    with pytest.raises(CommandError):
        purge("--apply", "--plan", plan["plan"])
    assert Contact.objects.count() == 2 and SourceRecord.objects.count() == 2


def test_cleanup_removes_only_matching_source_and_suppresses_reimport(source):
    folder, file = source
    run(folder, True, run(folder)["plan"])
    first = Contact.objects.get(name="Первый Тест")
    second = Contact.objects.get(name="Второй Тест")
    third = Contact.objects.get(name="Третий Тест")
    fourth = Contact.objects.get(name="Четвёртый Тест")
    kept = list(
        SourceRecord.objects.filter(contact__in=[second, fourth])
        .order_by("pk")
        .values()
    )
    archive(first)
    archive(third)
    plan = purge()
    assert plan["contacts"] == 2 and plan["shared_files"] == 1 and plan["markers"] == 2
    assert purge("--apply", "--plan", plan["plan"])["deleted"] == 2
    assert (
        list(
            SourceRecord.objects.filter(contact__in=[second, fourth])
            .order_by("pk")
            .values()
        )
        == kept
    )
    assert Channel.objects.filter(value="one@example.test").get().contact == second
    assert run(folder, True, run(folder)["plan"])["written"] == 0
    content = json.loads(file.read_text())
    content["rowsData"][0]["values"]["a"] = "revision@example.test"
    file.write_text(json.dumps(content))
    md = folder / "Остальные.md"
    md.write_text(md.read_text().replace("three@example.test", "changed@example.test"))
    change = run(folder)
    assert change["counts"]["new_contacts"] == 0
    assert change["counts"]["skipped_removed"] == 2
    run(folder, True, change["plan"])
    assert Contact.objects.count() == 3
    remaining = str(list(SourceRecord.objects.values()))
    for value in [
        first.name,
        third.name,
        "revision@example.test",
        "three@example.test",
        "changed@example.test",
    ]:
        assert value not in remaining
    assert fourth.name in remaining and "four@example.test" in remaining
    assert all(
        not s.data and not s.raw and not s.contact_id
        for s in SourceRecord.objects.filter(source="yonote_removed")
    )


def test_incompatible_shared_source_stops_entire_operation(source):
    folder, _ = source
    run(folder, True, run(folder)["plan"])
    archive(Contact.objects.get(name="Первый Тест"))
    archive(Contact.objects.get(name="Третий Тест"))
    SourceRecord.objects.filter(data__kind="file", data__file="Остальные.md").update(
        raw={"text": "broken"}
    )
    plan = purge()
    assert plan["incompatible"]
    with pytest.raises(CommandError):
        purge("--apply", "--plan", plan["plan"])
    assert Contact.removed().count() == 2
    assert not SourceRecord.objects.filter(source="yonote_removed").exists()


def test_cleanup_rolls_back_after_source_changes(monkeypatch, source):
    from django.db.models import QuerySet

    folder, _ = source
    run(folder, True, run(folder)["plan"])
    archive(Contact.objects.get(name="Третий Тест"))
    plan = purge()
    original = list(SourceRecord.objects.order_by("pk").values())
    real_delete = QuerySet.delete
    reached = []

    def fail_late(query):
        if query.model is Contact:
            reached.append(SourceRecord.objects.filter(source="yonote_removed").count())
            raise RuntimeError("synthetic failure")
        return real_delete(query)

    monkeypatch.setattr(QuerySet, "delete", fail_late)
    with pytest.raises(CommandError):
        purge("--apply", "--plan", plan["plan"])
    assert reached == [1]
    assert list(SourceRecord.objects.order_by("pk").values()) == original
    assert purge() == plan


def test_markdown_namesake_keeps_other_row(guide, client, source):
    folder, _ = source
    md = folder / "Остальные.md"
    text = md.read_text()
    md.write_text(
        text.replace(
            "## Нет договора", "Третий Тест, next@example.test\n## Нет договора"
        )
    )
    run(folder, True, run(folder)["plan"])
    first = Contact.objects.get(
        name="Третий Тест", channels__value="three@example.test"
    )
    other = Contact.objects.get(name=first.name, channels__value="next@example.test")
    kept = list(other.sources.values())
    first.status = "active"
    first.save()
    delete = delete_url(first)
    assert client.post(delete, form(client, delete)).url == BOOK
    assert run(folder, True, run(folder)["plan"])["written"] == 0
    assert list(other.sources.values()) == kept
    stored = SourceRecord.objects.get(data__kind="file", data__file="Остальные.md").raw[
        "text"
    ]
    assert "three@example.test" not in stored and "next@example.test" in stored


def test_legacy_review_is_not_a_removal_entry_point(guide, client):
    _, c, _, _ = guide
    Channel.objects.create(contact=c, kind="email", value="review@example.test")
    assert "review@example.test" not in client.get(delete_url(c)).content.decode()
    c.status = "review"
    c.save()
    assert client.get(delete_url(c)).status_code == 404
    assert client.post(delete_url(c)).status_code == 409
    c.refresh_from_db()


def test_link_to_payment_rule_retains_manager_context(client, guide):
    from apps.insurers.models import LeasingManager
    from .test_route_catalog import add

    _, c, email, branch = guide
    p = make_payment(city=branch.branch_name, company=c.insurer.insurer_name)
    manager = LeasingManager.objects.create(name="Тест", branch=branch)
    p.policy.leasing_manager = manager
    p.policy.save()
    rule = add(c.insurer, branch, payment=p.pk, keys=(f"channel:{email.pk}",))
    page = client.get(delete_url(c))
    edit = client.get(BOOK + "?" + page.context["rules"][0].query)
    assert edit.context["manager"] == manager
    assert edit.context["editing"] and edit.context["scope"] == rule.scope
