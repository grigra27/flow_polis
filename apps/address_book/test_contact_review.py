from unittest.mock import patch
import pytest
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from .models import Channel, Contact, SourceRecord, Route
from apps.insurers.models import Insurer

pytestmark = pytest.mark.django_db
BOOK = "/address-book/"
REVIEW = BOOK + "?tab=review"


@pytest.fixture
def reviewer(client):
    user = User.objects.create_user("reviewer", is_staff=True)
    from .test_book import grant

    grant(user)
    client.force_login(user)
    return user


@pytest.fixture
def card(reviewer):
    insurer = Insurer.objects.create(insurer_name="Учебный страховщик")
    c = Contact.objects.create(
        name="Отдел сопровождения",
        insurer=insurer,
        position="Специалист",
        topics="Счета",
    )
    Channel.objects.create(contact=c, kind="email", value="desk@example.org")
    Channel.objects.create(
        contact=c, kind="phone", value="+7 (495) 000-00-00", extension="123"
    )
    return c


def decision(c):
    return reverse("address_book:review_contact", args=[c.pk])


def submit(client, c, action="confirm", **extra):
    return dict(
        signature=client.get(REVIEW, {"tab": "review", "contact": c.pk}).context[
            "review_signature"
        ],
        action=action,
        **extra,
    )


def test_queue_confirmation_and_next(client, card, reviewer):
    other = Contact.objects.create(name="Пример", insurer=card.insurer)
    for n, status in enumerate(("review", "clarify", "archived")):
        SourceRecord.objects.create(
            contact=card,
            source="yonote",
            key=f"src{n}",
            status=status,
            raw={"note": "secret-test"},
        )
    history = SourceRecord.objects.create(contact=card, source="history", key="other")
    page = client.get(REVIEW + f"&contact={card.pk}")
    text = page.content.decode()
    assert all(
        x in text
        for x in ["Специалист", "доб. 123", "desk@example.org", "Подтвердить контакт"]
    )
    assert "secret-test" not in text and "Билли" not in text
    assert page.context["total"] == 2 and page.context["following"].pk == other.pk
    data = dict(
        signature=page.context["review_signature"],
        action="confirm",
        next=other.pk,
        checked="yes",
    )
    result = client.post(decision(card), data, follow=True)
    assert result.context["card"] == other and result.context["total"] == 1
    card.refresh_from_db()
    assert card.status == "active" and card.verified_at and card.version == 2
    assert (
        card.channels.filter(
            status="active", verified_at=card.verified_at, version=2
        ).count()
        == 2
    )
    assert card.sources.filter(source="yonote", status="accepted").count() == 2
    assert card.sources.filter(status="archived").count() == 1
    history.refresh_from_db()
    assert history.status == "review" and not Route.objects.exists()
    audit = card.sources.get(source="audit")
    assert audit.data["actor"] == reviewer.pk and len(audit.raw["sources"]) == 2
    assert client.post(decision(card), data).status_code == 409
    text = client.get(BOOK, {"contact": card.pk}).content.decode()
    assert f"?tab=route&amp;contact={card.pk}&amp;insurer={card.insurer_id}" in text
    assert "Назначить получателем" in text


def test_list_and_manual_review(client, card):
    for kind, value, private, status in [
        ("email", "wrong", False, "review"),
        ("phone", "123", False, "review"),
        ("email", "closed@example.org", True, "review"),
        ("email", "old@example.org", False, "archived"),
    ]:
        Channel.objects.create(
            contact=card, kind=kind, value=value, private=private, status=status
        )
    page = client.get(BOOK, {"contact": card.pk})
    text = page.content.decode()
    assert "Подтвердить контакт" in text and "Предложить правку" not in text
    data = dict(
        signature=page.context["review_signature"], origin="contacts", action="confirm"
    )
    assert client.post(decision(card), data).status_code == 400
    assert (
        client.post(decision(card), dict(data, checked="yes")).url
        == BOOK + f"?contact={card.pk}"
    )
    assert card.channels.filter(status="active").count() == 2
    assert card.channels.filter(private=True, status="review").exists()
    assert card.channels.filter(status="archived").count() == 1


def test_later_editor_and_filters(client, card):
    card.flags = ["Проверить работу со счетами или взносами"]
    card.save()
    assert client.get(REVIEW + "&filter=invoices").context["total"] == 1
    assert client.get(REVIEW + "&filter=later").context["total"] == 0
    data = submit(client, card, action="later")
    assert client.post(decision(card), data).status_code == 302
    assert client.post(decision(card), data).status_code == 409
    assert client.get(REVIEW + "&filter=later").context["card"] == card
    editor = reverse("address_book:editor", args=[card.pk]) + "?review=1&filter=later"
    assert (
        client.get(editor).context["review_url"]
        == REVIEW + f"&filter=later&contact={card.pk}"
    )
    card.refresh_from_db()
    assert card.status == "review" and not card.verified_at


def test_stale_atomic_and_private(client, card):
    data = submit(client, card)
    SourceRecord.objects.create(contact=card, key="new", source="yonote")
    assert client.post(decision(card), data).status_code == 409
    data = submit(client, card)
    with patch("apps.address_book.views.audit", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            client.post(decision(card), data)
    card.refresh_from_db()
    assert (
        card.status == "review" and card.channels.filter(status="review").count() == 2
    )
    assert card.sources.get().status == "review"
    card.private = True
    card.save()
    assert client.post(decision(card), data).status_code == 409
    assert (
        client.post(decision(card), submit(client, card, checked="yes")).status_code
        == 400
    )
    assert client.get(REVIEW + "&filter=attention").context["card"] == card


def test_forbidden(client, card):
    data = submit(client, card)
    user = User.objects.create_user("reader")
    client.force_login(user)
    assert client.get(REVIEW).status_code == 403
    assert (
        "Подтвердить контакт"
        not in client.get(BOOK, {"contact": card.pk}).content.decode()
    )
    assert client.post(decision(card), data).status_code == 403
    user.is_staff = True
    user.save()
    user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="policies", codename="add_policy"
        )
    )
    assert client.post(decision(card), data).status_code == 403
    assert not card.sources.exists()


def test_edit_and_return_to_review(client, card):
    editor = reverse("address_book:editor", args=[card.pk]) + "?review=1&filter=all"
    page = client.get(editor)
    data = {
        "signature": page.context["signature"],
        "status": "review",
        "name": card.name,
        "kind": card.kind,
        "position": "Координатор",
        "topics": card.topics,
        "insurer": card.insurer_id,
        "channels-TOTAL_FORMS": "2",
        "channels-INITIAL_FORMS": "2",
    }
    for n, ch in enumerate(card.channels.order_by("pk")):
        for key in ("id", "kind", "value", "extension", "status"):
            data[f"channels-{n}-{key}"] = getattr(ch, key)
    old = submit(client, card)
    result = client.post(editor, data, follow=True)
    assert result.context["card"].position == "Координатор"
    assert result.context["active_filter"] == "all"
    assert client.post(decision(card), old).status_code == 409
    assert client.post(decision(card), submit(client, card)).status_code == 302
    assert not client.get(REVIEW).context["total"]
