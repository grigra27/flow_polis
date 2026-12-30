from datetime import date
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from apps.billing.observer.test_observer import (
    local,
    make_payment,
    make_email,
    User,
    read_only,
    OutboundEmail,
)
from apps.billing.observer.test_book_rules import route, pair
from .models import Route, Contact, Channel
from .test_book import URL, grant

pytestmark = pytest.mark.django_db
LIST = URL + "?tab=route&requests=next"


@pytest.fixture
def manager(client):
    user = User.objects.create_user("manager")
    grant(user)
    client.force_login(user)
    return client


def test_pairs(manager, monkeypatch):
    p = make_payment("A", due=date(2027, 1, 29))
    make_payment("B", due=date(2027, 2, 7))
    insurer = pair(p)
    for name in ["all", "branch", "home", "private", "archived", "review", "secret"]:
        card = Contact.objects.create(
            insurer=insurer,
            name=name,
            branch=p.policy.branch,
            territories=["all"] if name == "all" else [],
            status=name if name in ("review", "archived") else "active",
            private=name == "private",
        )
        if name != "home" and name != "all":
            card.branches.add(p.policy.branch)
        Channel.objects.create(
            contact=card,
            kind="email",
            status="active",
            private=name == "secret",
            value=name + "@example.org",
        )
    old = make_payment("OLD", status="requested")
    for address in ("branch@example.org", "private@example.org"):
        email = make_email(old, "sent", address=address, attempts=("sent",))
        email.subject = "Запрос — Договор — OLD — Краснодар — Вектор"
        email.save(update_fields=["subject"])
    with read_only(monkeypatch):
        page = manager.get(LIST)
        data = page.context["request_list"]
        assert data["total"] == 2
        (group,) = data["pairs"]
        assert group["deadlines"] == [date(2027, 1, 15), date(2027, 1, 24)]
        assert (
            manager.get(LIST.replace("next", "2027-02")).context["request_list"][
                "total"
            ]
            == 1
        )
        url = URL + "?" + group["query"]
        page = manager.get(url)
        html = page.content.decode()
        assert (
            'id="route-filter"' not in html
            and "Билли" not in html.split('class="ab-rules"', 1)[1].split("</main>")[0]
        )
        assert "requests=next" in html and "К запросам без адресата" in html
        assert "Запросов в Flow — 2" in html and "Запросов в «Кому» — 1" in html
        assert all(
            name + "@example.org" not in html
            for name in ("private", "archived", "review", "secret")
        )
        rows = page.context["route_rows"]
        assert not any(c["role"] for c in rows)
        assert {r["title"] for r in rows if r["coverage"]} == {"branch", "all"}
        assert "home@example.org" in html
        assert not Route.objects.exists()
    target = next(r for r in rows if r["title"] == "branch")
    assert 'name="role:' not in html and 'name="to"' in html and ">Выбрать<" in html
    for fields in [
        {},
        {"to": [target["key"], target["key"]]},
        {"to": target["key"], "cc": "email_primary"},
        {"to": "email_primary"},
    ]:
        assert (
            manager.post(
                url,
                dict(signature=page.context["signature"], action="active", **fields),
            ).status_code
            == 400
        )
    assert not Route.objects.exists()
    result = manager.post(
        url,
        dict(signature=page.context["signature"], action="active", to=target["key"]),
    )
    assert result.status_code == 302 and result.url == LIST
    assert manager.get(LIST).context["request_list"]["total"] == 0
    assert OutboundEmail.objects.count() == 2 and Route.objects.count() == 1
    Channel.objects.filter(value=target["value"]).update(version=2)
    Contact.objects.filter(name="branch").update(version=2)
    data = manager.get(LIST).context["request_list"]
    edit = manager.get(URL + "?" + data["pairs"][0]["query"])
    body = edit.content.decode().split('id="route-editor"', 1)[1]
    assert "Прежний адрес. Обновлена версия карточки и почты." in body
    assert (
        "Ближайший срок запроса — 15.01.2027" in body and "Запросов в Flow — 2" in body
    )
    assert not any(r["role"] for r in edit.context["route_rows"])
    assert data["total"] == 2 and "edit=1" in data["pairs"][0]["query"]


def test_exclusions(manager):
    p = make_payment("one")
    pair(p)
    route(p, "email_primary", payment=p.pk)
    p = make_payment("stale")
    exception = route(p, "email_primary", payment=p.pk)
    exception.status = "deleted"
    exception.targets = []
    exception.save()
    p = make_payment("blocked")
    single = route(p, "email_primary", payment=p.pk)
    single.status = "blocked"
    single.save()
    make_payment("sent", status="requested")
    make_payment("missing", task=False)
    paid = make_payment("paid")
    paid.paid_date = paid.due_date
    paid.save()
    flagged = make_payment("flagged")
    flagged.alliance_paid = True
    flagged.save()
    assert manager.get(LIST).context["request_list"]["total"] == 1


def test_access(client, manager, settings):
    assert "requests=next" in manager.get(URL + "?tab=route").content.decode()
    assert manager.get(LIST + "&requests=next").status_code == 404
    assert manager.post(LIST).status_code == 405
    settings.DIGITAL_EMPLOYEES_ENABLED = False
    assert manager.get(LIST).status_code == 403
    settings.DIGITAL_EMPLOYEES_ENABLED = True
    client.force_login(User.objects.create_user("staff", is_staff=True))
    assert client.get(LIST).status_code == 403


def test_batch(manager):
    for i in range(35):
        make_payment(str(i), city=str(i % 18), due=date(2027, 1 + i % 2, 24))
    with CaptureQueriesContext(connection) as queries:
        data = manager.get(LIST).context["request_list"]
        assert data["total"] == 35 and len(data["pairs"]) == 18
    assert len(queries) < 70
    with CaptureQueriesContext(connection) as queries:
        manager.get(URL + "?" + data["pairs"][0]["query"])
    assert len(queries) < 60


def test_directions_and_ordinary_lookup(manager):
    p = make_payment("only")
    pair(p)
    url = URL + f"?tab=route&insurer={p.policy.insurer_id}&branch={p.policy.branch_id}"
    for key in [
        "&purpose=quote",
        "&purpose=forward",
        f"&purpose=request&payment={p.pk}",
    ]:
        assert "Ближайший срок запроса" not in manager.get(url + key).content.decode()
    assert "Ближайший срок запроса" in manager.get(url).content.decode()
    assert manager.get(url + "&requests=next&purpose=quote").status_code == 404


def test_protect_existing_cc(manager):
    p = make_payment("multi")
    pair(p)
    route(p, "email_primary", "email_secondary")
    data = manager.get(LIST).context["request_list"]
    assert not data["pairs"] and data["total"] == 0
    # An old gap-list link must still protect the copy after the rule is fixed.
    url = (
        LIST + f"&purpose=request&insurer={p.policy.insurer_id}"
        f"&branch={p.policy.branch_id}&edit=1"
    )
    editor = manager.get(url)
    html = editor.content.decode()
    assert "Открыть обычный редактор" in html and 'id="route-save"' not in html
    regular = URL + "?" + editor.context["manual_request"]
    assert 'name="role:email_secondary"' in manager.get(regular).content.decode()
    post = dict(
        action="active", to="email_primary", signature=editor.context["signature"]
    )
    assert manager.post(url, post).status_code == 409
    assert manager.post(regular, post).status_code == 409
    assert len(Route.objects.get().targets) == 2
