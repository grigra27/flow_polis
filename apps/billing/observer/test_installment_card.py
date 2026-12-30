"""Карточка взноса для сотрудника. Только учебные полисы и проекты писем."""

from datetime import timedelta
from html import unescape
from urllib.parse import urlencode

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from . import one_invoice
from .test_addresses import reviewer
from .test_book_rules import pair, route
from .test_forward_original import binding, case, transfer
from .test_installments import card, listing
from .test_observer import (
    MONTH,
    OutboundEmailRecipient,
    local,
    make_email,
    make_payment,
    read_only,
)
from .test_paid_questions import opened
from .test_route_status import forward_rule

pytestmark = pytest.mark.django_db
TEMPLATE = "billing/observer/installment_card.html"


@pytest.fixture
def project(reviewer, tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    p = make_payment("УЧЕБНЫЙ-77", amount="37150.55")
    pair(p)
    route(p, "email_primary", "email_secondary")
    forward_rule(p)
    return p


def article(response):
    assert response.status_code == 200
    assert TEMPLATE in {t.name for t in response.templates}
    return unescape(response.content.decode().split('<article class="ic-card"')[1])


def test_card_preserves_filters_and_separates_request_from_forward(
    reviewer, project, monkeypatch
):
    params = MONTH | {"branch": ["2", "7"], "q": "А & Б", "page": "3"}
    with read_only(monkeypatch):
        page = reviewer.get(card(project), params, secure=True)
        text = article(page)
    query = "?" + urlencode(params, doseq=True)
    assert listing() + query in text
    target = reverse("policies:installment_confirm", args=[project.pk]) + query
    assert text.count(f'method="post" action="{target}"') == 2
    assert text.count('name="csrfmiddlewaretoken"') == 2
    assert text.count('name="token"') == 2
    assert 'value="approve">Подтвердить запрос' in text
    assert 'value="manual"' in text and 'value="reviewed"' not in text
    assert "Кому по правилу</dt><dd>one@example.org" in text
    assert "Копия</dt><dd>two@example.org" in text
    assert "copy@example.org" not in text and "to@example.org" not in text
    for field in ("subject", "body"):
        assert page.context["confirmation"][field] in text
    for fragment in (
        "только директору, без копий",
        "Кнопка не отправляет письмо",
        "Учебная компания",
        "УЧЕБНЫЙ-77",
        "ДФА-УЧЕБНЫЙ-77",
        "37\u202f150.55 ₽",
        "10.01.2027",
        "27.12.2026",
        "Учебный объект",
        "Краснодар",
        "Вектор",
    ):
        assert fragment in text
    assert 'name="action"' not in text and "История событий" not in text


def test_forward_uses_its_own_to_cc_and_pdf_warning(transfer, client, monkeypatch):
    assert transfer.run()["created"] == 1
    with read_only(monkeypatch):
        text = article(client.get(card(transfer.p), MONTH, secure=True))
    assert "Кому по правилу</dt><dd>to@example.org" in text
    assert "Копия</dt><dd>copy@example.org" in text
    assert "отдельная проверка оригинала PDF" in text
    assert 'value="approve">Подтвердить передачу' in text
    assert "Подтвердить запрос" not in text


def test_no_actions_without_token_or_permission(reviewer, project, monkeypatch):
    with read_only(monkeypatch):
        page = reviewer.get(card(project), MONTH, secure=True)
        ctx = page.context[0].flatten()
        assert ctx["can_confirm_installments"] and ctx["confirmation"]["token"]
        for allowed in (True, False):
            letter = dict(ctx["confirmation"])
            if allowed:
                del letter["token"]
            text = render_to_string(
                TEMPLATE,
                dict(ctx, can_confirm_installments=allowed, confirmation=letter),
                request=page.wsgi_request,
            )
            assert 'name="decision"' not in text and 'name="token"' not in text
            if not allowed:
                assert "ответственный за кластер" in text
                assert "one@example.org" not in text and "two@example.org" not in text
                assert letter["subject"] not in unescape(text)


def test_only_latest_confirmed_mail_and_no_closed_question(reviewer, monkeypatch):
    p = make_payment("ДВЕ-ОТПРАВКИ", status="requested")
    first = make_email(p, "sent", attempts=("sent",), address="latest@example.org")
    older = make_email(p, "sent", attempts=("sent",), address="older@example.org")
    older.sent_at = first.sent_at - timedelta(minutes=5)
    older.save(update_fields=["sent_at"])
    OutboundEmailRecipient.objects.create(
        email=first, recipient_type="cc", address="last-copy@example.org"
    )
    event = opened(p, result="Текст закрытого вопроса")
    event.open = False
    event.checked_at = first.sent_at
    event.save()
    with read_only(monkeypatch):
        page = reviewer.get(card(p), MONTH, secure=True)
        text = article(page)
    assert "Не отправляйте повторно" in text
    assert "Последняя отправка из Flow" in text
    assert "latest@example.org" in text and "last-copy@example.org" in text
    for hidden in (
        "older@example.org",
        "Текст закрытого вопроса",
        "История вопроса",
        "Вопрос закрыт",
        "hidden-body",
        "hidden-html",
        "hidden-error",
        "SMTP",
        "Попытки отправки",
        'name="decision"',
    ):
        assert hidden not in text
