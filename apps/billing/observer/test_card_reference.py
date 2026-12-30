"""Справка по договору в карточке Билли. Только учебные данные."""

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from apps.clients.models import Client
from apps.insurers.models import LeasingManager

from .service import observe_month
from .test_book_rules import pair
from .test_observer import (
    JAN,
    MONTH,
    TODAY,
    admin,
    detail,
    local,
    make_payment,
    read_only,
)
from .test_questions import post, question

pytestmark = pytest.mark.django_db


def test_card_shows_policy_parties_after_action_without_extra_queries(
    admin, monkeypatch, django_assert_num_queries
):
    payment = make_payment(amount="12400.55")
    pair(payment)
    policy = payment.policy
    policy.policyholder = Client.objects.create(client_name="Учебный страхователь")
    policy.leasing_manager = LeasingManager.objects.create(
        branch=policy.branch,
        name="Краткое имя",
        full_name="Полное имя менеджера",
        email="hidden@example.test",
        phone="hidden-phone",
    )
    policy.property_description = "Станок <образец>\nВторой объект"
    policy.save(
        update_fields=["policyholder", "leasing_manager", "property_description"]
    )
    with read_only(monkeypatch):
        html = admin.get(detail(payment), MONTH, secure=True).content.decode()
        _, rows = observe_month(JAN, payment_id=payment.pk, for_display=True)
        saved = rows[0].payment
        with django_assert_num_queries(0):
            assert saved.policy.dfa_number == policy.dfa_number
            assert saved.policy.client.client_name == policy.client.client_name
            card = render_to_string(
                "billing/observer/card_reference.html",
                {"policy": saved.policy, "payment": saved},
            )
    assert html.index("Проверить адреса") < html.index('id="ob-contract"')
    assert html.index('id="ob-contract"') < html.index('id="ob-letters"')
    assert policy.dfa_number in html and policy.client.client_name in html
    assert "12\u202f400.55 ₽" in html and "10.01.2027" in html
    assert 'href="{}"'.format(reverse("policies:detail", args=[policy.pk])) in html
    for value in (
        policy.policyholder.client_name,
        policy.insurer.insurer_name,
        policy.branch.branch_name,
        policy.leasing_manager.full_name,
        "Станок &lt;образец&gt;\nВторой объект",
        "КАСКО",
        "01.07.2026",
        "30.06.2027",
        "1\u202f000\u202f000 ₽",
    ):
        assert value in card and value in html
    assert "Краткое имя" not in html
    assert "hidden@example.test" not in html and "hidden-phone" not in html


def test_missing_data_and_same_policyholder_do_not_invent_values(admin, monkeypatch):
    payment = make_payment(task=False)
    policy = payment.policy
    policy.dfa_number = ""
    policy.save(update_fields=["dfa_number"])
    with read_only(monkeypatch):
        html = admin.get(detail(payment), MONTH, secure=True).content.decode()
    assert "Номер ДФА <strong>не указан</strong>" in html
    assert html.count('class="mgr-info-value">Не указан') == 2
    assert "Совпадает с клиентом" not in html
    policy.policyholder = policy.client
    policy.leasing_manager = LeasingManager.objects.create(
        branch=policy.branch, name="Только фамилия"
    )
    policy.save(update_fields=["policyholder", "leasing_manager"])
    with read_only(monkeypatch):
        html = admin.get(detail(payment), MONTH, secure=True).content.decode()
    assert "Только фамилия" in html and "Совпадает с клиентом" in html
    assert html.count(policy.client.client_name) == 1


def test_departed_question_does_not_show_policy_reference(admin, monkeypatch):
    payment = make_payment()
    payment.alliance_paid = True
    payment.save(update_fields=["alliance_paid"])
    assert post(admin, payment, question(admin, payment).token).status_code == 302
    payment.paid_date = TODAY
    payment.save(update_fields=["paid_date"])
    with read_only(monkeypatch):
        html = admin.get(detail(payment), MONTH, secure=True).content.decode()
    assert "Взнос оплачен" in html and 'id="ob-contract"' not in html
    assert payment.policy.client.client_name not in html
    assert payment.policy.dfa_number not in html
