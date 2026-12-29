import pytest
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from apps.insurers.models import Branch, Insurer
from .models import Channel, Contact, Route


pytestmark = pytest.mark.django_db


@pytest.fixture
def guide(client):
    user = User.objects.create_user("guide", is_staff=True)
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="policies",
            codename__in=["add_policy", "add_paymentschedule"],
        )
    )
    client.force_login(user)
    company = Insurer.objects.create(
        insurer_name="Учебная компания", email_primary="main@example.test"
    )
    branch = Branch.objects.create(branch_name="Учебный филиал")
    contact = Contact.objects.create(
        name="Отдел взносов", insurer=company, status="active"
    )
    email = Channel.objects.create(
        kind="email", status="active", value="invoice@example.test", contact=contact
    )
    url = (
        reverse("address_book:index")
        + f"?tab=route&insurer={company.pk}&contact={contact.pk}"
    )
    return url, contact, email, branch


@pytest.mark.parametrize("enabled, staff", [(True, True), (True, False), (False, True)])
def test_shared_navigation(client, settings, enabled, staff):
    settings.DIGITAL_EMPLOYEES_ENABLED = enabled
    client.force_login(User.objects.create_user("reader", is_staff=staff))
    menus = []
    for tab in ("contacts", "route", "help"):
        response = client.get(reverse("address_book:index"), {"tab": tab})
        assert response.status_code == 200
        menu = (
            response.content.decode().split('id="navbarNav"', 1)[1].split("</ul>", 1)[0]
        )
        assert ("Цифровые сотрудники" in menu) == (enabled and staff)
        menus.append(menu)
    assert menus[0] == menus[1] == menus[2]


def test_help_permissions(guide, client):
    url, c, email, branch = guide
    help_url = reverse("address_book:index") + "?tab=help"
    admin = client.get(help_url)
    assert admin.status_code == 200
    assert 'id="letters"' in admin.content.decode()
    removed = reverse("address_book:index") + "removed/"
    assert removed not in admin.content.decode()
    assert "Как удалить контакт?" in admin.content.decode()
    for page in (admin, client.get(url)):
        assert "Правила переписки" in page.content.decode()
        assert "Цифровые сотрудники" not in page.content.decode().split("</nav>", 1)[1]
    assert (
        "Удаление окончательное" in admin.content.decode()
        and "Изменения вступают в силу сразу" in admin.content.decode()
    )
    client.force_login(User.objects.create_user("viewer"))
    help_page = client.get(help_url)
    assert (
        help_page.status_code == 200
        and "Подставить в пустое поле" in help_page.content.decode()
    )
    assert "?tab=review" not in help_page.content.decode()
    assert removed not in help_page.content.decode()
    assert "Как удалить контакт?" not in help_page.content.decode()
    assert client.post(help_url).status_code == 405
    response = client.get(url)
    assert response.status_code == 200 and "signature" not in response.context
    assert email.value not in response.content.decode()
    assert "Показать правило" in response.content.decode()
    assert "Сохранить правило" not in response.content.decode()
    assert client.post(url, {"action": "active"}).status_code == 403
    c.private = True
    c.save()
    assert client.get(url).status_code == 404


def test_from_card_and_existing_assignment(guide, client):
    url, c, email, branch = guide
    page = client.get(url)
    assert page.status_code == 200
    assert not Route.objects.exists()
    assert "Сохранить правило" in page.content.decode()
    key = f"channel:{email.pk}"
    choices = page.context["route_rows"]
    assert (
        choices[0]["preferred"]
        and choices[0]["key"] == key
        and choices[0]["role"] == "to"
    )
    assert 'name="manager"' not in page.content.decode()
    first = dict(
        signature=page.context["signature"], action="active", to=["email_primary"]
    )
    assert client.post(url, first).status_code == 302
    assert client.post(url, first).status_code == 409
    specific = url + f"&branch={branch.pk}"
    page = client.get(specific)
    assert page.context["replace_needed"] and page.context["inherited"]
    assert {row["key"] for row in page.context["route_rows"] if row["role"]} == {
        "email_primary"
    }
    update = dict(signature=page.context["signature"], action="active", to=[key])
    assert client.post(specific, update).status_code == 400
    update["replace"] = "yes"
    assert client.post(url, update).status_code == 409
    assert client.post(specific, {**update, "cc": [key]}).status_code == 400
    assert client.post(specific, update).status_code == 302
    assert client.get(specific).context["answer"]["to"] == [email.value]
    assert client.get(url).context["answer"]["to"] == ["main@example.test"]
    assert Route.objects.count() == 2


def test_only_confirmed_and_unambiguous(guide, client):
    url, c, email, branch = guide
    other = Channel.objects.create(
        contact=c, kind="email", status="active", value="second@example.test"
    )
    choices = client.get(url).context["route_rows"]
    assert len([row for row in choices if row["preferred"]]) == 2
    assert not any(row["role"] for row in choices)
    other.private = True
    other.save()
    page = client.get(url)
    assert other.value not in page.content.decode()
    email.status = "review"
    email.save()
    assert client.get(url).context["preferred_count"] == 0
    assert (
        client.post(
            url,
            dict(
                signature=page.context["signature"],
                action="active",
                to=[f"channel:{email.pk}"],
            ),
        ).status_code
        == 409
    )
    assert "scope" not in client.get(url + "&payment=100001").context
    assert not Route.objects.exists()


def test_forward_requires_copy(guide, client):
    _, c, email, branch = guide
    c.insurer = None
    c.branch = branch
    c.save()
    url = (
        reverse("address_book:index")
        + f"?tab=route&purpose=forward&branch={branch.pk}&contact={c.pk}"
    )
    page = client.get(url)
    assert 'name="insurer"' not in page.content.decode()
    assert 'name="manager"' in page.content.decode()
    data = dict(
        signature=page.context["signature"], action="active", to=[f"channel:{email.pk}"]
    )
    assert client.post(url, data).status_code == 400
    assert not Route.objects.exists()


@pytest.mark.parametrize("editor", [False, True])
def test_faq_current_actions_and_links(guide, client, editor):
    from html import unescape
    import re

    from .directory import KINDS
    from .services import PURPOSES

    if not editor:
        client.force_login(User.objects.create_user("reader"))
    book = reverse("address_book:index")
    response = client.get(book, {"tab": "help"})
    assert response.status_code == 200
    faq = (
        response.content.decode()
        .split('id="book-help"', 1)[1]
        .split("<!-- /book-help -->", 1)[0]
    )
    for label in (
        'id="contacts"',
        'id="letters"',
        *KINDS.values(),
        *PURPOSES.values(),
        "Комментарий",
        "Открыть правило",
        "Совпадение по адресу",
        "К карточке",
        "Подставить получателей",
        "Подставить в пустое поле",
    ):
        assert label in faq
    assert "Открыть правила" not in faq
    for action in (
        "Добавить контакт",
        "Исправить",
        "Создать правило",
        "Сохранить контакт",
        "Отключить правило",
        "Включить правило",
        "Больше не использовать",
        "Удалить навсегда",
    ):
        assert (action in faq) == editor
    links = {unescape(url) for url in re.findall(r'href="([^"]+)"', faq)}
    assert reverse("policies:scheduled_payments") in links
    assert (reverse("address_book:new") in links) == editor
    for purpose in PURPOSES:
        assert f"{book}?tab=route&purpose={purpose}" in links
    for url in links:
        if url.startswith(book):
            assert client.get(url).status_code == 200
