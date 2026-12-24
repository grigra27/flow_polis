"""Exercise the full editor POST, including the values in closed details."""
import pytest
from django.forms import model_to_dict
from django.urls import reverse

from .test_book import grant, sample
from .test_editor_minimum import NEW, fields

pytestmark = pytest.mark.django_db


def test_closed_fields_survive_email_update(sample, client):
    user, insurer, a, b, _, card = sample
    grant(user)
    card.branch = a
    card.private = True
    card.organization = "Организация"
    card.workplace = "Офис"
    card.position = "Координатор"
    card.note = "По будням"
    card.territories = ["Север", "Юг"]
    card.roles = ["Куратор", "Специалист"]
    card.save()
    phone = card.channels.get(kind="phone")
    phone.label = "Приёмная"
    phone.private = True
    phone.save()
    url = reverse("address_book:editor", args=[card.pk])
    page = client.get(url)
    html = page.content.decode()
    data = fields(client, url)
    form = page.context["form"]
    for field in form:
        count = len(field.field.choices) if field.name == "branches" else 1
        assert html.count(f'name="{field.html_name}"') == count
        data[field.name] = field.value() or ""
    for channel in page.context["channels"]:
        for field in channel.visible_fields():
            assert html.count(f'name="{field.html_name}"') == 1
            if field.value():
                data[field.html_name] = field.value()
    data["channels-0-value"] = "updated@example.org"
    before = model_to_dict(card)
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    phone.refresh_from_db()
    assert card.insurer == insurer and card.branch == a
    assert set(card.branches.all()) == {a, b}
    for name in (
        "name",
        "kind",
        "status",
        "organization",
        "department",
        "workplace",
        "position",
        "note",
        "territories",
        "roles",
        "topics",
        "private",
        "version",
    ):
        assert getattr(card, name) == before[name]
    assert phone.private and phone.extension == "912" and phone.label == "Приёмная"
    assert card.channels.count() == 3
    assert card.channels.filter(value="updated@example.org").exists()
    assert card.channels.filter(value="another@example.org").exists()


def test_extra_errors_open_the_right_sections(sample, client):
    grant(sample[0])
    data = fields(client)
    data.update(
        {
            "branches": ["9999999"],
            "channels-0-value": "first@example.org",
            "channels-1-value": "second@example.org",
            "channels-1-extension": "123",
        }
    )
    page = client.post(NEW, data)
    html = page.content.decode()
    assert page.context["form"].has_error("branches")
    assert '<details class="ce-extra" open>' not in html
    # Contact validation short-circuits the formset, so also check it on its own.
    data.pop("branches")
    page = client.post(NEW, data)
    html = page.content.decode()
    sections = html.split('<fieldset class="ce-method">')
    assert '<details class="ce-more" open>' not in sections[1]
    assert '<details class="ce-more" open>' in sections[2]
    assert 'value="second@example.org"' in sections[2]
    assert 'value="123"' in sections[2] and "Только для телефона" in sections[2]
    assert '<details class="ce-extra" open>' not in html
