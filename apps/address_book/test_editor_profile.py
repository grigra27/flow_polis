"""Synthetic round trips through the contact editor."""
import pytest
from django.urls import reverse

from apps.insurers.models import Insurer
from .contact_profile import is_alliance, job_text, serves_all
from .models import Channel, SourceRecord
from .test_book import grant, sample
from .test_editor_minimum import NEW
from .views import snapshot, token

pytestmark = pytest.mark.django_db


def post_data(page):
    channels = page.context["channels"]
    data = {
        "signature": page.context["signature"],
        "channels-TOTAL_FORMS": channels.total_form_count(),
        "channels-INITIAL_FORMS": channels.initial_form_count(),
    }
    for form in [page.context["form"], *channels]:
        for field in form:
            if field.value():
                data[field.html_name] = field.value()
    return data


def test_imported_profile_and_explicit_replacement(client, sample):
    user, _, a, b, _, card = sample
    grant(user)
    card.version = 4
    card.position = "Руководитель (Центр)"
    card.roles = ["центр", "Куратор", " КУРАТОР "]
    card.territories = ["Москва", " ALL ", "Другое"]
    card.save()
    card.channels.update(private=True)
    url = reverse("address_book:editor", args=[card.pk])
    page = client.get(url)
    html = page.content.decode()
    for old in (
        "branch",
        "department",
        "workplace",
        "territories",
        "roles",
        "organization",
    ):
        assert f'name="{old}"' not in html
    assert "Выберите организацию" not in html
    assert "Скрыть от обычных сотрудников" in html and "Видят только редакторы" in html
    data = post_data(page)
    assert data["position"] == "Руководитель (Центр) · Куратор"
    assert data["branches"] == ["all"]
    data["channels-0-value"] = "update@example.org"
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert card.version == 4 and set(card.branches.all()) == {a, b}
    assert card.roles == ["центр", "Куратор", " КУРАТОР "]
    assert card.territories == ["Москва", " ALL ", "Другое"]
    assert all(x.private for x in card.channels.all())

    data = post_data(client.get(url))
    data.update(position="Аналитик", branches=[b.pk])
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert not serves_all(card) and card.territories == ["Москва", "Другое"]
    assert card.branches.get() == b
    assert job_text(card) == "Аналитик" and not card.department and not card.roles
    data = post_data(client.get(url))
    assert data["branches"] == [str(b.pk)]
    assert data["position"] == "Аналитик"
    data["note"] = "Днём"
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert not serves_all(card) and card.branches.get() == b
    data = post_data(client.get(url))
    data["branches"] = ["all", a.pk]
    assert client.post(url, data).context["form"].has_error("branches")
    data["branches"] = ["all"]
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert serves_all(card) and not card.branches.exists()


def test_organization_priority_and_old_signature(client, sample):
    user, insurer, _, _, _, card = sample
    grant(user)
    card.channels.filter(kind="email").update(value="demo@ALLIANCE-LEASING.RU")
    url = reverse("address_book:editor", args=[card.pk])
    data = post_data(client.get(url))
    assert data["insurer"] == str(insurer.pk)
    assert not is_alliance(card, card.channels.all())
    before = snapshot(card)
    old = token([user.pk, before])
    response = client.post(url, dict(data, signature=old, branches=[], position=""))
    assert (
        response.status_code == 409 and "Обновите страницу" in response.content.decode()
    )
    assert client.post(url, dict(data, insurer="")).context["form"].has_error("insurer")
    card.refresh_from_db()
    assert snapshot(card) == before
    for choice in ("none", "alliance", str(insurer.pk)):
        data = post_data(client.get(url))
        data["insurer"] = choice
        assert client.post(url, data).status_code == 302
        card.refresh_from_db()
        assert card.insurer_id == (insurer.pk if choice.isdigit() else None)
        assert is_alliance(card, card.channels.all()) == (choice == "alliance")
        assert post_data(client.get(url))["insurer"] == choice
    assert Insurer.objects.count() == 1


def test_only_public_exact_domain_counts(sample, django_assert_num_queries):
    card = sample[-1]
    card.insurer = None
    good = Channel(kind="email", value=" demo@ALLIANCE-leasing.ru ")
    with django_assert_num_queries(0):
        assert is_alliance(card, [good]) and is_alliance(None, [good])
        assert not is_alliance(
            card,
            [
                Channel(kind="email", value=good.value, private=True),
                Channel(kind="email", value=good.value, status="archived"),
                Channel(kind="email", value="demo@alliance-leasing.ru.example"),
                Channel(kind="email", value="demo@sub.alliance-leasing.ru"),
            ],
        )


@pytest.mark.parametrize("purpose", ["forward", "request"])
def test_unchanged_history_initial_values(client, sample, purpose):
    user, insurer, branch, *_ = sample
    grant(user)
    src = SourceRecord.objects.create(
        source="history",
        key="history:demo",
        data=dict(
            purpose=purpose,
            insurer_id=insurer.pk if purpose == "request" else None,
            email="history@alliance-leasing.ru",
            branch_id=branch.pk,
        ),
    )
    url = NEW + f"?source={src.pk}"
    page = client.get(url)
    if purpose == "forward":
        assert "Выберите организацию" in page.content.decode()
    data = post_data(page)
    data["name"] = "Почта"
    assert client.post(url, data).status_code == 302
    src.refresh_from_db()
    card = src.contact
    assert card.kind == "mailbox" and card.channels.get().value == src.data["email"]
    assert is_alliance(card, card.channels.all()) == (purpose == "forward")
    if purpose == "forward":
        assert card.branches.get() == branch
    else:
        assert card.insurer == insurer


def test_comment_round_trip_and_legacy_form(client, sample):
    user, *_, card = sample
    grant(user)
    card.topics = "Счета\r\nАкты"
    card.note = "Акты\nДо 17 часов"
    card.save()
    url = reverse("address_book:editor", args=[card.pk])
    page = client.get(url)
    data = post_data(page)
    html = page.content.decode()
    assert 'name="topics"' not in html and '<textarea name="note"' in html
    assert "Дополнительные сведения" not in html
    for label in ("Сотрудник СК", "Отдел СК", "Общий ящик СК", "Менеджер лизинга"):
        assert label in html
    assert data["note"] == "Счета\nАкты\nДо 17 часов"
    old = token(["contact-editor-v2", user.pk, snapshot(card)])
    assert client.post(url, dict(data, signature=old, note="")).status_code == 409
    data["note"] = data["note"].replace("\n", "\r\n")
    data["name"] = "Куратор"
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert card.topics == "Счета\r\nАкты" and card.note == "Акты\nДо 17 часов"
    data = post_data(client.get(url))
    data["note"] = "Продление\r\n\r\nДо 16 часов"
    invalid = client.post(url, dict(data, name=""))
    assert invalid.context["form"].has_error("name")
    assert "Продление" in invalid.content.decode()
    card.refresh_from_db()
    assert card.topics and card.note == "Акты\nДо 17 часов"
    assert client.post(url, data).status_code == 302
    card.refresh_from_db()
    assert card.note == "Продление\n\nДо 16 часов" and not card.topics
    data = post_data(client.get(url))
    assert client.post(url, dict(data, note="")).status_code == 302
    card.refresh_from_db()
    assert not card.note and not card.topics


def test_comment_surfaces_and_linked_preview(client, sample):
    from .directory import directory

    user, insurer, *_, card = sample
    grant(user)
    card.topics = "Счета"
    card.note = "Счета\nВопросы <пример>"
    card.save()
    assert directory(query="Счета вопросы")[0]["record"] == card
    for params in ({"contact": card.pk}, {"tab": "review", "contact": card.pk}):
        html = client.get("/address-book/", params).content.decode()
        assert html.count("Счета<br>Вопросы &lt;пример&gt;") == 1
        assert "По каким вопросам" not in html
    linked = client.get(reverse("insurers:detail", args=[insurer.pk])).content.decode()
    assert card.name in linked and "Вопросы &lt;пример&gt;" not in linked
    card.private = True
    card.save()
    assert not directory(query="Счета вопросы")
