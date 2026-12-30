"""Отдельный вход в месячный список и карточку Билли. Все данные синтетические."""

from datetime import date
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.clients.models import Client

from ..models import BillingPeriod, BillingTask
from . import confirmation, one_invoice
from .test_addresses import reviewer
from .test_month_plan import ready
from .test_month_summary import sent
from .test_observer import (
    MONTH,
    TODAY,
    User,
    admin,
    detail,
    index,
    local,
    make_payment,
    read_only,
)
from .test_paid_questions import opened

pytestmark = pytest.mark.django_db


def listing():
    return reverse("policies:installments")


def card(payment):
    return reverse("policies:installment", args=[payment.pk])


def ids(response):
    return [row.payment.pk for row in response.context["page"]]


@pytest.mark.parametrize(
    "user, enabled, status",
    [
        (None, True, 302),
        ({}, True, 200),
        ({"is_staff": True}, False, 404),
        ({"is_staff": True}, True, 200),
        ({"is_superuser": True}, True, 200),
    ],
)
def test_menu_and_access(user, enabled, status, client, settings, monkeypatch):
    settings.DIGITAL_EMPLOYEES_ENABLED = enabled
    p = make_payment()
    if user is not None:
        client.force_login(User.objects.create_user("reader", **user))
        menu = client.get(reverse("policies:payments")).content.decode()
        assert "Очередные взносы (легаси)" in menu
        assert reverse("policies:scheduled_payments") in menu
        assert (listing() in menu) == (status == 200)
        assert (index() in menu) == (status == 200)
    with read_only(monkeypatch):
        for url in (listing(), card(p)):
            response = client.get(url, MONTH, secure=True)
            assert response.status_code == status
            assert "private" in response["Cache-Control"]
            assert "no-store" in response["Cache-Control"]
            assert "Cookie" in response["Vary"]
            if status == 200:
                body = response.content.decode()
                assert "submenu-tab active" in body
                assert listing() + "?period=2027-01" in body
                assert (
                    reverse("policies:scheduled_payments") + "?period=2027-01" in body
                )
            elif status == 302 and url == card(p):
                assert parse_qs(urlsplit(response.url).query)["next"] == [
                    url + "?period=2027-01"
                ]


def test_payment_month_read_only_same_groups_and_privacy(admin, monkeypatch):
    p = make_payment("ПОЛИС-74", amount="37150.55")
    ready(p)
    handed = sent("DONE")
    question = make_payment("UNASSIGNED", task=False)
    hidden = make_payment("HIDDEN")
    opened(hidden, private=True, result="Скрытая запись")
    make_payment("NEXT", due=date(2027, 2, 5))
    paid = make_payment("PAID")
    paid.paid_date = TODAY
    paid.save(update_fields=["paid_date"])
    with read_only(monkeypatch):
        current = admin.get(listing(), MONTH, secure=True)
        desk = admin.get(index(), MONTH, secure=True)
        assert current.context["month_summary"] == desk.context["month_summary"]
        assert set(ids(current)[:2]) == {question.pk, hidden.pk}
        assert ids(current)[2:] == [p.pk, handed.pk]
        assert ids(admin.get(listing(), MONTH | {"scope": "month_sent"})) == [handed.pk]
        body = current.content.decode()
        assert "У коллеги в работе" in body and "Учебный сотрудник" not in body
        assert "Скрытая запись" not in body and "hidden-body" not in body
        assert "План запросов" not in body and 'id="bd-plan"' not in body
        for text in (
            p.policy.client.client_name,
            p.policy.dfa_number,
            p.policy.branch.branch_name,
            p.policy.insurer.insurer_name,
            "Полис ПОЛИС-74",
            "37\u202f150.55 ₽",
            "27.12.2026",
            "10.01.2027",
            card(p) + "?period=2027-01",
        ):
            assert text in body
        assert not ids(admin.get(listing(), {"period": "2026-12"}))
        assert (
            admin.get(card(p), {"period": "2026-12"}).url
            == listing() + "?period=2026-12"
        )
        assert admin.get(listing(), {"period": "2027-14"}).status_code == 400
        assert admin.get(listing(), MONTH | {"recipients": "1"}).status_code == 200
        assert admin.post(listing()).status_code == 405
    assert not BillingTask.objects.filter(payment_schedule=question).exists()


def test_search_filters_pagination_and_navigation(admin, monkeypatch):
    for n in range(26):
        make_payment(f"Иной-{n}", company="Иная")
    p = make_payment("Альфа-82")
    p.policy.dfa_number = "012/Л-28"
    p.policy.client = Client.objects.create(client_name="Заря & <День>")
    p.policy.save(update_fields=["dfa_number", "client"])
    BillingTask.objects.filter(payment_schedule=p).update(
        responsible=User.objects.get(username="demo")
    )
    with read_only(monkeypatch):
        params = MONTH | dict(
            q="заря &",
            scope="month_decision",
            state="pending",
            insurer=str(p.policy.insurer_id),
            branch=str(p.policy.branch_id),
            owner="mine",
        )
        for q in ("012/л", "ЗАрЯ", "альфа-8"):
            assert ids(admin.get(listing(), MONTH | {"q": q})) == [p.pk]
        assert not ids(admin.get(listing(), params | {"owner": "free"}))
        assert len(ids(admin.get(listing(), MONTH | {"page": "2"}))) == 2
        view = admin.get(listing(), params)
        assert ids(view) == [p.pk]
        assert "Заря &amp; &lt;День&gt;" in view.content.decode()
        assert card(p) + "?" + urlencode(params) in unescape(view.content.decode())
        assert "period=2027-02" in view.content.decode()
        opened = admin.get(card(p), params)
        assert opened["Referrer-Policy"] == "strict-origin"
        assert 'class="dc-back" href="' + listing() + "?" + urlencode(
            params
        ) + '"' in unescape(opened.content.decode())
        assert "installments" in opened.context and opened.context["installments"]
        assert "confirmation" not in admin.get(detail(p), MONTH).context


def test_employee_card_shows_no_question_forms_and_paid_returns_to_list(
    admin, monkeypatch
):
    p = make_payment("ДЕМО-1")
    params = MONTH | {"q": "ДФА-ДЕМО", "scope": "month_decision"}
    with read_only(monkeypatch):
        response = admin.get(card(p), params, secure=True)
        url = reverse("policies:installment_question", args=[p.pk])
        assert url not in unescape(response.content.decode())
        assert "Взять в работу" not in response.content.decode()
    p.paid_date = TODAY
    p.save(update_fields=["paid_date"])
    with read_only(monkeypatch):
        departed = admin.get(card(p), params, secure=True)
        assert departed.url == listing() + "?" + urlencode(params)


def test_missing_period_and_archive_dont_create_tasks(admin, monkeypatch):
    p = make_payment("NO-TASK", period=False)
    with read_only(monkeypatch):
        assert ids(admin.get(listing(), MONTH)) == [p.pk]
    assert not BillingPeriod.objects.exists()
    BillingPeriod.objects.create(
        year=2027, month=1, status=BillingPeriod.STATUS_ARCHIVED
    )
    with read_only(monkeypatch):
        response = admin.get(listing(), MONTH | {"scope": "month_billy"})
        assert ids(response) == [p.pk] and response.context["archived"]
        assert "На согласовании" not in response.content.decode()


def test_query_count_is_independent_of_page_size(admin, monkeypatch):
    def measure(size):
        with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
            assert len(ids(admin.get(listing(), MONTH | {"q": "Учебная"}))) == size
        return len(queries)

    make_payment()
    measure(1)
    initial = measure(1)
    for n in range(19):
        make_payment(str(n))
    assert measure(20) == initial


@pytest.mark.parametrize(
    "kind,label",
    [("request", "Проверить проект запроса"), ("forward", "Проверить передачу счёта")],
)
def test_confirmation_filter_precedes_paging_and_keeps_month_totals(
    admin, monkeypatch, kind, label
):
    for n in range(26):
        make_payment(f"НЕТ-{n}", task=False)
    last = make_payment("СОГЛАСОВАТЬ")
    ready(last)

    def annotate(request, context):
        context["can_confirm_installments"] = True
        for row in context["page"]:
            if row.payment.pk == last.pk:
                row.confirmation_ready = True
                row.confirmation_label = "На согласовании"
                row.confirmation_kind = kind

    monkeypatch.setattr(confirmation, "annotate_page", annotate)
    with read_only(monkeypatch):
        params = MONTH | {"scope": "confirmation"}
        result = admin.get(listing(), params, secure=True)
        assert ids(result) == [last.pk]
        assert result.context["month_summary"][0][2] == 27
        assert result.context["confirmation_count"] == 1
        assert label in result.content.decode()
        assert card(last) + "?" + urlencode(params) + "#billy-confirmation" in unescape(
            result.content.decode()
        )
        filtered = admin.get(listing(), params | {"q": "НЕТ"}, secure=True)
        assert not ids(filtered) and filtered.context["confirmation_count"] == 0
        assert filtered.context["scope"] == "confirmation"


def test_only_authorized_projects_visible_on_list(reviewer, tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    active = make_payment("READY")
    ready(active)
    hidden = make_payment("HELD")
    opened(hidden, private=True)
    make_payment("MISSING", task=False)
    with read_only(monkeypatch):
        params = MONTH | {"scope": "confirmation"}
        response = reviewer.get(listing(), params, secure=True)
        assert ids(response) == [active.pk]
        assert response.context["confirmation_count"] == 1
        assert "На согласовании" in response.content.decode()
        assert "one@example.org" not in response.content.decode()
        assert "#billy-confirmation" in response.content.decode()
        assert reviewer.get(card(active), MONTH, secure=True).context["confirmation"][
            "token"
        ]
        assert (
            "confirmation"
            not in reviewer.get(detail(active), MONTH, secure=True).context
        )
        for url in (listing(), card(active)):
            assert "На согласовании" not in reviewer.get(url, params).content.decode()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "decision, label, hint",
    [
        ("approve", "Согласовано", "Ждём проверки Билли"),
        ("manual", "Отправлено вне Flow", "Не отправляйте повторно"),
    ],
)
def test_completed_decision_replaces_pending_hint(
    reviewer, tmp_path, monkeypatch, decision, label, hint
):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    p = make_payment("СОГЛАСОВАНИЕ")
    ready(p)
    current = reviewer.get(card(p), MONTH, secure=True)
    token = current.context["confirmation"]["token"]
    url = reverse("policies:installment_confirm", args=[p.pk], query=MONTH)
    response = reviewer.post(url, {"decision": decision, "token": token}, secure=True)
    assert response.status_code == 302
    with read_only(monkeypatch):
        body = reviewer.get(card(p), MONTH, secure=True).content.decode()
        assert "Запрос счёта · " + label in body
        assert "Срок запроса ещё не наступил" not in body
        assert "Подтвердить запрос" not in body
        table = (
            reviewer.get(listing(), MONTH, secure=True)
            .content.decode()
            .split('<ol class="bp-list"')[1]
        )
        assert label in table and hint in table
        assert "Запрос по графику" not in table
        assert "В Flow нет отметки об отправке запроса" not in table
        assert (
            "Срок запроса ещё не наступил"
            in reviewer.get(detail(p), MONTH, secure=True).content.decode()
        )


def test_legacy_fields_and_multiple_branches(admin, monkeypatch):
    first = make_payment("СИНИЙ")
    second = make_payment("БЕЛЫЙ", city="Архангельск")
    third = make_payment("ЗЕЛЁНЫЙ", city="Тестовый филиал")
    first.policy.property_description = "Экскаватор"
    first.policy.policyholder = Client.objects.create(client_name="Страхователь-77")
    first.policy.save(update_fields=["property_description", "policyholder"])
    BillingTask.objects.filter(payment_schedule=first).update(
        comment="Сверить <платёж> & номер"
    )
    selection = [str(p.policy.branch_id) for p in (first, second)]
    params = MONTH | {"branch": selection, "cluster": ""}
    with read_only(monkeypatch):
        response = admin.get(listing(), params)
        assert set(ids(response)) == {first.pk, second.pk}
        body = response.content.decode()
        assert "Сверить &lt;платёж&gt; &amp; номер" in body
        assert "Срок запроса" in body and "Дата платежа" in body
        assert "Год 1 · Взнос № 2" in body
        for value in selection:
            assert f'name="branch" value="{value}" checked' in body
        assert card(first) + "?" + urlencode(params, doseq=True) in unescape(body)
        for q in ("ЭКСКАВАТОР", "страхователь-77"):
            assert ids(admin.get(listing(), MONTH | {"q": q})) == [first.pk]
        assert ids(admin.get(listing(), MONTH | {"cluster": 1})) == [first.pk]
        assert set(ids(admin.get(listing(), MONTH | {"cluster": 2}))) == {
            second.pk,
            third.pk,
        }
        switched = admin.get(listing(), params | {"period": "2027-02"})
        assert switched.content.decode().count(" checked") >= 2


def test_list_keeps_duplicate_warning_and_hides_closed_questions(admin, monkeypatch):
    from .test_attention import forward

    risky = forward("ПОВТОР", date(2027, 1, 8), duplicate=True)
    opened(risky, private=True)
    resolved = sent("ПЕРЕДАН")
    history = opened(resolved, result="Личный ответ")
    history.open = False
    history.title = "Старый вопрос"
    history.save(update_fields=["open", "title"])
    with read_only(monkeypatch):
        response = admin.get(listing(), MONTH)
        assert ids(response) == [risky.pk, resolved.pk]
        body = response.content.decode().split('<ol class="bp-list"', 1)[1]
        warning, done = body.split("</li>")[:2]
        assert "Возможен повтор" in warning and "Не отправляйте повторно" in warning
        assert "Счёт передан" in done
        for hidden in (
            "Учебный сотрудник",
            "Старый вопрос",
            "Личный ответ",
            "hidden-body",
            "SMTP",
            "mailto:",
            'method="post"',
        ):
            assert hidden not in body
