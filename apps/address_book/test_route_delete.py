from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import IntegrityError
from django.utils import timezone

from .models import Route
from .test_book import grant, sample
from .test_route_catalog import BOOK, add
from .test_rule_lifecycle import submit

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "purpose, status",
    [("request", "blocked"), ("quote", "revoked"), ("forward", "blocked")],
)
def test_delete_then_recreate_with_fresh_recipients(
    sample, client, settings, purpose, status
):
    user, insurer, branch, _, _, contact = sample
    grant(user)
    contact.status = "active"
    contact.save()
    if purpose == "forward":
        settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
            branch.pk: ["office@example.org", "copy@example.org"]
        }
        rule = add(None, branch, purpose=purpose, keys=("branch:0", "branch:1"))
        new_targets = dict(to="branch:1", cc="branch:0")
    else:
        rule = add(insurer, branch, purpose=purpose)
        channel = contact.channels.get(value="team@example.org")
        new_targets = dict(to=f"channel:{channel.pk}")
    rule.until = timezone.localdate() - timedelta(days=1)
    rule.save()
    base = BOOK + f"&purpose={purpose}&branch={branch.pk}"
    if rule.insurer_id:
        base += f"&insurer={rule.insurer_id}"
    edit, create = base + "&edit=1", base + "&new=1"
    assert submit(client, edit, action=status).status_code == 302
    assert "Удалить правило" in client.get(BOOK).content.decode()
    assert "Удалить правило" in client.get(edit).content.decode()
    delete = edit + "&delete=1"
    confirmation = client.get(delete)
    html = confirmation.content.decode()
    assert "более общего правила" in html and "Подтвердить удаление" in html
    assert 'id="route-save"' not in html
    signature = confirmation.context["signature"]
    assert Route.objects.count() == 2
    assert submit(client, delete, action="delete", signed=signature).url == BOOK
    assert submit(client, delete, action="delete", signed=signature).status_code in (
        404,
        409,
    )
    assert client.get(edit).status_code == 404
    assert not client.get(BOOK).context["catalog"]["disabled"]
    deleted = Route.objects.get(scope=rule.scope, version=3)
    assert deleted.status == "deleted" and deleted.author_id == user.pk
    assert not deleted.targets and deleted.until is None
    assert Route.objects.get(pk=rule.pk).targets == rule.targets
    fresh = client.get(create).context
    assert fresh["version"] == 3 and not fresh["duplicate"] and not fresh["history"]
    assert not fresh["saved_until"] and not fresh["expired"] and not fresh["can_enable"]
    assert fresh["route_rows"] and not any(row["role"] for row in fresh["route_rows"])
    assert submit(client, create, **new_targets).status_code == 302
    assert Route.objects.get(scope=rule.scope, version=4).until is None
    assert "Удалено" in client.get(edit).content.decode()
    assert submit(client, edit, action="blocked").status_code == 302
    assert submit(client, delete, action="delete", signed=signature).status_code == 409
    assert Route.objects.count() == 5


def test_delete_requires_current_confirmation_for_same_editor_and_rule(sample, client):
    user, insurer, branch, other, *_ = sample
    grant(user)
    rule = add(insurer, branch)
    add(insurer, other, status="revoked", keys=())
    prefix = BOOK + f"&purpose=request&insurer={insurer.pk}&edit=1&branch="
    edit = prefix + str(branch.pk)
    delete = edit + "&delete=1"
    assert client.get(delete).status_code == 404
    assert submit(client, edit, action="delete").status_code == 400
    assert submit(client, edit, action="blocked").status_code == 302
    signed = client.get(delete).context["signature"]
    for wrong in (edit, prefix + str(other.pk) + "&delete=1"):
        assert submit(client, wrong, signed=signed, action="delete").status_code == 409
    assert submit(client, delete, signed=signed, action="active").status_code == 400
    assert (
        submit(
            client, delete, signed=signed, action="delete", to="email_primary"
        ).status_code
        == 400
    )
    with patch.object(Route.objects, "create", side_effect=IntegrityError("conflict")):
        assert submit(client, delete, signed=signed, action="delete").status_code == 409
    assert submit(client, edit, action="enable").status_code == 302
    assert submit(client, delete, signed=signed, action="delete").status_code in (
        404,
        409,
    )
    assert Route.objects.get(scope=rule.scope, version=3).status == "active"
    assert submit(client, edit, action="blocked").status_code == 302
    signed = client.get(delete).context["signature"]
    user.is_staff = False
    user.save()
    assert client.get(delete).status_code == 403
    assert submit(client, delete, signed=signed, action="delete").status_code == 403
    assert "Удалить правило" not in client.get(BOOK).content.decode()
    assert not Route.objects.filter(status="deleted").exists()


def test_request_fallback_is_not_the_saved_branch_selection(sample, client):
    user, insurer, branch, _, _, contact = sample
    grant(user)
    common = add(insurer)
    base = BOOK + f"&purpose=request&insurer={insurer.pk}"
    html = client.get(base + "&new=1").content.decode()
    assert '<option value="">Все филиалы</option>' in html
    assert "общих получателей" in html
    url = base + f"&branch={branch.pk}"
    assert "Отключить правило" not in client.get(url).content.decode()
    contact.status = "active"
    contact.save()
    channel = contact.channels.get(value="team@example.org")
    key = f"channel:{channel.pk}"
    add(insurer, branch, keys=(key,))
    edit = url + "&edit=1"
    assert submit(client, edit, action="blocked").status_code == 302
    ctx = client.get(edit).context
    assert ctx["answer"]["rule_id"] == common.pk and ctx["answer"]["ready"]
    assert ctx["disabled"] and not ctx["inherited"] and ctx["can_enable"]
    assert [row["key"] for row in ctx["route_rows"] if row["role"]] == [key]
    channel.private = True
    channel.save()
    ctx = client.get(edit).context
    assert ctx["answer"]["rule_id"] == common.pk and ctx["answer"]["ready"]
    assert not ctx["can_enable"] and not any(row["role"] for row in ctx["route_rows"])
    assert submit(client, edit + "&delete=1", action="delete").status_code == 302
    ctx = client.get(url + "&new=1").context
    assert ctx["inherited"] and not any(row["role"] for row in ctx["route_rows"])
