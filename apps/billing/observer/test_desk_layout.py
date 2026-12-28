from datetime import date

import pytest

from .test_addresses import reviewer
from .test_book_rules import pair
from .test_observer import (
    MONTH,
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db


def test_worklist_first_and_logos_on_each_screen(reviewer, monkeypatch):
    payment = make_payment(due=date(2027, 1, 29))
    make_payment("NEXT", due=date(2027, 2, 3))
    insurer = pair(payment)
    branch = payment.policy.branch
    insurer.logo = "training/insurer.svg"
    branch.logo = "training/branch.svg"
    insurer.save(update_fields=["logo"])
    branch.save(update_fields=["logo"])
    with read_only(monkeypatch):
        desk, card, recipients = [
            reviewer.get(url, params, secure=True).content.decode()
            for url, params in (
                (index(), MONTH),
                (detail(payment), MONTH),
                (index(), MONTH | {"recipients": "1"}),
            )
        ]
    for screen in (desk, card, recipients):
        assert "Без отправки писем" in screen
        assert "training/insurer.svg" in screen and insurer.insurer_name in screen
        assert "training/branch.svg" in screen and branch.branch_name in screen
    assert "Уточните, кому отправить запрос." in recipients
    assert "Пока только в плане" in recipients
    assert desk.index('class="bd-months"') < desk.index('id="ob-worklist"')
    assert desk.index('id="ob-worklist"') < desk.index('id="bd-plan"')
    assert 'href="#bd-plan"' in desk and 'href="#ob-worklist"' in desk
    assert 'id="addresses"' not in desk and 'href="#addresses"' not in desk
    assert 'id="addresses"' in card and 'name="payment"' in card
    assert 'id="ob-question"' in card and "Результат проверки ответа" not in card
    assert "Кому в страховой компании направить запрос счёта?" in card
    for screen in (desk, recipients):
        assert ">Страховщик и филиал</th>" not in screen
        assert ">Страховщик</th>" in screen and ">Филиал</th>" in screen


def test_staff_card_does_not_assume_no_review(admin, monkeypatch):
    payment = make_payment(status="requested")
    make_email(payment, "sent", attempts=("sent",))
    with read_only(monkeypatch):
        response = admin.get(detail(payment), MONTH, secure=True)
        text = response.content.decode()
    assert not response.context["one_reply"]
    assert "Письмо отправлено" in text
    assert "Результат проверки ответа здесь не показан." in text
    assert "Ответ не проверен" not in text
    assert "Отправка не подтверждает доставку." in text
    assert "insurer-logo-placeholder" in text and "branch-logo-placeholder" in text
    assert payment.policy.insurer.insurer_name in text
    assert payment.policy.branch.branch_name in text
    assert "recipients=1" not in text
