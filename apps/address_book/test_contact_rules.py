from datetime import timedelta

import pytest
from django.utils import timezone

from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import make_payment
from apps.insurers.models import LeasingManager
from .models import Channel, Route
from .services import forward_manager_scope
from .test_book import URL, grant, sample
from .test_route_catalog import BOOK, add

pytestmark = pytest.mark.django_db


def link(key):
    return f"{BOOK}&for_contact={key}"


def read(client, key):
    response = client.get(link(key))
    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="route-filter"' not in html and 'id="route-save"' not in html
    assert f"?contact={key}#profile" in html
    assert client.get(URL + f"?contact={key}").context["selected"]["key"] == str(key)
    data = response.context["contact_rules"]
    (_, direct), (_, matches) = data["groups"]
    assert html.count("Открыть правило") == len(direct) + len(matches)
    return html, direct, matches


def test_contact_across_tasks_and_versions(sample, client):
    user, insurer, a, b, _, c = sample
    grant(user)
    c.status = "active"
    c.save()
    keys = [f"channel:{ch.pk}" for ch in c.channels.filter(kind="email").order_by("pk")]
    first = add(insurer, keys=keys)
    add(insurer, a, keys=keys, purpose="quote")
    add(insurer, b, keys=keys)
    add(insurer, b, keys=keys, version=2, status="blocked")
    add(insurer, a, keys=keys, until=timezone.localdate() - timedelta(days=1))
    html, rows, matches = read(client, c.pk)
    assert c.name in html and "Создать правило" in html
    assert not matches and {r["purpose"] for r in rows} == {"request", "quote"}
    assert len(rows) == 2
    for row in rows:
        assert row["assigned"] == [
            ("Кому", "team@example.org"),
            ("Копия", "another@example.org"),
        ]
    general = next(row for row in rows if row["purpose"] == "request")
    assert (
        client.get(URL + "?" + general["query"]).context["answer"]["rule_id"]
        == first.pk
    )
    create = client.get(link(c.pk)).context["contact_rules"]["create_query"]
    editor = client.get(URL + "?" + create)
    assert editor.context["creating"] and editor.context["route_contact"] == c
    assert client.post(link(c.pk), {"action": "blocked"}).status_code == 405
    assert Route.objects.count() == 5
    c.version += 1
    c.save()
    html, rows, matches = read(client, c.pk)
    assert not rows and not matches and "У контакта нет действующих правил" in html


def test_history_and_payment_are_matches_only(sample, client):
    payment = make_payment("HIDDEN-NUMBER")
    _, c, ch, history = history_rule(payment)
    c.status = ch.status = "active"
    c.save()
    ch.save()
    i = payment.policy.insurer
    i.email_primary = ch.value.strip().lower()
    i.save()
    exception = add(i, payment.policy.branch, payment=payment.pk)
    html, rows, matches = read(client, c.pk)
    assert not rows and len(matches) == 2
    assert "Совпадение по адресу" in html and "Создать правило" not in html
    assert "HIDDEN-NUMBER" not in html and "Исключение" in html
    assert {
        client.get(URL + "?" + row["query"]).context["answer"]["rule_id"]
        for row in matches
    } == {history.pk, exception.pk}
    assert client.post(link(c.pk)).status_code == 403


def test_live_manager_backup_and_branch(sample, client, settings):
    user, _, a, b, m, _ = sample
    backup = LeasingManager.objects.create(
        name="Куратор", branch=b, email="backup@example.org"
    )
    settings.ALLIANCE_BACKUP_MANAGER_ID = backup.pk
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
        a.pk: ["office@example.org"],
        b.pk: ["office@example.org"],
    }
    add(None, a, purpose="forward", keys=(f"fixed:{m.pk}", "backup"))
    add(None, b, purpose="forward", manager=m.pk, keys=("branch:0", "manager"))
    rule = add(
        None, a, purpose="forward", manager=m.pk, keys=("branch:0", "backup"), version=2
    )
    rule.scope = forward_manager_scope(a.pk, m.pk)
    rule.save()
    html, direct, matches = read(client, f"m{m.pk}")
    assert len(direct) == 2 and not matches and "backup@example.org" not in html
    assert {r["assigned"][0][0] for r in direct} == {"Кому", "Копия"}
    _, direct, matches = read(client, f"m{backup.pk}")
    assert len(direct) == 2 and not matches
    html, direct, matches = read(client, f"b{a.pk}")
    assert len(direct) == len(matches) == 1
    assert direct[0]["manager_scope"] and matches[0]["branch"] == b
    assert (
        client.get(URL + "?" + direct[0]["query"]).context["answer"]["rule_id"]
        == rule.pk
    )
    assert "Только менеджер" in html
    grant(user)
    for key in (f"m{m.pk}", f"b{a.pk}"):
        query = client.get(link(key)).context["contact_rules"]["create_query"]
        assert client.get(URL + "?" + query).context["creating"]


def test_no_fallback_or_hidden_mail(sample, client, settings):
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {}
    user, i, a, b, m, c = sample
    add(i)
    ch = Channel.objects.create(
        contact=c, kind="email", private=True, value=i.email_primary
    )
    for invalid in (
        "",
        "i1",
        "m0",
        "01",
        f"b{a.pk}",
        f"{c.pk}&new=1",
        f"{c.pk}&for_contact=m{m.pk}",
    ):
        assert client.get(link(invalid)).status_code == 404
    for editor in (False, True):
        if editor:
            grant(user)
        html, rows, matches = read(client, c.pk)
        assert not rows and not matches and i.email_primary not in html
    ch.private = False
    ch.status = "archived"
    ch.save()
    assert i.email_primary not in read(client, c.pk)[0]


def test_editor_can_return_to_private_or_restricted_card(sample, client):
    user, insurer, _, _, _, c = sample
    c.private = True
    c.status = "active"
    c.save()
    c.channels.all().update(private=True)
    ch = Channel.objects.create(
        contact=c, kind="email", value=insurer.email_primary, status="active"
    )
    add(insurer)
    assert client.get(link(c.pk)).status_code == 404
    grant(user)
    html, rows, matches = read(client, c.pk)
    assert "Карточка закрыта" in html and "Создать правило" not in html
    assert not rows and not matches and insurer.email_primary not in html
    c.private = False
    c.save()
    ch.status = "archived"
    ch.save()
    html, rows, matches = read(client, c.pk)
    assert "нет открытой электронной почты" in html and "Создать правило" not in html
    assert not rows and not matches and insurer.email_primary not in html
    c.status = "archived"
    c.save()
    assert client.get(link(c.pk)).status_code == 404
