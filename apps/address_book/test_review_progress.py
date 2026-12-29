import pytest
from django.contrib.auth.models import User
from django.urls import reverse

from apps.insurers.models import Insurer, Branch
from .models import Channel, Contact
from .review_progress import Counts
from .test_book import grant

pytestmark = pytest.mark.django_db
URL = "/address-book/?tab=review"


@pytest.fixture
def reviewer(client):
    user = User.objects.create_user("reviewer")
    grant(user)
    client.force_login(user)


def test_empty_finished_and_archived(client, reviewer):
    c = Contact.objects.create(status="archived")
    empty = client.get(URL)
    assert empty.context["progress_total"] == Counts()
    assert "Нет карточек для проверки" in empty.content.decode()
    assert "Проверка завершена" not in empty.content.decode()
    c.status = "active"
    c.save()
    page = client.get(URL)
    assert "Проверка завершена" in page.content.decode()
    assert page.context["progress_total"] == Counts(active=1)


def test_groups_and_filters(client, reviewer):
    first = Insurer.objects.create(insurer_name="Первая")
    second = Insurer.objects.create(insurer_name="Вторая")
    Contact.objects.create(status="active", insurer=first, private=True)
    Contact.objects.create(status="active", insurer=second)
    Contact.objects.create(status="archived", insurer=second)
    c = Contact.objects.create(insurer=first, private=True)
    c.branches.set([Branch.objects.create(branch_name=n) for n in ["А", "Б"]])
    a = Contact.objects.create(status="active")
    for private, item in [(False, a), (False, a), (True, c)]:
        Channel.objects.create(
            contact=item,
            kind="email",
            value="test@alliance-leasing.ru",
            private=private,
        )
    other = Contact.objects.create()
    Channel.objects.create(
        contact=other, kind="email", value="desk@alliance-leasing.ru", private=True
    )
    page = client.get(URL + f"&filter=quick&insurer={second.pk}")
    assert page.context["total"] == 0
    assert page.context["progress_total"] == Counts(active=3, pending=2, private=2)
    assert page.context["progress_rows"] == [
        (second.pk, "Вторая", Counts(active=1)),
        (first.pk, "Первая", Counts(active=1, pending=1, private=2)),
        ("alliance", "Альянс Лизинг", Counts(active=1)),
        ("unassigned", "Без страховщика", Counts(pending=1)),
    ]
    html = page.content.decode()
    assert f'href="/address-book/?tab=review&amp;insurer={first.pk}"' in html
    assert "✓ Проверено" in html
    assert client.get(URL + "&review_org=unassigned").context["card"] == other
    assert client.get(URL + f"&review_org={first.pk}").context["card"] == c


def test_later_and_confirm_preserve_group(client, reviewer):
    c = Contact.objects.create(name="Тест", organization="Альянс Лизинг")
    Channel.objects.create(contact=c, kind="email", value="desk@example.org")
    Contact.objects.create()
    url = URL + "&review_org=alliance"
    page = client.get(url)
    assert page.context["card"] == c and page.context["total"] == 1
    for action in ("later", "confirm"):
        page = client.post(
            reverse("address_book:review_contact", args=[c.pk])
            + "?review_org=alliance",
            dict(action=action, signature=page.context["review_signature"]),
            follow=True,
        )
        assert page.context["review_scope"] == "alliance"
        if action == "later":
            assert page.context["progress_total"] == Counts(pending=2, later=1)
            assert "Отложено 1" in page.content.decode()
    assert page.context["progress_total"] == Counts(active=1, pending=1)
    assert page.context["total"] == 0


def test_employee_has_no_review_counts(client):
    client.force_login(User.objects.create_user("ordinary"))
    Contact.objects.create(private=True)
    assert client.get(URL + "&review_org=unassigned").status_code == 403
    assert "progress_total" not in client.get("/address-book/").context
