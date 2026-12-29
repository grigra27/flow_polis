"""The address book follows the policy creation role, independently of app grants."""
import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission, User

from .models import Contact, Channel, SourceRecord, Route
from .views import permissions

pytestmark = pytest.mark.django_db
BOOK = "/address-book/"


@pytest.mark.parametrize(
    "staff,policy,payment",
    [
        (False, True, True),
        (True, False, True),
        (True, True, False),
        (True, False, False),
    ],
)
def test_readers_with_legacy_grants(client, staff, policy, payment):
    user = User.objects.create_user("reader", is_staff=staff)
    user.user_permissions.add(
        *Permission.objects.filter(content_type__app_label="address_book")
    )
    for grant, code in ((policy, "add_policy"), (payment, "add_paymentschedule")):
        if grant:
            user.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label="policies", codename=code
                )
            )
    assert not any(permissions(user).values())
    assert not any(
        model in admin.site._registry
        for model in (Contact, Channel, SourceRecord, Route)
    )
    hidden = Contact.objects.create(
        private=True, name="Только администратор", status="active"
    )
    card = Contact.objects.create(name="Отдел", status="active")
    Channel.objects.create(
        contact=card,
        private=True,
        kind="email",
        value="closed@example.test",
        status="active",
    )
    source = SourceRecord.objects.create(
        key="source:sensitive",
        source="yonote",
        contact=hidden,
        raw={"text": "private-note"},
    )
    client.force_login(user)
    for query in (
        {},
        {"tab": "route"},
        {"tab": "help"},
        {"contact": card.pk},
        {"contact": hidden.pk},
    ):
        response = client.get(BOOK, query)
        if query == {"contact": hidden.pk} and response.status_code == 404:
            continue
        assert response.status_code == 200
        assert not response.context["edit"]
        html = response.content.decode()
        for value in (
            hidden.name,
            "closed@example.test",
            "private-note",
            "Предложить правку",
            "?tab=review",
        ):
            assert value not in html
    assert client.get(BOOK, {"tab": "route", "contact": hidden.pk}).status_code == 404
    for url in (
        "?tab=review",
        "?tab=review&queue=yonote&group=all",
        f"?source={source.pk}",
        f"?tab=review&contact={hidden.pk}",
        f"?tab=review&source={source.pk}",
    ):
        assert client.get(BOOK + url).url == BOOK
    for url in ("new/", f"contact/{hidden.pk}/"):
        assert client.get(BOOK + url).status_code == 403
    for url in (
        "?tab=route",
        "new/",
        f"contact/{hidden.pk}/",
        f"review/{source.pk}/",
        "review/group/",
        f"review/contact/{card.pk}/",
    ):
        assert (
            client.post(
                BOOK + url,
                {
                    "status": "accepted",
                    "action": "active",
                    "name": "changed",
                    "rows": [source.pk],
                },
            ).status_code
            == 403
        )
    assert (
        client.post(
            BOOK + "propose/", {"key": str(card.pk), "text": "change"}
        ).status_code
        == 404
    )
    assert client.post(BOOK + "?tab=help").status_code == 405
    assert not Route.objects.exists() and SourceRecord.objects.count() == 1
    assert (
        SourceRecord.objects.get().status == "review" and Contact.objects.count() == 2
    )
    hidden.refresh_from_db()
    assert hidden.private and hidden.name == "Только администратор"


def test_inactive_and_non_staff_superuser():
    for user in (
        User(is_active=False, is_staff=True, is_superuser=True),
        User(is_active=True, is_staff=False, is_superuser=True),
    ):
        assert not any(permissions(user).values())
