"""Editor and directory must agree without changing existing rules."""
import pytest
from django.urls import reverse
from .models import Channel, Contact, Route
from .test_book import URL, grant, sample
from .test_editor_profile import post_data
from .views import snapshot, token

pytestmark = pytest.mark.django_db


def setup_company(sample):
    user, company, *_, card = sample
    company.insurer_name = "Ингосстрах"
    company.save()
    grant(user)
    return company, card


def test_department_editor_round_trip_and_old_form(client, sample):
    company, card = setup_company(sample)
    edit = reverse("address_book:editor", args=[card.pk])
    page = client.get(edit)
    assert page.context["form"].show_directions
    data = post_data(page)
    before = snapshot(card)
    assert "directions" not in before["contact"]
    assert data["signature"] == token(["contact-editor-v4", sample[0].pk, before])
    data["directions"] = ["equipment", "kasko"]
    assert client.post(edit, data).status_code == 302
    card.refresh_from_db()
    assert card.directions == ["kasko", "equipment"]
    assert client.post(edit, data).status_code == 409
    data = post_data(client.get(edit))
    assert data["directions"] == card.directions
    r = client.post(edit, dict(data, directions=["wrong"]))
    assert r.context["form"].has_error("directions")
    assert client.post(edit, dict(data, insurer="none")).status_code == 302
    card.refresh_from_db()
    assert not card.directions and not card.insurer_id
    assert not client.get(edit).context["form"].show_directions


def test_save_and_directory(client, sample):
    company, card = setup_company(sample)
    card.territories = ["all"]
    card.save()
    url = reverse("address_book:editor", args=[card.pk])
    data = post_data(client.get(url))
    data["directions"] = ["equipment"]
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert (
        card.directions == ["equipment"]
        and card.status == "active"
        and not Route.objects.exists()
    )
    other = Contact.objects.create(name="Ожидает", status="active", insurer=company)
    Channel.objects.create(
        status="active", contact=other, kind="email", value="other@example.org"
    )
    for key, target in (("kasko", None), ("equipment", card), ("unset", other)):
        r = client.get(URL, {"insurer": company.pk, "direction": key})
        assert r.status_code == 200
        assert r.context["direction_total"] == 2
        assert (r.context["selected"] or {}).get("record") == target
        assert [c["record"] for c in r.context["results"]] == (
            [target] if target else []
        )
    hidden = Contact.objects.create(
        insurer=company,
        name="Скрытый",
        status="active",
        private=True,
        directions=["kasko"],
    )
    Channel.objects.create(
        status="active", contact=hidden, kind="email", value="hidden@example.org"
    )
    from django.contrib.auth.models import User

    client.force_login(User.objects.create_user("regular"))
    r = client.get(URL, {"insurer": company.pk, "direction": "kasko"})
    assert r.context["direction_total"] == 2 and not r.context["results"]
    assert "hidden@example.org" not in r.content.decode()


def test_non_split_company_unchanged(client, sample):
    user, company, *_, card = sample
    grant(user)
    assert "direction_filters" not in client.get(URL, {"insurer": company.pk}).context
    url = reverse("address_book:editor", args=[card.pk])
    page = client.get(url)
    assert 'name="directions"' not in page.content.decode()
    assert (
        client.post(
            url, dict(post_data(page), directions=["equipment"], note="Новая запись")
        ).status_code
        == 302
    )
    card.refresh_from_db()
    assert card.status == "active" and not card.directions
