"""Only public, applicable quote contacts may label the ZS mail editor."""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.address_book.models import Channel, Contact
from apps.address_book.services import options
from apps.insurers.models import Branch, Insurer
from . import routing
from .test_service import COPY, OTHER, TO, env, post, rule

pytestmark = pytest.mark.django_db


def channel(pair, email, name, **attrs):
    contact = Contact.objects.create(
        insurer_id=pair["insurer_ref"], name=name, status="active", **attrs
    )
    return Channel.objects.create(
        kind="email", value=email, contact=contact, status="active"
    )


def test_names_follow_selected_channels_and_preserve_the_approval(client, env):
    main = channel(env, "Team@example.invalid", "Анна <СК>")
    channel(env, main.value.lower(), "Другой получатель")
    copy = channel(env, OTHER, "", department="Отдел сопровождения")
    pool = options("quote", env["insurer_ref"], None)
    targets = []
    for item, role in ((copy, "cc"), (main, "to")):
        key = f"channel:{item.pk}"
        targets.append(dict(key=key, role=role, stamp=pool[key]["stamp"]))
    rule(env, targets=targets)
    original = routing.resolve(env)
    response = post(client, "resolve", env)
    assert response["to"] == [main.value] and response["cc"] == [OTHER]
    assert response.pop("recipient_names") == {
        main.value: main.contact.name,
        main.value.lower(): main.contact.name,
        OTHER: copy.contact.department,
    }
    assert response == original
    main.contact.name = "Новое имя"
    main.contact.save(update_fields=["name"])
    current = post(client, "resolve", env)
    assert current["recipient_names"][main.value] == main.contact.name
    assert current["route_revision"] == original["route_revision"]


def test_shared_mailbox_uses_winning_rule_and_never_guesses(client, env):
    common = channel(env, TO, "Общий отдел")
    local = channel(env, TO, "Местный отдел", branch_id=env["branch_ref"])
    assert post(client, "resolve", env)["recipient_names"] == {}
    rule(env, key=f"channel:{common.pk}")
    assert post(client, "resolve", env)["recipient_names"] == {TO: common.contact.name}
    rule(env, branch_id=env["branch_ref"], key=f"channel:{local.pk}")
    assert post(client, "resolve", env)["recipient_names"] == {TO: local.contact.name}
    local.contact.name = ""
    local.contact.save(update_fields=["name"])
    assert post(client, "resolve", env)["recipient_names"] == {}
    local.private = True
    local.save()
    blocked = post(client, "resolve", env)
    assert blocked["routing_state"] == "blocked" and not blocked.get("recipient_names")


def test_suggestions_are_filtered_before_names_are_assigned(client, env):
    branch = Branch.objects.create(branch_name="Другое отделение")
    other = Insurer.objects.create(insurer_name="Другая СК")
    channel({"insurer_ref": other.pk}, TO, "Иная СК")
    channel(env, TO, "Чужой филиал", branch=branch)
    across = channel(env, TO, "Другая территория")
    across.contact.branches.add(branch)
    channel(env, COPY, "Скрытая копия")
    channel(env, "private@example.invalid", "Закрытый", private=True)
    dormant = channel(env, "inactive@example.invalid", "Бывший сотрудник")
    dormant.contact.status = "archived"
    dormant.contact.save()
    retired = channel(env, "retired@example.invalid", "Старый адрес")
    retired.status = "review"
    retired.save()
    visible = channel(env, OTHER, "Общий контакт", branch=branch, territories=["all"])
    response = post(client, "resolve", env)
    assert response["routing_state"] == "no_rule"
    assert response["contacts"] == [TO, OTHER]
    assert response["recipient_names"] == {OTHER: visible.contact.name}


def test_labels_do_not_add_queries_or_change_delivery_input(env):
    for n in range(10):
        channel(env, f"mail{n}@example.invalid", f"Сотрудник {n}")
    with CaptureQueriesContext(connection) as base:
        original = routing.resolve(env)
    with CaptureQueriesContext(connection) as decorated:
        response = routing.resolve(env, include_names=True)
    assert len(base) == len(decorated)
    assert len(response.pop("recipient_names")) == 10
    assert response == original
