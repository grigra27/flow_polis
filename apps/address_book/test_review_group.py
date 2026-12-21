from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from .models import Channel, Contact, Route, SourceRecord
from .yonote_import import mark
from .yonote import digest

pytestmark = pytest.mark.django_db
BOOK = "/address-book/"
QUEUE = BOOK + "?tab=review&queue=yonote"
BULK = reverse("address_book:resolve_group")
FLAGS = {
    "invoices": "Проверить работу со счетами или взносами",
    "all": "Все территории без уточнения",
    "mixed": "Все и отдельные территории",
    "phones": "Разобрать телефон или добавочный",
    "current": "Проверить актуальность или замену",
}


@pytest.fixture
def reviewer(client):
    user = User.objects.create_user("reviewer")
    user.user_permissions.add(Permission.objects.get(codename="review_sources"))
    client.force_login(user)
    return user


def source(n, group="all", status="review", origin="yonote", outcome="new"):
    contact = Contact.objects.create(
        name=f"Отдел {n}", private=True, territories=["all"]
    )
    Channel.objects.create(contact=contact, kind="phone", value="000", private=True)
    raw = {"text": "Закрытый материал"}
    return SourceRecord.objects.create(
        key=f"demo:{n}",
        source=origin,
        status=status,
        contact=contact,
        raw=raw,
        data=dict(
            outcome=outcome, created_contact=mark(contact), raw_digest=digest(raw)
        ),
        flags=[FLAGS[group]],
    )


def selection(client, *rows, status="accepted", page=1):
    response = client.get(f"{QUEUE}&group=all&page={page}")
    return dict(
        group="all",
        page=page,
        signature=response.context["transfer_signature"],
        rows=[r.pk for r in rows],
        status=status,
    )


def test_filters_and_source_link(client, reviewer):
    sources = {key: source(key, key) for key in FLAGS}
    for key, record in sources.items():
        page = client.get(f"{QUEUE}&group={key}")
        assert [row.pk for row in page.context["queue"]] == [record.pk]
        assert 'name="rows"' in page.content.decode()
    assert 'name="rows"' not in client.get(QUEUE).content.decode()
    target = BOOK + f"?tab=review&source={record.pk}"
    card = client.get(BOOK, {"contact": record.contact_id}).content.decode()
    assert target.replace("&", "&amp;") in card
    assert "Закрытый материал" in client.get(target).content.decode()
    client.force_login(User.objects.create_user("reader"))
    assert (
        target.replace("&", "&amp;")
        not in client.get(BOOK, {"contact": record.contact_id}).content.decode()
    )
    assert client.get(target).status_code == 403
    assert client.get(QUEUE).status_code == 403
    assert client.post(BULK, {}).status_code == 403


@pytest.mark.parametrize("status", ["accepted", "clarify"])
def test_selection_audit_and_replay(client, reviewer, status):
    first, excluded, last = [source(n) for n in range(3)]
    data = selection(client, first, last, status=status)
    before = [mark(c) for c in Contact.objects.order_by("pk")]
    assert client.post(BULK, data).url == QUEUE + "&group=all&page=1"
    assert list(
        SourceRecord.objects.filter(source="yonote")
        .order_by("pk")
        .values_list("status", flat=True)
    ) == [status, "review", status]
    audits = list(SourceRecord.objects.filter(source="audit"))
    assert {a.raw["pk"] for a in audits} == {first.pk, last.pk}
    assert all(
        a.data["actor"] == reviewer.pk and a.raw["status"] == status for a in audits
    )
    assert len({a.raw["batch_id"] for a in audits}) == 1
    assert client.post(BULK, data).status_code == 409
    assert [mark(c) for c in Contact.objects.order_by("pk")] == before
    assert not Route.objects.exists()


def test_scope_and_stale_page(client, reviewer):
    first = source(1)
    other = [
        source(2, "mixed"),
        source(3, origin="history"),
        source(4, status="accepted"),
        source(5, outcome="disputed"),
        source(6, status="clarify"),
        source(7, outcome="addition"),
    ]
    page_two = [source(n) for n in range(8, 38)][-1]
    data = selection(client, first)
    for row in [*other, page_two]:
        assert client.post(BULK, dict(data, rows=[first.pk, row.pk])).status_code == 409
    for change in [dict(status="archived"), dict(rows=[]), dict(group="unknown")]:
        assert client.post(BULK, dict(data, **change)).status_code == 400
    for change in [dict(page=2), dict(signature="forged"), dict(group="mixed")]:
        assert client.post(BULK, dict(data, **change)).status_code == 409
    reviewer2 = User.objects.create_user("other")
    reviewer2.user_permissions.add(Permission.objects.get(codename="review_sources"))
    client.force_login(reviewer2)
    assert client.post(BULK, data).status_code == 409
    client.force_login(reviewer)
    SourceRecord.objects.filter(pk=first.pk).update(raw={"text": "исправлено"})
    assert client.post(BULK, data).status_code == 409
    assert not SourceRecord.objects.filter(source="audit").exists()
    first.refresh_from_db()
    assert first.status == "review"
    assert client.post(BULK, selection(client, page_two, page=2)).status_code == 302


def test_atomicity_and_contact_drift(client, reviewer):
    a, b = source(1), source(2)
    data = selection(client, a, b)
    with patch("apps.address_book.views.audit", side_effect=[None, RuntimeError]):
        with pytest.raises(RuntimeError):
            client.post(BULK, data)
    assert SourceRecord.objects.filter(status="review").count() == 2
    Channel.objects.filter(contact=b.contact).update(value="001")
    assert client.post(BULK, data).status_code == 409
    assert client.post(BULK, selection(client, a, b)).status_code == 409
    assert not SourceRecord.objects.filter(source="audit").exists()
