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
    source_page = client.get(book, {"contact": f"i{company.pk}"})
    assert "Удалить" not in source_page.content.decode()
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
        assert page.context["company_counts"] == [(a, 1), (b, 1)]
        assert page.context["other_count"] == 1
        assert page.context["selected"]["record"] == c
        html = page.content.decode()
        assert "logos/demo.png" in html and "insurer-logo-placeholder" in html
        assert "Закрытый" not in html and "team@example.org" not in html
        assert client.get(book, {"contact": c.pk}).context["active_company"] == a.pk
        assert (
            client.get(book, {"unassigned": 1}).context["selected"]["record"] == outside
        )
        assert (
            client.get(book, {"insurer": b.pk}).context["selected"]["key"] == f"i{b.pk}"
        )
    assert all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries)
