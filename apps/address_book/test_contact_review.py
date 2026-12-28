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
    assert "Ранее эту запись отложили для уточнения." in text
    assert 'name="checked"' not in text
    assert page.context["total"] == 2 and page.context["following"].pk == other.pk
    data = dict(
        signature=page.context["review_signature"],
        action="confirm",
        next=other.pk,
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
    assert f'href="{BOOK}?tab=route&amp;for_contact={card.pk}"' in text
    assert "Открыть правила" not in text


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
    assert "Скрытые и некорректные способы связи останутся без изменений." in text
    assert 'name="checked"' not in text
    assert client.post(decision(card), data).url == BOOK + f"?contact={card.pk}"
    assert (
        card.channels.filter(value__in=["wrong", "123"], status="review").count() == 2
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
    assert client.post(decision(card), submit(client, card)).status_code == 400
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
        "note": card.topics,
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


def test_quick_queue_order_navigation_and_later(client, reviewer):
    from .review_contacts import INVOICES

    company = Insurer.objects.create(insurer_name="Образец")

    def add(name, *, bills=False, private=False, warn=False):
        flags = ([INVOICES] if bills else []) + (["Проверить почту"] if warn else [])
        c = Contact.objects.create(
            name=name, insurer=company, private=private, flags=flags
        )
        Channel.objects.create(
            contact=c, kind="email", value=f"sample{c.pk}@example.test"
        )
        return c

    blocked = add("А", bills=True, private=True)
    warning = add("Б", bills=True, warn=True)
    first = add("Я", bills=True)
    first.territories = ["all", "Север <учебный>"]
    first.save()
    other_blocked = add("А", private=True)
    other_warning = add("Б", warn=True)
    second = add("В")
    last = add("Г")
    page = client.get(REVIEW)
    assert list(page.context["nearby"]) == [
        first,
        warning,
        blocked,
        second,
        last,
        other_warning,
        other_blocked,
    ]
    html = page.content.decode()
    assert (
        page.context["card"] == first
        and 'value="confirm"' in html
        and 'name="checked"' not in html
    )
    assert (
        "Все филиалы" in html
        and "Север &lt;учебный&gt;" not in html
        and "Все территории" not in html
    )
    assert {k: n for k, _, n in page.context["filters"]} == dict(
        all=7, invoices=3, quick=3, attention=4, later=0
    )
    query = f"filter=quick&insurer={company.pk}"
    quick = REVIEW + "&" + query
    page = client.get(quick)
    assert page.context["card"] == first and page.context["following"] == second
    assert "Без замечаний" in page.content.decode()
    editor = reverse("address_book:editor", args=[first.pk]) + "?review=1&" + query
    assert client.get(editor).context["review_url"] == quick + f"&contact={first.pk}"
    response = client.post(
        decision(first) + "?" + query,
        dict(
            action="confirm", signature=page.context["review_signature"], next=second.pk
        ),
        follow=True,
    )
    assert (
        response.context["card"] == second
        and response.context["active_filter"] == "quick"
    )
    assert (
        response.context["insurer"] == company
        and "Обслуживает" not in response.content.decode()
    )
    response = client.post(
        decision(second) + "?" + query,
        dict(
            action="later", signature=response.context["review_signature"], next=last.pk
        ),
        follow=True,
    )
    assert response.context["card"] == last and response.context["total"] == 1
    assert client.get(REVIEW + "&filter=later").context["card"] == second
    assert client.get(REVIEW).context["nearby"][-1] == second
    assert client.get(REVIEW + "&filter=invoices").context["card"] == warning
    assert client.get(REVIEW + "&filter=attention").context["total"] == 4
    assert "filter=quick" in client.get(BOOK + "?tab=help").content.decode()
    assert not Route.objects.exists()


def test_warning_does_not_override_missing_valid_channels(client, card):
    card.flags = ["Проверить почту"]
    card.save()
    card.channels.filter(kind="email").update(value="incorrect")
    card.channels.filter(kind="phone").update(private=True)
    page = client.get(REVIEW + f"&contact={card.pk}")
    text = page.content.decode()
    assert "Укажите рабочий телефон или почту" in text
    assert "Подтвердить контакт" not in text
    assert client.post(decision(card), submit(client, card)).status_code == 400
    card.refresh_from_db()
    assert (
        card.status == "review" and card.channels.filter(status="review").count() == 2
    )
    assert not card.sources.exists()
