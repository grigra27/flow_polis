"""Existing rules survive documented non-routing changes, never an identity change."""
import pytest
from django.urls import reverse

from apps.billing.observer.book_rules import resolve
from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import make_payment
from .models import Contact, Route
from .services import suggest
from .test_book import grant, sample
from .test_editor_profile import post_data
from .test_route_catalog import BOOK, add
from .test_rule_lifecycle import submit
from .views import audit, snapshot

pytestmark = pytest.mark.django_db


def edit(client, contact, **changes):
    url = reverse("address_book:editor", args=[contact.pk])
    data = post_data(client.get(url))
    data.update(changes)
    assert client.post(url, data).status_code == 302


def history_case(sample, *, confirmed=True):
    grant(sample[0])
    p = make_payment(city="Челябинск", company="Альфа")
    _, c, ch, rule = history_rule(p)
    c.name = "Отдел"
    c.save()
    ch.value = "request@example.org"
    ch.save()
    if confirmed:
        legacy_confirmation(sample[0], c, ch)
    return p, c, ch, rule


def legacy_confirmation(user, c, ch):
    # Reproduce an existing historical revision without the retired HTTP endpoint.
    before = snapshot(c)
    for item in (c, ch):
        item.status = "active"
        item.version += 1
        item.save()
    audit(user, "Подтверждение контакта", {"before": before, "after": snapshot(c)}, c)


def test_history_confirmation_preserves_rule_and_requires_fresh_form(client, sample):
    p, c, ch, rule = history_case(sample, confirmed=False)
    url = BOOK + f"&insurer={rule.insurer_id}&branch={rule.branch_id}&edit=1"
    before = client.get(url).context["signature"]
    assert resolve(p, "request")["ready"]
    legacy_confirmation(sample[0], c, ch)
    c.refresh_from_db()
    ch.refresh_from_db()
    assert c.version == ch.version == 2
    assert c.status == ch.status == "active"
    result = resolve(p, "request")
    assert result["ready"] and result["to"] == [ch.value] and not result["cc"]
    assert result["rule_id"] == rule.pk
    assert (
        submit(client, url, signed=before, to=rule.targets[0]["key"]).status_code == 409
    )
    assert Route.objects.get().targets == rule.targets
    assert client.get(url).context["history"][0]["to"] == [ch.value]


@pytest.fixture
def direct(sample):
    user, insurer, branch, _, _, c = sample
    grant(user)
    c.status = "active"
    c.save()
    keys = [f"channel:{e.pk}" for e in c.channels.filter(kind="email").order_by("pk")]
    rule = add(insurer, branch, keys=keys)
    return c, rule, dict(purpose="request", insurer_id=insurer.pk, branch_id=branch.pk)


def test_direct_multiple_edits_keep_complete_selection(client, direct):
    c, rule, args = direct
    before = suggest(**args)
    assert before["ready"] and before["cc"]
    edit(client, c, note="Уточнение")
    edit(client, c, **{"channels-1-label": "Рабочая почта"})
    edit(client, c, note="Дневной телефон")
    assert suggest(**args) == before
    assert Route.objects.get().targets == rule.targets


@pytest.mark.parametrize(
    "field, temporary, original",
    [
        ("name", "Другой сотрудник", "Специалист"),
        ("private", "on", ""),
        ("channels-1-private", "on", ""),
        ("channels-1-value", "new@example.org", "another@example.org"),
    ],
)
def test_return_to_original_does_not_restore_rule(
    client, direct, field, temporary, original
):
    c, _, args = direct
    for value in (temporary, original):
        edit(client, c, **{field: value})
        result = suggest(**args)
        assert not result["ready"] and not result["to"] and not result["cc"]


def test_history_checks_full_membership(client, sample):
    p, c, _, rule = history_case(sample)
    edit(client, c, note="Первое")
    edit(client, c, note="Второе")
    assert resolve(p, "request")["ready"]
    # The primary branch still matches, but the set of served branches has changed.
    edit(client, c, branches=[rule.branch_id, sample[2].pk])
    assert not resolve(p, "request")["ready"]
    edit(client, c, branches=[rule.branch_id])
    assert not resolve(p, "request")["ready"]


def test_gap_in_evidence_and_stale_enable(client, direct):
    c, rule, args = direct
    url = BOOK + f"&insurer={rule.insurer_id}&branch={rule.branch_id}&edit=1"
    sig = client.get(url).context["signature"]
    edit(client, c, note="Первая правка")
    assert submit(client, url, signed=sig, action="blocked").status_code == 409
    edit(client, c, note="Вторая правка")
    assert suggest(**args)["ready"]
    c.sources.filter(source="audit").order_by("pk").first().delete()
    assert not suggest(**args)["ready"]
    assert submit(client, url, action="blocked").status_code == 302
    assert submit(client, url, action="enable").status_code == 409


def test_archived_channel_does_not_follow_replacement_with_same_mail(client, direct):
    c, _, args = direct
    edit(
        client,
        c,
        **{
            "channels-1-archive": "on",
            "channels-3-kind": "email",
            "channels-3-value": "another@example.org",
        },
    )
    assert not suggest(**args)["ready"]
    assert (
        c.channels.filter(value="another@example.org", status="archived").count() == 1
    )
    assert c.channels.filter(value="another@example.org", status="active").count() == 1


def test_history_keeps_exact_stamp_on_reenable(client, sample):
    p, c, ch, rule = history_case(sample)
    edit(client, c, note="Уточнение")
    assert resolve(p, "request")["ready"]
    url = BOOK + f"&insurer={rule.insurer_id}&branch={rule.branch_id}&edit=1"
    assert submit(client, url, action="blocked").status_code == 302
    assert not resolve(p, "request")["ready"]
    assert submit(client, url, action="enable").status_code == 409


def test_history_does_not_follow_same_mail_to_new_contact(client, sample):
    p, c, ch, rule = history_case(sample)
    edit(client, c, note="Уточнение")
    assert resolve(p, "request")["ready"]
    other = Contact.objects.create(
        name="Другой отдел", insurer_id=rule.insurer_id, branch_id=rule.branch_id
    )
    ch.contact = other
    ch.save()
    assert not resolve(p, "request")["ready"]
