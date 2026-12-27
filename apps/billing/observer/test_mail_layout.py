"""Сопоставление писем в карточке Билли. Только учебная история Flow."""

import pytest
from django.template.loader import render_to_string

from .test_observer import (
    FORWARD,
    MONTH,
    OutboundEmailAttachment,
    OutboundEmailRecipient,
    User,
    admin,
    detail,
    local,
    make_email,
    make_payment,
)

pytestmark = pytest.mark.django_db


def test_compare_same_operation_without_fetching_hidden_fields(
    admin, django_assert_num_queries
):
    user = User.objects.create_superuser("mail-viewer", first_name="Оператор")
    admin.force_login(user)
    p = make_payment(status="sent_to_leasing")
    make_email(p, "sent", attempts=("sent",), address="first@example.org")
    make_email(p, "sent", kind=FORWARD, attempts=("sent",), address="other@example.org")
    second = make_email(
        p, "sent", attempts=("sent",), address="second@example.org", author=user
    )
    for role in ("cc", "bcc"):
        OutboundEmailRecipient.objects.create(
            email=second, recipient_type=role, address=f"{role}@copy.example"
        )
    OutboundEmailAttachment.objects.create(
        email=second, original_filename="Счёт.pdf", file="hidden.pdf"
    )
    card = admin.get(detail(p), MONTH)
    row = card.context["row"]
    with django_assert_num_queries(0):
        html = render_to_string(
            "billing/observer/history.html",
            dict(row=row, show_cc=True, show_files=True),
        )
        limited = render_to_string("billing/observer/history.html", dict(row=row))
    assert 'id="ob-letters" open' in html
    assert html.count('<article class="ob-mail">') == 3
    assert html.count('<details class="ob-mail-attempts">') == 3
    assert html.count("ob-mail-compare") == 1
    assert html.index("first@") < html.index("second@") < html.index("other@")
    assert "Оператор" in html and "Счёт.pdf" in html and "cc@copy.example" in html
    assert "Счёт.pdf" not in limited and "@copy.example" not in limited
    assert "bcc@copy.example" not in html and "hidden.pdf" not in html
    assert "hidden-body" not in html and "hidden-response" not in html


def test_unconfirmed_status_does_not_claim_delivery(admin):
    p = make_payment(status="requested")
    make_email(p, "sent")
    html = admin.get(detail(p), MONTH).content.decode()
    card = html.split('<article class="ob-mail">')[1].split("</article>")[0]
    assert "Отправка не подтверждена." in card and "Письмо отправлено." not in card
    assert "Не отправляйте повторно." in card and 'href="#ob-history"' in card
    assert "Отметка ·" in card


def test_empty_history_and_missing_source_are_distinct():
    template = "billing/observer/history.html"
    empty = render_to_string(template, {"row": {"source_available": True}})
    missing = render_to_string(template, {"row": {"source_available": False}})
    assert (
        'id="ob-letters" open' not in empty and "Связанных писем в Flow нет." in empty
    )
    assert 'id="ob-letters" open' in missing and "Не удалось загрузить" in missing
    assert "Связанных писем в Flow нет." not in missing
