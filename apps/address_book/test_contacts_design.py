"""Полный выбор строки, возврат, права и несколько каналов одного контакта."""
from html.parser import HTMLParser

import pytest
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from apps.insurers.models import Branch, Insurer

from .models import Channel, Contact, SourceRecord

pytestmark = pytest.mark.django_db


class Profile(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.rows = []
        self.copies = []
        self.forms = []
        self.form = None
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and "contacts-row" in attrs.get("class", "").split():
            self.rows.append(attrs)
        if tag == "button" and "data-copy" in attrs:
            self.copies.append(attrs["data-copy"])
        if tag == "form":
            assert self.form is None
            self.form = attrs
            self.forms.append(attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None


@pytest.mark.parametrize("manage", [True, False])
def test_contacts_second_page_and_roles(client, manage):
    user = User.objects.create_user("tester", is_staff=manage)
    if manage:
        user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="policies",
                codename__in=["add_policy", "add_paymentschedule"],
            )
        )
    client.force_login(user)
    company = Insurer.objects.create(insurer_name="Учебная компания")
    branch = Branch.objects.create(branch_name="Первый филиал")
    other = Branch.objects.create(branch_name="Второй филиал")
    for n in range(20):
        record = Contact.objects.create(
            name=f"Отдел {n:02d} по сопровождению договоров страхования",
            position="Координатор",
            insurer=company,
            status="review",
        )
        record.branches.add(branch, other)
        if n < 19:
            Channel.objects.create(
                contact=record, kind="email", value=f"desk{n}@example.org"
            )
    Channel.objects.create(
        contact=record, kind="phone", value="+7 495 000-00-00", extension="314"
    )
    Channel.objects.create(contact=record, kind="phone", value="+7 999 000-00-00")
    Channel.objects.create(contact=record, kind="email", value="desk@example.org")
    Channel.objects.create(
        contact=record, kind="email", value="private@example.org", private=True
    )
    SourceRecord.objects.create(
        key="card:test", source="yonote", contact=record, raw={"text": "secret-test"}
    )
    book = reverse("address_book:index")
    search = client.post(
        book,
        {
            "q": "сопровождению",
            "insurer": company.pk,
            "branch": branch.pk,
            "kind": "person",
        },
    )
    assert search.status_code == 302 and "q=" not in search.url
    response = client.get(search.url + f"&page=2&contact={record.pk}")
    html = response.content.decode()
    profile = Profile(response)
    assert len(profile.rows) == 20
    assert [r.get("aria-current") for r in profile.rows] == [None] * 19 + ["true"]
    assert all(
        "page=" not in r["href"]
        and "search=" in r["href"]
        and f"insurer={company.pk}" in r["href"]
        for r in profile.rows
    )
    opened = client.get(book + profile.rows[0]["href"])
    assert len(opened.context["results"]) == 20
    assert Profile(opened).rows[0]["aria-current"] == "true"
    assert (
        record.name in html and other.branch_name in html and "secret-test" not in html
    )
    assert 'href="tel:+74950000000;ext=314"' in html
    assert "+7 495 000-00-00 доб. 314" in profile.copies
    assert len(profile.copies) == (4 if manage else 3)
    assert any(
        f.get("role") == "search" and f.get("method") == "post" for f in profile.forms
    )
    for text in [
        "private@example.org",
        "Исправить",
        "Удалить",
        "Удалённые",
        "Источники и история",
        "Подтвердить контакт",
    ]:
        assert (text in html) == manage
    header = html.split('id="profile"')[1].split("</header>")[0]
    assert header.count("Правила переписки") == 1
    assert header.index("Правила переписки") < header.index("<h2")
    assert "К списку" not in header and "На проверке" not in header
    if manage:
        assert (
            header.index("Правила переписки")
            < header.index("Исправить")
            < header.index("Удалить")
            < header.index("<h2")
        )
    source_page = client.get(book, {"contact": f"i{company.pk}"})
    assert source_page.status_code == 404
    assert "contacts.js" not in client.get(book, {"tab": "help"}).content.decode()


def test_company_navigation_and_visible_counts(client):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    client.force_login(User.objects.create_user("reader"))
    a = Insurer.objects.create(insurer_name="Альфа", logo="logos/demo.png")
    b = Insurer.objects.create(insurer_name="Бета", email_primary="team@example.org")
    c = Contact.objects.create(insurer=a, name="Открытый")
    Contact.objects.create(insurer=a, name="Закрытый", private=True)
    outside = Contact.objects.create(name="Отдельный")
    Channel.objects.create(contact=c, kind="email", value="a@example.org")
    Channel.objects.create(contact=outside, kind="phone", value="000")
    book = reverse("address_book:index")
    with CaptureQueriesContext(connection) as queries:
        page = client.get(book, {"insurer": a.pk})
        assert page.context["company_counts"] == [(a, 1), (b, 0)]
        assert page.context["other_count"] == 1
        assert page.context["selected"]["record"] == c
        html = page.content.decode()
        assert "logos/demo.png" in html and "insurer-logo-placeholder" in html
        assert "Закрытый" not in html and "team@example.org" not in html
        assert client.get(book, {"contact": c.pk}).context["active_company"] == a.pk
        assert (
            client.get(book, {"unassigned": 1}).context["selected"]["record"] == outside
        )
        empty = client.get(book, {"insurer": b.pk})
        assert empty.context["selected"] is None
        assert reverse("insurers:detail", args=[b.pk]) in empty.content.decode()
    assert all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries)


def test_alliance_scope_visibility_and_links(client, settings):
    from apps.insurers.models import LeasingManager
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    client.force_login(User.objects.create_user("viewer"))
    book = reverse("address_book:index")
    i = Insurer.objects.create(insurer_name="Страховая")
    b = Branch.objects.create(branch_name="Филиал")
    empty = Branch.objects.create(branch_name="Нет каналов")
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {b.pk: ["demo@ALLIANCE-LEASING.RU"]}
    LeasingManager.objects.create(branch=empty, name="Пустой менеджер")
    m = LeasingManager.objects.create(
        branch=b, name="Менеджер", email="demo2@alliance-leasing.ru"
    )
    c = Contact.objects.create(name="Координатор", insurer=i)
    Channel.objects.create(contact=c, kind="email", value=" demo3@Alliance-Leasing.Ru ")
    domain = Contact.objects.create(name="Координатор Альянса")
    Channel.objects.create(
        contact=domain, kind="email", value=" public@Alliance-Leasing.Ru "
    )
    hidden = Contact.objects.create(name="Сотрудник")
    Channel.objects.create(
        contact=hidden, kind="email", value="secret@alliance-leasing.ru", private=True
    )
    Channel.objects.create(contact=hidden, kind="phone", value="000")
    for n, value in enumerate(
        [
            "  ",
            "p@sub.alliance-leasing.ru",
            "a@alliance-leasing.ru.example",
            "b@notalliance-leasing.ru",
        ]
    ):
        x = Contact.objects.create(name=f"Прочие {n}")
        Channel.objects.create(contact=x, kind="email", value=value)
    with CaptureQueriesContext(connection) as queries:
        page = client.get(book, {"alliance": 1})
        assert page.context["company_counts"] == [(i, 1)]
        assert page.context["alliance_count"] == 3
        assert page.context["other_count"] == 4
        assert {r["key"] for r in page.context["results"]} == {
            f"b{b.pk}",
            f"m{m.pk}",
            str(domain.pk),
        }
        assert "images/alliance-logo.png" in page.content.decode()
        for link in Profile(page).rows:
            opened = client.get(book + link["href"])
            assert opened.context["alliance_active"]
            assert opened.context["selected"]["channels"]
        old = client.get(book, {"contact": c.pk, "insurer": i.pk})
        assert (
            not old.context["alliance_active"]
            and old.context["selected"]["insurer"] == i
        )
        other = client.get(book, {"unassigned": 1})
        assert len(other.context["results"]) == 4
        assert all(
            r["channels"] and r["key"] != f"b{empty.pk}"
            for r in other.context["results"]
        )
        for text in ("secret@", "Пустой менеджер", "Прочие 0"):
            assert text not in other.content.decode()
    assert all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries)
    result = client.post(book, {"insurer": "alliance", "q": "Координатор"}, follow=True)
    assert result.context["alliance_active"] and result.context["alliance_count"] == 1
    assert result.context["selected"]["record"] == domain


def test_manager_header_search_and_return(client):
    from urllib.parse import quote
    from django.utils.html import escape
    from apps.insurers.models import LeasingManager

    client.force_login(User.objects.create_user("manager-reader"))
    branch = Branch.objects.create(branch_name="Учебный филиал")
    manager = LeasingManager.objects.create(
        name="Менеджер", branch=branch, email="training@ALLIANCE-LEASING.RU"
    )
    linked = Contact.objects.create(name="Координатор", manager=manager)
    Channel.objects.create(contact=linked, kind="phone", value="000")
    book = reverse("address_book:index")
    search = client.post(book, {"q": "Альянс Лизинг", "insurer": "alliance"})
    url = search.url + f"&contact=m{manager.pk}"
    page = client.get(url)
    assert page.context["selected"]["manager"] == manager
    html = page.content.decode()
    assert "Alliance Leasing" not in html and "images/alliance-logo.png" in html
    assert html.count("Альянс Лизинг") >= 2
    profile = html.split('id="profile"')[1].split("</article>")[0]
    assert "Менеджер лизинга" in profile
    assert f'href="{book}?tab=route&amp;for_contact=m{manager.pk}"' in profile
    for text in ("Из Flow", "К списку", "Исправить", "Удалить"):
        assert text not in profile
    detail = reverse("insurers:manager_detail", args=[manager.pk])
    target = detail + "?book=" + quote(url, safe="")
    assert profile.count("Карточка менеджера") == 1
    assert f'href="{target}">Карточка менеджера</a>' in profile
    assert f'href="{escape(url)}"' in client.get(target).content.decode()
    regular = (
        client.get(book, {"contact": linked.pk})
        .content.decode()
        .split('id="profile"')[1]
    )
    assert "К списку" not in regular
    assert f'href="{book}?tab=route&amp;for_contact={linked.pk}"' in regular
    assert detail in regular


def test_real_email_survives_removal_of_insurer_shortcuts(client):
    from .test_book import grant

    book = reverse("address_book:index")
    user = User.objects.create_user("employee")
    client.force_login(user)
    company = Insurer.objects.create(
        insurer_name="Север",
        email_primary="duplicate@example.org",
        email_secondary="onlyinsurer@example.org",
    )
    contact = Contact.objects.create(insurer=company, name="Реальный контакт")
    Channel.objects.create(contact=contact, kind="email", value=company.email_primary)
    for staff in (False, True):
        if staff:
            grant(user)
        page = client.get(book, {"insurer": company.pk})
        assert page.context["company_counts"] == [(company, 1)]
        assert [r["record"] for r in page.context["results"]] == [contact]
        assert 'value="insurer"' not in page.content.decode()
        assert client.get(book, {"contact": f"i{company.pk}"}).status_code == 404
        assert client.get(book, {"kind": "insurer"}).context["results"] == []
        assert not client.post(
            book, {"q": company.email_secondary}, follow=True
        ).context["results"]
        assert (
            client.post(book, {"q": company.email_primary}, follow=True).context[
                "selected"
            ]["record"]
            == contact
        )
    company.refresh_from_db()
    assert company.email_secondary == "onlyinsurer@example.org"


def test_all_branches_and_organization_in_both_views(client):
    from .test_book import grant

    book = reverse("address_book:index")
    user = User.objects.create_user("editor")
    grant(user)
    client.force_login(user)
    company = Insurer.objects.create(insurer_name="Учебный страховщик")
    a = Branch.objects.create(branch_name="Москва")
    b = Branch.objects.create(branch_name="Челябинск")
    shared = Contact.objects.create(
        name="Общий контакт",
        insurer=company,
        territories=["Москва", " ALL "],
        position="Инженер",
        department="Инженер",
        roles=["ИНЖЕНЕР"],
        workplace="Старое место",
        organization="Старый офис",
    )
    shared.branches.add(a)
    local = Contact.objects.create(
        name="Местный",
        insurer=company,
        branch=b,
        territories=["Неразобранный город"],
        flags=["Территория без однозначного филиала"],
    )
    local.branches.add(a)
    for card in (shared, local):
        Channel.objects.create(
            contact=card, kind="email", value=f"demo{card.pk}@alliance-leasing.ru"
        )
    for branch in (a, b, Branch.objects.create(branch_name="Новый")):
        params = {"insurer": company.pk, "branch": branch.pk, "contact": shared.pk}
        page = client.get(book, params)
        expected = 2 if branch == a else 1
        assert page.context["company_counts"] == [(company, expected)]
        profile = page.content.decode().split('id="profile"')[1].split("</article>")[0]
        assert "Все филиалы" in profile and profile.count("Инженер") == 1
        assert company.insurer_name in profile and "Альянс Лизинг" not in profile
        review = client.get(book, dict(params, tab="review"))
        assert review.context["total"] == expected
        current = (
            review.content.decode()
            .split('class="mgr-section rv-current"')[1]
            .split("</section>")[0]
        )
        assert "Все филиалы" in current and current.count("Инженер") == 1
        for text in (
            "Работает в",
            "Старое место",
            "Старый офис",
            "Территории",
            "Другая организация",
            "Неразобранный город",
        ):
            assert text not in profile and text not in current
    assert (
        client.post(book, {"q": "Старое место"}, follow=True).context["selected"][
            "record"
        ]
        == shared
    )
    page = client.get(book, {"tab": "review", "contact": local.pk})
    assert page.context["areas"] == [a]
    assert "не удалось точно определить филиал" in page.content.decode()
    assert local.territories == ["Неразобранный город"]


def test_visibility_explanations_do_not_change_access(client):
    from .test_book import grant

    book = reverse("address_book:index")
    user = User.objects.create_user("reviewer")
    client.force_login(user)
    public = Contact.objects.create(name="Открытый")
    Channel.objects.create(contact=public, kind="phone", value="000")
    secret = Channel.objects.create(
        contact=public, kind="email", value="secret@alliance-leasing.ru", private=True
    )
    manual = Contact.objects.create(name="Редактор", private=True)
    imported = Contact.objects.create(
        name="Импорт", private=True, source="yonote", flags=["Конфликт организаций"]
    )
    for card in (manual, imported):
        Channel.objects.create(
            contact=card, kind="email", value=f"secret{card.pk}@example.org"
        )
    reader = client.get(book)
    assert reader.context["other_count"] == 1 and not reader.context["alliance_count"]
    assert secret.value not in reader.content.decode()
    assert client.get(book, {"contact": imported.pk}).status_code == 404
    grant(user)
    for tab in ("contacts", "review"):
        for record, reason in (
            (manual, "вручную ограничен доступ"),
            (imported, "В источниках разные организации"),
            (public, secret.value),
        ):
            page = client.get(book, {"tab": tab, "contact": record.pk})
            assert (
                "Видят только редакторы" in page.content.decode()
                and reason in page.content.decode()
            )
    assert not client.get(book).context["alliance_count"]
    public.flags = ["Проверить почту"]
    public.save()
    secret.source = "yonote"
    secret.value = "invalid"
    secret.save()
    for tab in ("contacts", "review"):
        page = client.get(book, {"tab": tab, "contact": public.pk})
        assert "не удалось проверить формат адреса" in page.content.decode()
    assert Contact.objects.filter(private=True).count() == 2
    assert Channel.objects.filter(private=True).count() == 1
    help_html = client.get(book, {"tab": "help"}).content.decode()
    assert "Видят только редакторы" in help_html and "Должность и функции" in help_html


def test_branch_mailbox_in_manager_filter(client, monkeypatch):
    from apps.insurers.models import LeasingManager

    client.force_login(User.objects.create_user("reader"))
    branch = Branch.objects.create(branch_name="Архангельск")
    manager = LeasingManager.objects.create(
        name="Менеджер", branch=branch, email="person@example.org"
    )
    monkeypatch.setattr(
        "apps.address_book.directory.branch_mail",
        lambda pk: ["shared@example.org"] if pk == branch.pk else [],
    )
    book = reverse("address_book:index")
    key = f"b{branch.pk}"
    for kind in ("manager", "branch"):
        page = client.get(book, {"kind": kind, "branch": branch.pk, "contact": key})
        assert set(page.context["kinds"]) == {
            "person",
            "department",
            "mailbox",
            "manager",
        }
        assert {row["key"] for row in page.context["results"]} == {
            key,
            f"m{manager.pk}",
        }
        selected = page.context["selected"]
        assert selected["key"] == key and selected["branch"] == branch
        assert selected["manager"] is None and selected["record"] is None
        assert selected["kind"] == "manager" and selected["alliance"]
        profile = page.content.decode().split('id="profile"')[1].split("</article>")[0]
        assert "Общий ящик филиала" in profile and "shared@example.org" in profile
        assert "Менеджер лизинга" in profile and "Карточка менеджера" not in profile
        assert f'href="{book}?tab=route&amp;for_contact={key}"' in profile
        assert profile.count("Правила переписки") == 1
    assert LeasingManager.objects.count() == 1


@pytest.mark.parametrize("state, count", [("review", 0), ("active", 2)])
def test_review_label_only_for_different_channel_status(client, state, count):
    client.force_login(User.objects.create_user("reader"))
    card = Contact.objects.create(name="Отдел", status=state)
    for kind, value in [("email", "team@example.org"), ("phone", "000")]:
        Channel.objects.create(contact=card, kind=kind, value=value, status="review")
    page = client.get(reverse("address_book:index"), {"contact": card.pk})
    html = page.content.decode()
    channels = html.split('class="contacts-channels"')[1].split('id="copied"')[0]
    assert "team@example.org" in channels and "000" in channels
    assert channels.count("На проверке") == count
    assert "На проверке" in html.split('id="profile"')[0]
