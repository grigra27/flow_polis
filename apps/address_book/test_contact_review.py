"""The one-time reconciliation has ended. Legacy links never mutate the book."""
import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from .models import Channel, Contact, Route, SourceRecord
from .services import options
from .test_book import URL, grant, sample
from .test_editor_minimum import NEW
from .test_editor_profile import post_data
from .views import snapshot, token

pytestmark = pytest.mark.django_db


def editor(card):
    return reverse("address_book:editor", args=[card.pk])


def test_old_links_and_cached_decisions(client, sample):
    user, *_, card = sample
    grant(user)
    source = SourceRecord.objects.create(
        key="import:old",
        source="yonote",
        contact=card,
        raw={"text": "private-note"},
        flags=["Все территории без уточнения"],
    )
    before = snapshot(card)
    data = dict(
        post_data(client.get(editor(card))),
        name="Подмена",
        status="accepted",
        action="confirm",
        rows=[source.pk],
        group="all",
        page=1,
    )
    for link in (
        "?tab=review",
        "?tab=review&queue=yonote&group=all",
        f"?tab=review&source={source.pk}",
        f"?tab=review&contact={card.pk}",
        f"review/contact/{card.pk}/",
        f"review/{source.pk}/",
        "review/group/",
        f"contact/{card.pk}/?review=1",
        f"new/?source={source.pk}",
    ):
        page = client.get(URL + link, follow=True)
        assert page.status_code == 200 and page.redirect_chain == [(URL, 302)]
        assert "private-note" not in page.content.decode()
        assert client.post(URL + link, data).status_code == 410
    data["signature"] = token(["contact-editor-v3", user.pk, before])
    assert client.post(editor(card), data).status_code == 409
    card.refresh_from_db()
    assert snapshot(card) == before and not Route.objects.exists()
    assert SourceRecord.objects.get().status == "review"


@pytest.mark.parametrize("manage", [True, False])
def test_no_review_or_restoration_in_book(client, sample, manage):
    user, *_, card = sample
    card.verified_at = timezone.now()
    card.save()
    pages = [
        URL,
        URL + f"?contact={card.pk}",
        URL + "?tab=help",
        URL + "?tab=route",
        URL + f"?tab=route&for_contact={card.pk}",
    ]
    if manage:
        grant(user)
        pages.extend([editor(card), NEW])
    for url in pages:
        response = client.get(url)
        assert response.status_code == 200
        html = (
            response.content.decode()
            .split('class="ecosystem-page ins-root book"', 1)[1]
            .lower()
        )
        for old in (
            "на проверке",
            "проверен",
            "подтвердить контакт",
            "уточнить позже",
            "удалённые",
            "?tab=review",
            "/review/",
            "/removed/",
            'name="status"',
            '-status"',
            'value="review"',
            "статус контакта",
        ):
            assert old not in html
        assert "цифровые сотрудники" not in html and "билли" not in html


@pytest.mark.parametrize("status", ["archived", "review"])
def test_unavailable_import_rows_stay_unchanged(client, sample, status):
    user, insurer, branch, *_, card = sample
    grant(user)
    other = Contact.objects.create(
        name="Служебная запись", source="yonote", insurer=insurer, status=status
    )
    Channel.objects.create(
        contact=other, kind="email", value="other@example.org", status="active"
    )
    for private in (True, False):
        Channel.objects.create(
            contact=card,
            source="yonote",
            kind="email",
            value=f"import{private}@example.org",
            private=private,
            status=status,
        )
    old = list(card.channels.filter(source="yonote").order_by("pk").values())
    assert client.get(editor(other)).status_code == 404
    assert client.get(URL, {"contact": other.pk}).status_code == 404
    assert client.get(URL, {"tab": "route", "for_contact": other.pk}).status_code == 404
    assert client.get(URL, {"tab": "route", "contact": other.pk}).status_code == 404
    for url in (URL + f"?contact={card.pk}", editor(card)):
        html = client.get(url).content.decode()
        assert other.name not in html
        assert all(ch["value"] not in html for ch in old)
    data = post_data(client.get(editor(card)))
    assert data["channels-INITIAL_FORMS"] == 3
    assert (
        client.post(
            editor(card), dict(data, **{"channels-0-id": old[0]["id"]})
        ).status_code
        == 409
    )
    assert (
        client.post(editor(card), dict(data, note="Изменённый комментарий")).status_code
        == 302
    )
    pool = options("request", insurer.pk, branch.pk)
    assert all(f"channel:{ch['id']}" not in pool for ch in old)
    assert list(card.channels.filter(source="yonote").order_by("pk").values()) == old
    assert not Route.objects.exists()


def test_save_and_private_access(client, sample):
    user, insurer, branch, *_ = sample
    grant(user)
    data = post_data(client.get(NEW))
    data.update(
        name="Отдел",
        insurer=str(insurer.pk),
        **{"channels-0-value": "desk@example.org"},
    )
    assert client.post(NEW, data).status_code == 302
    card = Contact.objects.get(name="Отдел")
    channel = card.channels.get()
    key = f"channel:{channel.pk}"
    assert card.status == channel.status == "active"
    assert card.verified_at and channel.verified_at
    assert options("request", insurer.pk, branch.pk)[key]["value"] == channel.value
    data = post_data(client.get(editor(card)))
    assert (
        client.post(editor(card), dict(data, **{"channels-0-archive": "on"}))
        .context["form"]
        .non_field_errors()
    )
    assert (
        client.post(
            editor(card), dict(data, **{"channels-0-value": "updated@example.org"})
        ).status_code
        == 302
    )
    assert (
        options("request", insurer.pk, branch.pk)[key]["value"] == "updated@example.org"
    )
    reader = User.objects.create_user("reader")
    client.force_login(reader)
    assert (
        "updated@example.org" in client.get(URL, {"contact": card.pk}).content.decode()
    )
    client.force_login(user)
    for private in ("channels-0-private", "private"):
        data = post_data(client.get(editor(card)))
        data.pop("channels-0-private", None)
        data[private] = "on"
        assert client.post(editor(card), data).status_code == 302
        assert key not in options("request", insurer.pk, branch.pk)
        client.force_login(reader)
        assert (
            "updated@example.org"
            not in client.get(URL, {"contact": card.pk}).content.decode()
        )
        client.force_login(user)
    assert not Route.objects.exists()


@pytest.mark.parametrize("private", [False, True])
def test_dormant_channels_require_explicit_choice(client, sample, private):
    user, insurer, branch, *_, card = sample
    card.private = private
    card.save()
    card.channels.update(status="review", source="yonote")
    first, second, phone = card.channels.order_by("pk")
    second.private = True
    second.save()
    before = snapshot(card)
    for url in [URL, URL + f"?contact={card.pk}"]:
        html = client.get(url).content.decode()
        assert first.value not in html and second.value not in html
    assert client.get(editor(card)).status_code == 403
    grant(user)
    html = client.get(URL, {"contact": card.pk}).content.decode()
    assert first.value in html and second.value in html and "Не используется" in html
    assert f'data-copy="{first.value}"' not in html
    assert (
        card.name in client.post(URL, {"q": second.value}, follow=True).content.decode()
    )
    rules = client.get(URL, {"tab": "route", "for_contact": card.pk})
    assert not rules.context["contact_rules"]["has_email"]
    assert f"channel:{first.pk}" not in options("request", insurer.pk, branch.pk)
    page = client.get(editor(card))
    assert 'name="channels-0-activate"' in page.content.decode()
    data = post_data(page)
    assert client.post(editor(card), data).status_code == 200
    data["channels-0-value"] = "changed@example.org"
    assert client.post(editor(card), data).status_code == 200
    card.refresh_from_db()
    assert snapshot(card) == before and not card.sources.exists()
    data["channels-0-activate"] = "on"
    assert client.post(editor(card), data).status_code == 302
    card.refresh_from_db()
    first.refresh_from_db()
    assert (
        first.status == "active"
        and first.value == "changed@example.org"
        and card.private == private
    )
    assert (
        card.channels.filter(
            pk__in=[second.pk, phone.pk], status="review", version=1
        ).count()
        == 2
    )
    assert second.value not in client.get(editor(card)).content.decode()
    assert (f"channel:{first.pk}" in options("request", insurer.pk, branch.pk)) == (
        not private
    )
    assert not Route.objects.exists()
