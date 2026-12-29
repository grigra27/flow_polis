"""Staff-facing recipient lookup and the live two-month gap count."""
from datetime import date

import pytest
from django.contrib.auth.models import User

from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import local, make_payment, read_only
from . import request_pairs
from .services import forward_manager_scope
from .test_book import URL, grant, sample
from .test_request_pairs import LIST, manager
from .test_route_catalog import BOOK, add
from .test_route_directions import payment

pytestmark = pytest.mark.django_db


def test_live_counts_match_list_and_ignore_catalog_filters(manager, monkeypatch):
    assert "0 групп · 0 взносов" in manager.get(BOOK).content.decode()
    p = payment("A")
    payment("B", "Спецтехника")
    payment("C", "Имущество")
    make_payment("D", city="Псков", due=date(2027, 2, 5))
    make_payment("E", city="Псков", due=date(2027, 3, 5))
    with read_only(monkeypatch):
        catalog = manager.get(BOOK + f"&filter_insurer={p.policy.insurer_id}")
        listing = manager.get(LIST).context["request_list"]
        assert catalog.context["request_counts"] == {
            "groups": len(listing["pairs"]),
            "total": listing["total"],
        }
        assert "3 группы · 4 взноса" in catalog.content.decode()
        assert catalog.context["request_window"]["months"] == listing["months"]
    p.paid_date = p.due_date
    p.save()
    assert "2 группы · 3 взноса" in manager.get(BOOK).content.decode()


def test_counter_skips_other_views_and_unauthorized_readers(
    manager, monkeypatch, settings
):
    def unexpected(*args, **kwargs):
        pytest.fail("Unnecessary gap computation")

    monkeypatch.setattr(request_pairs, "gaps", unexpected)
    for url in (URL, URL + "?tab=help", BOOK + "&purpose=request"):
        result = manager.get(url)
        assert result.status_code == 200 and "request_counts" not in result.context
    settings.DIGITAL_EMPLOYEES_ENABLED = False
    assert "requests=next" not in manager.get(BOOK).content.decode()
    settings.DIGITAL_EMPLOYEES_ENABLED = True
    manager.force_login(User.objects.create_user("reader"))
    page = manager.get(BOOK)
    assert "requests=next" not in page.content.decode()
    assert "Кому писать?" in page.content.decode()


def test_lookup_inherits_card_conditions_and_explains_current_addresses(client, sample):
    user, insurer, branch, other, _, _ = sample
    insurer.email_secondary = "cc@example.org"
    insurer.save()
    add(insurer, keys=("email_primary", "email_secondary"))
    add(insurer, branch)
    query = BOOK + f"&filter_insurer={insurer.pk}"
    catalog = client.get(query).context["catalog"]
    response = client.get(URL + "?" + catalog["lookup"])
    html = response.content.decode()
    assert response.context["insurer"] == insurer
    assert "Кому писать?" in html and "Почему эти адреса?" in html
    assert "общие получатели страховщика" in html
    assert "<dt>Кому</dt>" in html and insurer.email_primary in html
    assert "<dt>Копия</dt>" in html and insurer.email_secondary in html
    assert 'id="route-save"' not in html
    grant(user)
    filtered = client.get(query + f"&filter_branch={branch.pk}")
    assert filtered.content.decode().count("Создать правило") == 1
    both = filtered.context["catalog"]
    create = client.get(URL + "?" + both["lookup"] + "&new=1")
    assert create.context["creating"] and create.context["duplicate"]
    selected = client.get(URL + "?" + both["lookup"])
    assert selected.context["branch"] == branch
    assert selected.context["insurer"] == insurer
    html = selected.content.decode()
    assert 'data-lookup="1"' in html
    assert "в правиле филиала" in html and "Без копии" in html
    inherited = client.get(URL + "?" + catalog["lookup"] + f"&branch={other.pk}")
    assert "действует общее правило страховщика" in inherited.content.decode()
    branch_only = client.get(BOOK + f"&filter_branch={branch.pk}").context["catalog"]
    page = client.get(URL + "?" + branch_only["lookup"])
    assert (
        page.context["branch"] == branch
        and "Выберите страховщика" in page.content.decode()
    )


def test_manager_needs_deal_branch_and_forward_ignores_insurer(
    client, sample, settings
):
    _, insurer, _, branch, manager, _ = sample
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {branch.pk: ["office@example.org"]}
    rule = add(
        None,
        branch,
        purpose="forward",
        manager=manager.pk,
        keys=("branch:0", "manager"),
    )
    rule.scope = forward_manager_scope(branch.pk, manager.pk)
    rule.save()
    query = BOOK + f"&purpose=forward&manager={manager.pk}"
    first = client.get(query)
    assert first.context["manager"] == manager and first.context["branch"] is None
    assert "Выберите филиал сделки из полиса" in first.content.decode()
    selected = client.get(query + f"&branch={branch.pk}")
    assert selected.context["answer"]["ready"]
    assert "действует отдельное правило" in selected.content.decode()
    catalog = client.get(
        BOOK
        + f"&filter_purpose=forward&filter_insurer={insurer.pk}&filter_branch={branch.pk}"
    ).context["catalog"]
    forward = client.get(URL + "?" + catalog["lookup"])
    assert forward.context["branch"] == branch and forward.context["insurer"] is None


def test_payment_exception_replaces_history_in_lookup(sample, client):
    p = make_payment("hidden")
    history_rule(p)
    insurer, branch = p.policy.insurer, p.policy.branch
    insurer.email_primary = "manual@example.org"
    insurer.save()
    query = BOOK + f"&purpose=request&insurer={insurer.pk}&branch={branch.pk}"
    by_branch = client.get(query)
    assert "Адрес подтверждён по истории" in by_branch.content.decode()
    add(insurer, branch, payment=p.pk)
    exception = client.get(query + f"&payment={p.pk}")
    body = exception.content.decode()
    assert f"Для взноса № {p.pk} получатели указаны отдельно" in body
    assert "Адрес подтверждён по истории" not in body
    assert insurer.email_primary in body
