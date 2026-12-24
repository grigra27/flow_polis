import pytest
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from apps.insurers.models import Branch, Insurer, LeasingManager
from .models import Channel, Contact, Route, SourceRecord
from .services import suggest

pytestmark = pytest.mark.django_db
URL = "/address-book/"


@pytest.fixture
def sample(client):
    user = User.objects.create_user("employee")
    client.force_login(user)
    i = Insurer.objects.create(insurer_name="Демо", email_primary="main@example.org")
    a = Branch.objects.create(branch_name="Первый")
    b = Branch.objects.create(branch_name="Второй")
    m = LeasingManager.objects.create(
        name="Учебный", branch=a, email="manager@example.org"
    )
    c = Contact.objects.create(
        insurer=i,
        name="Специалист",
        topics="Сопровождение договора",
        department="Центр",
    )
    c.branches.set([a, b])
    for v in ("team@example.org", "another@example.org"):
        Channel.objects.create(contact=c, kind="email", value=v, status="active")
    Channel.objects.create(
        contact=c, kind="phone", value="+7 (000) 000-44-11", extension="912"
    )
    return user, i, a, b, m, c


def grant(user):
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="policies",
            codename__in=("add_policy", "add_paymentschedule"),
        )
    )


def test_directory_privacy(sample, client):
    u, i, a, b, m, c = sample
    assert not u.is_staff
    hidden = Contact.objects.create(name="hidden-person", private=True)
    Channel.objects.create(
        contact=c, kind="email", value="private@example.org", private=True
    )
    record = SourceRecord.objects.create(
        key="test", source="yonote", contact=c, raw={"text": "secret-note"}
    )
    for branch, q in [
        (a, "000 44-11"),
        (b, "сопровождение"),
        (b, "СПЕЦИАЛИСТ"),
        (a, "team@example.org"),
    ]:
        resp = client.post(URL, {"branch": branch.pk, "q": q}, follow=True)
        text = resp.content.decode()
        assert resp.status_code == 200 and resp.context["selected"]["record"] == c
        assert "На проверке" in text and "доб. 912" in text
        assert "private@example.org" not in text and "secret-note" not in text
    assert not client.post(
        URL, {"contact": hidden.pk, "q": "hidden-person"}, follow=True
    ).context["results"]
    assert client.get(URL, {"tab": "review", "source": record.pk}).status_code == 403
    assert client.get(URL + "new/").status_code == 403
    assert (
        client.post(
            URL + "propose/", {"key": str(c.pk), "text": "Проверить должность"}
        ).status_code
        == 404
    )
    assert not SourceRecord.objects.filter(source="staff").exists()
    grant(u)
    assert (
        "secret-note"
        in client.get(URL, {"tab": "review", "source": record.pk}).content.decode()
    )
    assert client.get(URL, {"tab": "review"}).status_code == 200
    assert "private@example.org" in client.get(URL, {"contact": c.pk}).content.decode()


def test_flow(sample, client):
    u, i, a, b, m, c = sample
    for name, pk in [
        ("detail", i.pk),
        ("branch_detail", a.pk),
        ("manager_detail", m.pk),
    ]:
        resp = client.get(
            reverse("insurers:" + name, args=[pk]), {"book": URL + "?search=example"}
        )
        assert (
            resp.status_code == 200 and "Вернуться к подборке" in resp.content.decode()
        )
    assert (
        "Адресная книга" in client.get(reverse("insurers:ecosystem")).content.decode()
    )
    assert (
        "manager@example.org"
        in client.post(URL, {"q": "manager@example.org"}, follow=True).content.decode()
    )
    result = client.post(URL, {"q": "main@example.org"}, follow=True)
    assert not result.context["results"] and result.context["selected"] is None
    assert client.get(URL + "new/").status_code == 403


def test_rule(sample, client):
    u, i, a, b, m, c = sample
    params = dict(purpose="request", insurer_id=i.pk, branch_id=a.pk)
    url = f"{URL}?tab=route&insurer={i.pk}&branch={a.pk}"
    assert not suggest(**params)["ready"]
    assert (
        "Для таких писем получатели ещё не выбраны." in client.get(url).content.decode()
    )
    assert client.post(url, {"action": "active"}).status_code == 403
    grant(u)
    c.status = "active"
    c.save()
    ch = c.channels.first()
    data = dict(
        signature=client.get(url).context["signature"],
        action="active",
        to=[f"channel:{ch.pk}"],
    )
    assert client.post(url, data).status_code == 302
    assert client.post(url, data).status_code == 409
    assert client.get(url).context["answer"] == suggest(**params)
    assert suggest(**params)["to"] == [ch.value]
    assert not suggest(purpose="quote", insurer_id=i.pk, branch_id=a.pk)["ready"]
    assert not suggest(purpose="request", insurer_id=i.pk, branch_id=b.pk)["ready"]
    c.channels.filter(kind="phone").update(value="00000")
    assert suggest(**params)["ready"]
    ch.status = "archived"
    ch.save()
    assert not suggest(**params)["ready"]
    assert Route.objects.count() == 1


def test_delivery(sample, client):
    u, i, a, b, m, c = sample
    grant(u)
    contact = Contact.objects.create(branch=b, name="Куратор", status="active")
    cc = Channel.objects.create(
        contact=contact, value="copy@example.org", kind="email", status="active"
    )
    url = f"{URL}?tab=route&purpose=forward&branch={b.pk}&manager={m.pk}"
    data = dict(
        signature=client.get(url).context["signature"],
        action="active",
        to=["manager"],
        cc=[f"channel:{cc.pk}"],
    )
    assert client.post(url, data).status_code == 302
    kwargs = dict(purpose="forward", branch_id=b.pk, manager_id=m.pk)
    assert suggest(**kwargs)["cc"] == [cc.value]
    assert suggest(**kwargs)["to"] == [m.email]
    m.email = "changed@example.org"
    m.save()
    assert not suggest(**kwargs)["ready"]


def test_editor(sample, client):
    u, i, a, b, m, c = sample
    grant(u)
    resp = client.get(URL + "new/")
    assert resp.status_code == 200
    data = {
        "signature": resp.context["signature"],
        "name": "Новый",
        "kind": "person",
        "status": "active",
        "insurer": i.pk,
        "branches": [a.pk, b.pk],
        "department": "Офис",
        "topics": "Запросы",
        "channels-TOTAL_FORMS": "1",
        "channels-INITIAL_FORMS": "0",
        "channels-0-kind": "email",
        "channels-0-status": "active",
        "channels-0-value": "new@example.org",
    }
    assert client.post(URL + "new/", data).status_code == 302
    new = Contact.objects.get(name="Новый")
    assert new.branches.count() == 2 and new.channels.count() == 1
    assert not suggest(purpose="request", insurer_id=i.pk, branch_id=a.pk)["ready"]
    url = reverse("address_book:editor", args=[new.pk])
    data.update(
        {
            "signature": client.get(url).context["signature"],
            "channels-INITIAL_FORMS": "1",
            "channels-0-id": new.channels.first().pk,
            "topics": "Запросы и акты",
        }
    )
    assert client.post(url, data).status_code == 302
    assert client.post(url, data).status_code == 409


def test_history_and_protection(sample, client):
    user, i, a, b, m, c = sample
    rec = SourceRecord.objects.create(
        source="history",
        key="history:test",
        data={
            "purpose": "request",
            "email": "team@example.org",
            "insurer_id": i.pk,
            "branch_id": b.pk,
            "count": 3,
        },
    )
    grant(user)
    assert (
        client.get(URL, {"tab": "review", "source": rec.pk}).context["related"].get()
        == c
    )
    assert (
        client.post(
            reverse("address_book:resolve", args=[rec.pk]), {"status": "clarify"}
        ).status_code
        == 302
    )
    assert (
        "Нужно уточнить"
        in client.get(URL, {"tab": "review", "queue": "history"}).content.decode()
    )
    assert (
        client.post(
            reverse("address_book:resolve", args=[rec.pk]), {"status": "accepted"}
        ).status_code
        == 302
    )
    assert not Route.objects.exists()
    assert not suggest(purpose="request", insurer_id=i.pk, branch_id=b.pk)["ready"]


def test_no_fallback(sample, client):
    user, i, a, b, m, c = sample
    grant(user)
    common = f"{URL}?tab=route&insurer={i.pk}"
    specific = common + f"&branch={a.pk}"
    assert (
        client.post(
            common,
            dict(
                signature=client.get(common).context["signature"],
                action="active",
                to=["email_primary"],
            ),
        ).status_code
        == 302
    )
    assert (
        client.post(
            specific,
            dict(signature=client.get(specific).context["signature"], action="blocked"),
        ).status_code
        == 302
    )
    assert not suggest(purpose="request", insurer_id=i.pk, branch_id=a.pk)["ready"]
    assert suggest(purpose="request", insurer_id=i.pk, branch_id=b.pk)["ready"]
    i.email_primary = "changed@example.org"
    i.save()
    assert not suggest(purpose="request", insurer_id=i.pk, branch_id=b.pk)["ready"]


def test_editor_empty_extra(sample, client):
    u, i, a, b, m, c = sample
    grant(u)
    resp = client.get(URL + "new/")
    data = {
        "signature": resp.context["signature"],
        "name": "Новый",
        "kind": "person",
        "status": "active",
        "insurer": i.pk,
        "branches": [a.pk, b.pk],
        "department": "Офис",
        "topics": "Запросы",
        "channels-TOTAL_FORMS": "4",
        "channels-INITIAL_FORMS": "0",
        "channels-0-kind": "email",
        "channels-0-status": "active",
        "channels-0-value": "new@example.org",
    }
    for n in range(1, 4):
        data[f"channels-{n}-kind"] = "email"
        data[f"channels-{n}-status"] = "review"
    result = client.post(URL + "new/", data)
    assert result.status_code == 302, (
        result.context["channels"].errors if result.status_code != 302 else None
    )


def test_search_scoped_to_session(sample, client):
    other = User.objects.create_user("other-directory-user")
    response = client.post(URL, {"q": "team@example.org"})
    assert response.status_code == 302 and "search=" in response.url
    assert "team" not in response.url and "q=" not in response.url
    assert client.get(response.url).context["selected"]["record"] == sample[-1]
    assert client.get(URL, {"q": "hidden"}).status_code == 400
    client.force_login(other)
    assert client.get(response.url).status_code == 404


def test_private_review_readable_and_escaped(sample, client):
    user = sample[0]
    for kind in ("json", "markdown"):
        record = SourceRecord.objects.create(
            key="fixture:" + kind,
            source="yonote",
            data={
                "kind": kind,
                "decoded": {
                    "item": {
                        "title": "Пояснение",
                        "labels": ["первая строка\n<вторая>"],
                    }
                },
            },
            raw={"text": "первая строка\n<вторая>"},
            flags=["Нужна проверка"],
        )
        args = {"tab": "review", "source": record.pk}
        if kind == "json":
            assert client.get(URL, args).status_code == 403
            grant(user)
        response = client.get(URL, args)
        assert response.status_code == 200
        before = response.content.decode().split("<summary>Исходная запись")[0]
        assert (
            "Нужна проверка" in before and "первая строка<br>&lt;вторая&gt;" in before
        )
        assert "<вторая>" not in before
