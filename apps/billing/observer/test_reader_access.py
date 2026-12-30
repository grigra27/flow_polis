"""Права просмотра не дают права разбирать вопросы и читать историю писем."""

import pytest
from django.urls import reverse

from ..models import BillyQuestionEvent
from .test_book_rules import pair
from .test_observer import (
    MONTH,
    User,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)
from .test_paid_questions import opened


pytestmark = pytest.mark.django_db


def test_reader_sees_status_without_private_history(client, monkeypatch):
    client.force_login(User.objects.create_user("reader"))
    p = make_payment(status="requested")
    email = make_email(p, "sent", attempts=("sent",), address="hidden@example.test")
    email.subject = "Служебная тема"
    email.save(update_fields=["subject"])
    opened(p, private=True, result="Внутренний комментарий")
    with read_only(monkeypatch):
        for url in (index(), detail(p)):
            page = client.get(url, MONTH | {"scope": "all"}, secure=True)
            assert page.status_code == 200
            html = page.content.decode()
            assert p.policy.policy_number in html
            for hidden in (
                "Служебная тема",
                "hidden@example.test",
                "hidden-body",
                "Учебный сотрудник",
                "Внутренний комментарий",
                "Ближайшие запросы",
                "Адресаты по сроку запроса",
                "Что сделал Билли",
                "Письма в Flow",
                "Взять в работу",
                'name="token"',
                'name="ticket"',
            ):
                assert hidden not in html
        row = page.context["row"]
        assert row.requests == 1
        assert "subject" in row.letters[0].email.get_deferred_fields()
        assert not page.context["timeline"]
        assert not page.context["show_cc"] and not page.context["show_files"]


def test_reader_denied_technical_pages_and_actions(client, monkeypatch):
    client.force_login(User.objects.create_user("reader"))
    p = make_payment()
    pair(p)
    with read_only(monkeypatch):
        assert client.get(reverse("digital_employees:readiness")).status_code == 403
        review = client.get(index(), MONTH | {"recipients": "1"}, secure=True)
        assert review.status_code == 403
        action = client.post(reverse("digital_employees:addresses"), secure=True)
        assert action.status_code == 403
        card = client.get(detail(p), MONTH, secure=True)
        question = card.context["row"].question
        assert question.state == "free" and not question.token and not question.direct
        html = card.content.decode()
        assert "Взять в работу" not in html and 'name="token"' not in html
        assert reverse("digital_employees:question", args=[p.pk]) not in html


def test_revoked_staff_cannot_reuse_signed_question(client):
    actor = User.objects.create_user("operator", is_staff=True)
    client.force_login(actor)
    p = make_payment()
    pair(p)
    question = client.get(detail(p), MONTH, secure=True).context["row"].question
    assert question.token
    actor.is_staff = False
    actor.save(update_fields=["is_staff"])
    assert client.get(detail(p), MONTH, secure=True).status_code == 200
    for endpoint in ("digital_employees:question", "policies:installment_question"):
        result = client.post(
            reverse(endpoint, args=[p.pk]),
            {"action": "take", "token": question.token},
            secure=True,
        )
        assert result.status_code == 403
    assert not BillyQuestionEvent.objects.exists()
