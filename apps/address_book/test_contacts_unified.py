"""Search, organization scope, and per-row clipboard actions are independent."""
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import User

from apps.insurers.models import Insurer, Branch, LeasingManager

from .models import Contact, Channel, Route
from .test_book import URL, grant

pytestmark = pytest.mark.django_db


class ContactList(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200
        self.rows = {}
        self.organizations = {}
        self.fields = {}
        self.copy = {}
        self.choices = set()
        self.active = None
        self.current = None
        self.feed(response.content.decode().split('id="profile"', 1)[0])

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag in ("input", "select"):
            self.fields[attrs.get("name")] = tag, attrs.get("value")
        if tag == "a" and "firm" in classes:
            name = attrs.get("data-organization", "all")
            self.organizations[name] = attrs["href"]
            if "aria-current" in attrs:
                assert self.active is None
                self.active = name
        if tag == "a" and "contacts-row" in classes:
            self.current = parse_qs(urlsplit(attrs["href"]).query)["contact"][0]
            self.rows[self.current] = attrs["href"]
        if "data-row-copy" in attrs:
            self.copy.setdefault(self.current, []).append(attrs["data-row-copy"])
        if "data-address-toggle" in attrs:
            self.choices.add(self.current)


@pytest.fixture
def reader(client):
    user = User.objects.create_user("reader")
    client.force_login(user)
    return user


def contact(company, name, email, **fields):
    card = Contact.objects.create(insurer=company, name=name, status="active", **fields)
    Channel.objects.create(contact=card, kind="email", value=email, status="active")
    return card


def test_all_results_and_company_links_keep_the_search(client, reader):
    first = Insurer.objects.create(insurer_name="Альфа")
    second = Insurer.objects.create(insurer_name="Бета")
    branch = Branch.objects.create(branch_name="Москва")
    rows = [
        contact(first, "Иван Петров", "first@example.org"),
        contact(second, "Иван Сидоров", "second@example.org"),
        contact(None, "Иван Николаев", "other@example.org"),
        contact(None, "Иван Смирнов", "staff@alliance-leasing.ru"),
    ]
    for card in rows:
        card.branches.add(branch)
    search = client.post(URL, {"q": "Иван", "branch": branch.pk, "kind": "person"})
    key = parse_qs(urlsplit(search.url).query)["search"]
    assert set(parse_qs(urlsplit(search.url).query)) == {"branch", "kind", "search"}
    page = client.get(search.url)
    full = ContactList(page)
    assert full.active == "all" and "insurer" not in full.fields
    assert page.context["all_count"] == len(full.rows) == 4
    assert (
        "Все совпадения" in page.content.decode()
        and "4 совпадения" in page.content.decode()
    )
    for pk, link in full.rows.items():
        opened = client.get(URL + link)
        assert opened.context["selected"]["key"] == pk
        assert ContactList(opened).rows == full.rows
        assert ContactList(opened).active == "all"
    for company, value in [
        ("Альфа", str(first.pk)),
        ("Бета", str(second.pk)),
        ("Без страховщика", "unassigned"),
        ("Альянс Лизинг", "alliance"),
    ]:
        scoped = ContactList(client.get(full.organizations[company]))
        assert scoped.active == company and len(scoped.rows) == 1
        assert scoped.fields["insurer"] == ("input", value)
        query = parse_qs(urlsplit(scoped.organizations["all"]).query)
        assert query == {"search": key, "branch": [str(branch.pk)], "kind": ["person"]}
        assert ContactList(client.get(scoped.organizations["all"])).rows == full.rows
        refreshed = client.post(URL, {"q": "Иван", "insurer": value}, follow=True)
        assert ContactList(refreshed).active == company
        assert len(refreshed.context["results"]) == 1


def test_shared_first_and_only_distinct_public_mailboxes(client, reader):
    insurer = Insurer.objects.create(insurer_name="Компания")
    person = contact(insurer, "Андрей", "person@example.org")
    common = contact(insurer, "Ящик", "common@example.org", kind="mailbox")
    secret = contact(insurer, "Закрытый", "secret@example.org", private=True)
    inactive = contact(insurer, "Старый", "old@example.org")
    inactive.channels.update(status="review")
    for value, fields in (
        ("PERSON@example.org", {}),
        ("hidden@example.org", {"private": True}),
        ("pending@example.org", {"status": "review"}),
        ("archived@example.org", {"status": "archived"}),
        ("bad-address", {}),
    ):
        Channel.objects.create(
            contact=person, kind="email", value=value, **{"status": "active", **fields}
        )
    Channel.objects.create(
        contact=person, kind="phone", value="+7 000 123-45-67", status="active"
    )
    Channel.objects.create(
        contact=common, kind="email", value="extra@example.org", status="active"
    )
    for editor in [False, True]:
        if editor:
            grant(reader)
        page = client.get(URL, {"insurer": insurer.pk})
        parsed = ContactList(page)
        assert list(parsed.rows)[0] == str(common.pk)
        assert parsed.copy == {
            str(common.pk): ["common@example.org", "extra@example.org"],
            str(person.pk): ["person@example.org"],
        }
        assert parsed.choices == {str(common.pk)}
        assert (str(secret.pk) in parsed.rows) == editor
        assert (str(inactive.pk) in parsed.rows) == editor
        assert "hidden@example.org" not in page.content.decode()
        assert not Route.objects.exists()


def test_live_branch_mailbox_and_manager_do_not_collapse_search(
    client, reader, settings
):
    branch = Branch.objects.create(branch_name="Тула")
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {branch.pk: ["central@example.org"]}
    manager = LeasingManager.objects.create(
        name="Алла", branch=branch, email="manager@example.org"
    )
    other = contact(None, "Другой", "other@example.org")
    other.branches.add(branch)
    response = client.post(URL, {"q": "Тула"}, follow=True)
    parsed = ContactList(response)
    assert list(parsed.rows)[0] == f"b{branch.pk}"
    assert parsed.copy[f"m{manager.pk}"] == ["manager@example.org"]
    assert parsed.copy[f"b{branch.pk}"] == ["central@example.org"]
    assert len(parsed.rows) == 3
    opened = client.get(URL + parsed.rows[f"m{manager.pk}"])
    assert ContactList(opened).active == "all"
    assert len(opened.context["results"]) == 3


def test_direction_never_narrows_cross_company_search(client, reader):
    company = Insurer.objects.create(insurer_name="Ингосстрах")
    kasko = contact(company, "Отдел КАСКО", "k@example.org", directions=["kasko"])
    contact(company, "Отдел имущества", "e@example.org", directions=["equipment"])
    contact(None, "Отдел бухгалтерии", "other@example.org")
    scoped = client.post(
        URL, {"q": "Отдел", "insurer": company.pk, "direction": "kasko"}, follow=True
    )
    selection = ContactList(scoped)
    assert list(selection.rows) == [str(kasko.pk)]
    assert selection.fields["direction"] == ("input", "kasko")
    reset = client.get(selection.organizations["all"])
    assert (
        len(reset.context["results"]) == 3 and "direction" not in reset.wsgi_request.GET
    )
    opened = client.get(URL + ContactList(reset).rows[str(kasko.pk)])
    assert len(opened.context["results"]) == 3
    assert opened.context["selected"]["direction_label"] == "КАСКО"
