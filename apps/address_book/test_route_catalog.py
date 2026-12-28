from datetime import timedelta

import pytest
from django.utils import timezone

from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import make_payment
from apps.insurers.models import Branch, Insurer
from .models import Route
from .services import options
from .test_book import URL, grant, sample

pytestmark = pytest.mark.django_db
BOOK = URL + "?tab=route"


def add(
    i,
    b=None,
    *,
    purpose="request",
    manager=None,
    payment=None,
    keys=("email_primary",),
    version=1,
    status="active",
    until=None,
):
    insurer = i.pk if i else None
    branch = b.pk if b else None
    pool = options(purpose, insurer, branch, manager)
    return Route.objects.create(
        purpose=purpose,
        insurer=i,
        branch=b,
        payment_id=payment,
        scope=f"{purpose}:{insurer}:{branch}:{payment}",
        status=status,
        version=version,
        until=until,
        author_id=1,
        targets=[
            dict(key=k, stamp=pool[k]["stamp"], role="cc" if n else "to")
            for n, k in enumerate(keys)
        ],
    )


def get(client, query="tab=route"):
    response = client.get(URL + "?" + query)
    assert response.status_code == 200
    return response.context["catalog"]


def choice(catalog, key, item):
    return next(c for c in catalog[key] if c["item"] == item)


def test_branch_lists_all_companies_and_intersection(sample, client):
    user, i, a, b, m, c = sample
    a.branch_name = "Челябинск"
    a.logo = "branch_logos/test.png"
    a.save()
    i.insurer_name = "Альфа"
    i.email_secondary = "cc@example.org"
    i.logo = "insurer_logos/test.png"
    i.save()
    second = Insurer.objects.create(
        insurer_name="Росгосстрах", email_primary="rgs@example.org"
    )
    other = Insurer.objects.create(insurer_name="Без правил")
    unused = Branch.objects.create(branch_name="Без правил")
    add(i, a, keys=("email_primary", "email_secondary"))
    add(second, a)
    add(i, b, purpose="quote")
    add(second)
    response = client.get(BOOK)
    html = response.content.decode()
    assert i.logo.url in html and a.logo.url in html and "cc@example.org" in html
    assert "Создать правило" not in html and "Изменить" not in html
    cat = response.context["catalog"]
    assert len(cat["rows"]) == 4
    assert choice(cat, "insurers", other)["count"] == 0
    # The second insurer has one shared request address outside branch a.
    assert choice(cat, "branches", unused)["count"] == 1
    (shared,) = get(client, choice(cat, "branches", unused)["query"])["rows"]
    assert shared["insurer"] == second and shared["branch"] is None
    selected = choice(cat, "branches", a)
    assert selected["count"] == 2
    filtered = get(client, selected["query"])
    assert {r["insurer"] for r in filtered["rows"]} == {i, second}
    assert choice(filtered, "branches", a)["selected"]
    assert not get(client, choice(filtered, "insurers", other)["query"])["rows"]
    both = get(client, choice(filtered, "insurers", i)["query"])
    (row,) = both["rows"]
    assert row["branch"] == a and row["cc"] == [i.email_secondary]
    assert len(get(client, choice(both, "insurers", None)["query"])["rows"]) == 2
    assert len(get(client, choice(both, "branches", None)["query"])["rows"]) == 2
    link = URL + "?" + row["query"]
    assert "route-save" not in client.get(link).content.decode()
    assert client.post(link).status_code == 403
    grant(user)
    assert "Создать правило" in client.get(BOOK).content.decode()
    editor = client.get(link)
    assert 'id="route-save"' in editor.content.decode()
    assert get(client, editor.context["catalog_query"])["rows"] == both["rows"]
    assert client.post(BOOK + "&" + f"filter_branch={a.pk}").status_code == 409
    assert Route.objects.count() == 4
    assert client.get(BOOK + f"&filter_branch={a.pk}&insurer={i.pk}").status_code == 404
    assert client.get(BOOK + "&filter_branch=1&filter_branch=2").status_code == 404
    assert client.get(BOOK + "&filter_insurer=999999").status_code == 404
    client.logout()
    assert client.get(BOOK).status_code == 302


@pytest.mark.parametrize(
    "status", ["blocked", "revoked", "expired", "stale", "malformed"]
)
def test_latest_only_no_previous_addresses(sample, client, status):
    _, i, a, *_ = sample
    today = timezone.localdate()
    add(i, a, until=today)
    assert len(get(client)["rows"]) == 1
    current = add(
        i,
        a,
        version=2,
        status=status if status in ("blocked", "revoked") else "active",
        until=today - timedelta(days=1) if status == "expired" else None,
    )
    if status in ("stale", "malformed"):
        current.targets = (
            [{"key": "email_primary", "stamp": ["old@example.org"], "role": "to"}]
            if status == "stale"
            else [None]
        )
        current.save()
    response = client.get(BOOK)
    assert not response.context["catalog"]["rows"]
    assert (
        b"old@example.org" not in response.content
        and b"main@example.org" not in response.content
    )


def test_forward_manager_from_another_branch(sample, client, settings):
    u, i, a, b, m, c = sample
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {b.pk: ["branch@example.org"]}
    add(None, b, purpose="forward", manager=m.pk, keys=("branch:0", "manager"))
    (row,) = get(client)["rows"]
    assert row["to"] == ["branch@example.org"] and row["cc"] == [m.email]
    detail = client.get(URL + "?" + row["query"])
    assert (
        detail.context["answer"]["ready"]
        and detail.context["manager"] == m
        and detail.context["branch"] == b
    )
    m.email = "changed@example.org"
    m.save()
    assert not get(client)["rows"]


def test_payment_and_history_current_only(sample, client):
    u, i, a, b, m, c = sample
    p = make_payment("SECRET-POLICY")
    source, contact, ch, rule = history_rule(p)
    insurer = p.policy.insurer
    insurer.email_primary = "invoice@example.org"
    insurer.save()
    p.policy.leasing_manager = m
    p.policy.save()
    exception = add(insurer, p.policy.branch, payment=p.pk)
    rows = get(client)["rows"]
    assert len(rows) == 2
    link = next(row["query"] for row in rows if row["payment"])
    assert "SECRET-POLICY" not in client.get(BOOK).content.decode()
    detail = client.get(URL + "?" + link)
    assert (
        detail.context["answer"]["rule_id"] == exception.pk
        and detail.context["manager"] == m
    )
    contact.private = True
    contact.save()
    assert [r["payment"] for r in get(client)["rows"]] == [p.pk]
    assert b"request@example.org" not in client.get(BOOK).content
    p.policy.branch = b
    p.policy.save()
    assert not get(client)["rows"]


def test_large_catalog_selected_then_by_count_and_name(sample, client):
    for n in range(12):
        Insurer.objects.create(insurer_name=f"СК {n}")
        Branch.objects.create(branch_name=f"Город {n}")
    _, company, first, second, *_ = sample
    i = Insurer.objects.create(insurer_name="Янтарь", email_primary="test@example.org")
    b = Branch.objects.create(branch_name="Якутск")
    Insurer.objects.create(insurer_name="Альфа")
    Branch.objects.create(branch_name="Челябинск")
    add(i, b)
    add(i, first)
    add(i, second)
    add(company, b)
    page = client.get(BOOK)
    cat = page.context["catalog"]
    assert cat["insurers"][1]["item"] == i and cat["branches"][1]["item"] == b
    assert [o["item"] for o in cat["branches"][1:4]] == [b, second, first]
    assert [o["count"] for o in cat["insurers"][1:4]] == [3, 1, 0]
    html = page.content.decode()
    assert "Показать остальные" not in html
    assert html.count("?tab=route&amp;filter_insurer=") == Insurer.objects.count()
    assert html.count("?tab=route&amp;filter_branch=") == Branch.objects.count()
    assert len(cat["insurers"]) == Insurer.objects.count() + 1
    assert len(cat["branches"]) == Branch.objects.count() + 1
    last = cat["branches"][-1]
    selected = get(client, last["query"])["branches"][1]
    assert (
        selected["item"] == last["item"]
        and selected["selected"]
        and not selected["count"]
    )
    help_text = client.get(URL + "?tab=help").content.decode()
    assert "Точный подбор" in help_text and "выберите страховщика слева" in help_text


def test_task_facets_counts_and_navigation(sample, client, settings):
    user, i, a, b, manager, _ = sample
    other = Insurer.objects.create(
        insurer_name="Другой", email_primary="other@example.org"
    )
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {a.pk: ["office@example.org"]}
    add(i, a)
    add(i, a, purpose="quote")
    add(i, b, purpose="quote")
    add(other, a)
    add(other, b, purpose="quote")
    add(other, b, purpose="quote", version=2, status="revoked")
    add(None, a, purpose="forward", manager=manager.pk, keys=("branch:0", "manager"))
    original = get(client)
    assert [(option["item"], option["count"]) for option in original["purposes"]] == [
        (None, 5),
        ("request", 2),
        ("forward", 1),
        ("quote", 2),
    ]
    assert original["purposes"][0]["selected"] and not original["filtered"]
    assert (
        "Создать правило"
        not in client.get(BOOK + "&filter_purpose=quote").content.decode()
    )
    grant(user)

    def select(group, name, value):
        return get(client, choice(group, name, value)["query"])

    quotes = select(original, "purposes", "quote")
    assert choice(quotes, "branches", a)["count"] == 1
    assert choice(quotes, "insurers", other)["count"] == 0
    pair = select(quotes, "branches", a)
    selected = select(pair, "insurers", i)
    (row,) = selected["rows"]
    assert row["title"] == "Запрос предложения в СК"
    assert [x["count"] for x in selected["purposes"]] == [2, 1, 0, 1]
    assert choice(selected, "branches", None)["count"] == 2
    assert choice(selected, "insurers", None)["count"] == 1
    assert choice(selected, "purposes", "quote")["selected"]
    assert len(select(selected, "purposes", None)["rows"]) == 2
    assert len(select(selected, "branches", None)["rows"]) == 2
    no_match = choice(selected, "purposes", "forward")["query"]
    empty = client.get(URL + "?" + no_match)
    assert not empty.context["catalog"]["rows"]
    assert "По выбранным условиям действующих правил нет" in empty.content.decode()
    assert "Сбросить фильтры" in empty.content.decode()
    assert len(select(empty.context["catalog"], "insurers", None)["rows"]) == 1
    for query in (row["query"], selected["lookup"] + "&new=1"):
        response = client.get(URL + "?" + query)
        assert response.context["purpose"] == "quote"
        assert 'name="back_purpose" value="quote"' in response.content.decode()
        assert (
            get(client, response.context["catalog_query"])["rows"] == selected["rows"]
        )
        for next_query in [
            response.context["reset_query"],
            response.context["route_choices"][0][2],
        ]:
            next_page = client.get(URL + "?" + next_query)
            assert (
                next_page.context["catalog_query"] == response.context["catalog_query"]
            )
    assert Route.objects.count() == 7


@pytest.mark.parametrize(
    "params",
    [
        "filter_purpose=wrong",
        "filter_purpose=quote&filter_purpose=request",
        "back_purpose=quote",
        "purpose=request&filter_purpose=quote",
        "purpose=request&back_purpose=unknown",
        "purpose=quote&back_purpose=quote&back_purpose=quote",
    ],
)
def test_task_filters_reject_unknown_and_mixed_modes(sample, client, params):
    assert client.get(BOOK + "&" + params).status_code == 404


def test_rule_columns_and_manager_edit_link(sample, client, settings):
    import re
    from django.utils.html import escape
    from .services import forward_manager_scope

    user, insurer, branch, _, manager, _ = sample
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
        branch.pk: ["desk@example.org", "team@example.org"]
    }
    until = timezone.localdate() + timedelta(days=10)
    rule = add(
        None,
        branch,
        purpose="forward",
        manager=manager.pk,
        keys=("branch:0", "manager", "branch:1"),
        until=until,
    )
    rule.scope = forward_manager_scope(branch.pk, manager.pk)
    rule.save()
    add(insurer, branch)
    path = BOOK + f"&filter_branch={branch.pk}&filter_purpose=forward"
    reader = client.get(path).content.decode()
    assert "edit=1" not in reader and "Изменить" not in reader
    grant(user)
    page = client.get(path)
    (row,) = page.context["catalog"]["rows"]
    table = (
        page.content.decode()
        .split('class="mgr-table rc-table"')[1]
        .split("</table>")[0]
    )
    assert re.findall(r'<th scope="col">([^<]+)</th>', table) == [
        "Задача",
        "Страховщик",
        "Филиал",
        "Кому",
        "Копия",
        "Действия",
    ]
    task, company, office, to, cc, actions = re.findall(r"<td>(.*?)</td>", table, re.S)
    assert until.strftime("%d.%m.%Y") in task and "Версия" not in table
    assert "Все страховщики" in company
    assert str(branch) in office and manager.name in office
    assert "desk@example.org" in to and manager.email not in to
    assert manager.email in cc and "team@example.org" in cc
    link = escape(URL + "?" + row["query"])
    assert f'href="{link}">Открыть' in actions
    assert f'href="{link}&amp;edit=1#route-editor">Изменить' in actions
    assert "бессрочно" not in client.get(BOOK).content.decode().split("</table>")[0]


def test_common_rule_follows_actual_branch_filter_and_contact(sample, client):
    user, i, a, b, _, contact = sample
    grant(user)
    contact.status = "active"
    contact.save()
    ch = contact.channels.get(value="team@example.org")
    add(i, a)
    add(i, a, version=2, status="blocked", keys=())
    add(i, keys=(f"channel:{ch.pk}",))
    company = BOOK + f"&filter_insurer={i.pk}&filter_purpose=request"
    both = client.get(company)
    catalog = both.context["catalog"]
    assert len(catalog["rows"]) == len(catalog["disabled"]) == 1
    assert all(choice(catalog, "branches", city)["count"] == 1 for city in (a, b))
    assert "Запрос счёта · Все филиалы" in both.content.decode()
    common = client.get(URL + "?" + catalog["common_request"])
    assert common.context["insurer"] == i and common.context["branch"] is None
    for city in (a, b):
        response = client.get(company + f"&filter_branch={city.pk}")
        (shared,) = response.context["catalog"]["rows"]
        assert shared["to"] == [ch.value] and shared["branch"] is None
        assert "Общее правило СК" in response.content.decode()
        assert "Изменить общее" in response.content.decode()
    add(i, b)
    on_contact = client.get(BOOK + f"&for_contact={contact.pk}").content.decode()
    assert f"Все филиалы, кроме {b}" in on_contact
    assert f"Все филиалы, кроме {b}" in client.get(company).content.decode()
    selected = client.get(company + f"&filter_branch={b.pk}")
    (specific,) = selected.context["catalog"]["rows"]
    assert specific["branch"] == b and specific["to"] == [i.email_primary]
    assert ch.value not in selected.content.decode()
    # Losing the saved recipient does not make it safe to use a broader rule.
    i.email_primary = ""
    i.save()
    assert not client.get(company + f"&filter_branch={b.pk}").context["catalog"]["rows"]
    add(i, b, version=2, status="blocked", keys=())
    add(i, b, version=3, status="deleted", keys=())
    current = client.get(company).context["catalog"]
    assert len(current["rows"]) == 1 and not current["rows"][0]["exceptions"]
    assert len(current["disabled"]) == 1 and current["disabled"][0]["branch"] == a
