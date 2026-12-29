"""Navigation between the ecosystem hub, master cards and the address book."""
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from apps.address_book.models import Channel, Contact, Route
from apps.address_book.test_route_catalog import add
from apps.clients.models import Client as LeasingClient

from .models import Branch, Insurer, LeasingManager

pytestmark = pytest.mark.django_db


@pytest.fixture(params=[False, True], ids=["reader", "editor"])
def session(request, settings):
    settings.DIGITAL_EMPLOYEES_ENABLED = True
    user = get_user_model().objects.create_user(
        username="staff", is_staff=request.param, is_superuser=request.param
    )
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    return client, request.param


def test_hub_counts_navigation_and_private_search(session):
    client, editor = session
    company = Insurer.objects.create(insurer_name="Учебная компания")
    branch = Branch.objects.create(branch_name="Первый")
    Branch.objects.create(branch_name="Второй")
    for number in range(3):
        LeasingManager.objects.create(name=f"Менеджер {number}", branch=branch)
    for number in range(4):
        LeasingClient.objects.create(client_name=f"Тест {number}")
    for hidden in (False, True):
        c = Contact.objects.create(
            name="Закрытый" if hidden else "Открытый",
            status="active",
            private=hidden,
            insurer=company,
        )
        Channel.objects.create(
            contact=c,
            kind="email",
            value=f"search-{int(hidden)}@example.test",
            status="active",
        )

    page = client.get(reverse("insurers:ecosystem"))
    assert page.status_code == 200
    html = page.content.decode()
    assert ("Цифровые сотрудники" in html) == editor
    assert "<h1>Экосистема</h1>" in html
    assert html.count('class="ecosystem-hub-tile"') == 4
    counts = re.findall(r'class="ecosystem-hub-meta">(\d+)<', html)
    assert counts == ["2", "3", "4", "1"]
    assert 'href="/address-book/?tab=route"' in html
    assert 'href="/address-book/?tab=help"' in html
    assert 'href="/address-book/" class="hub-book-link"' in html
    assert "search-1@example.test" not in html
    search = html.split('class="hub-search"', 1)[1].split("</form>", 1)[0]
    assert 'method="post" action="/address-book/"' in search
    assert 'name="q"' in search and 'name="csrfmiddlewaretoken"' in search
    address = "search-1@example.test"
    book = reverse("address_book:index")
    assert client.post(book, {"q": address}).status_code == 403
    result = client.post(
        book, {"q": address, "csrfmiddlewaretoken": client.cookies["csrftoken"].value}
    )
    assert result.status_code == 302 and address not in result.url
    assert "q" not in parse_qs(urlsplit(result.url).query)
    found = client.get(result.url)
    assert found.status_code == 200
    assert ("Закрытый" in found.content.decode()) == editor


def rules_from_card(client, name, record, kind):
    card = client.get(
        reverse("insurers:" + name, args=[record.pk]),
        {"book": "/address-book/?tab=route", "branch": 999, "purpose": "quote"},
    )
    assert card.status_code == 200
    html = card.content.decode()
    assert f'href="/address-book/?{kind}={record.pk}">Все контакты' in html
    assert 'href="/address-book/?tab=route">← Вернуться к подборке' in html
    (link,) = re.findall(r'<a href="([^"]+)">Правила переписки', html)
    url = unescape(link)
    rules = client.get(url)
    assert rules.status_code == 200
    return rules


@pytest.mark.parametrize(
    "kind, page", [("insurer", "detail"), ("branch", "branch_detail")]
)
def test_company_or_branch_picks_only_the_known_condition(session, kind, page):
    client, editor = session
    company = Insurer.objects.create(
        insurer_name="Учебная компания", email_primary="one@example.test"
    )
    other = Insurer.objects.create(
        insurer_name="Другая компания", email_primary="two@example.test"
    )
    branch = Branch.objects.create(branch_name="Первый")
    extra = Branch.objects.create(branch_name="Второй")
    add(company, branch)
    add(other, extra)
    record = company if kind == "insurer" else branch
    rules = rules_from_card(client, page, record, kind)
    assert rules.wsgi_request.GET.dict() == {
        "tab": "route",
        f"filter_{kind}": str(record.pk),
    }
    catalog = rules.context["catalog"]
    assert catalog["filtered"] and rules.context["confirm"] == editor
    assert len(catalog["rows"]) == 1
    assert catalog["rows"][0][kind] == record
    assert catalog["rows"][0]["to"] == [company.email_primary]
    assert other.email_primary not in rules.content.decode()
    lookup = client.get(reverse("address_book:index") + "?" + catalog["lookup"])
    assert lookup.status_code == 200
    assert lookup.context[kind] == record
    assert lookup.context["branch" if kind == "insurer" else "insurer"] is None
    assert not lookup.context["answer"]["ready"]
    assert Route.objects.count() == 2


def test_manager_requires_the_deal_branch_even_with_home_office(session, settings):
    client, editor = session
    home = Branch.objects.create(branch_name="Офис менеджера")
    manager = LeasingManager.objects.create(
        name="Учебный менеджер", email="test@example.test", branch=home
    )
    deal = Branch.objects.create(branch_name="Филиал сделки")
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
        home.pk: ["office@example.test"],
        deal.pk: ["deal@example.test"],
    }
    for branch in (home, deal):
        add(
            None,
            branch,
            purpose="forward",
            manager=manager.pk,
            keys=("branch:0", "manager"),
        )
    rules = rules_from_card(client, "manager_detail", manager, "manager")
    assert rules.wsgi_request.GET.dict() == {
        "tab": "route",
        "purpose": "forward",
        "manager": str(manager.pk),
    }
    assert rules.context["manager"] == manager
    assert rules.context["branch"] is None
    assert rules.context["confirm"] == editor
    assert not rules.context["answer"]["ready"]
    assert not rules.context["answer"]["to"] and not rules.context["answer"]["cc"]
    assert "Выберите филиал сделки" in rules.content.decode()
    assert "office@example.test" not in rules.content.decode()
    selected = client.get(
        reverse("address_book:index"),
        {**rules.wsgi_request.GET.dict(), "branch": deal.pk},
    )
    answer = selected.context["answer"]
    assert answer["ready"] and answer["to"] == ["deal@example.test"]
    assert answer["cc"] == [manager.email]
    assert Route.objects.count() == 2
