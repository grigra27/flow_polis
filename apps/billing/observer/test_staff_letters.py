"""Compare both Billy letters directly with the employee templates, no delivery."""
from html import unescape
import re

import pytest

from .test_confirmation import approve
from django.utils.html import escape

from ..mail_builders import (
    build_alliance_forward_email_payload,
    build_insurer_request_email_payload,
)
from . import pilot_letters, scheduled_drafts
from .one_contract import Closed, sha
from .test_forward_original import transfer, case, binding, forward_rule
from .test_observer import detail, local, make_payment, MONTH
from .test_scheduled_drafts import queue

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "kind, build",
    [
        ("request", build_insurer_request_email_payload),
        ("forward", build_alliance_forward_email_payload),
    ],
)
def test_employee_visible_values_and_one_signature(kind, build):
    payment = make_payment()
    unsafe = 'Автомобиль <img src=x> "А" & спецтехника'
    payment.policy.property_description = unsafe
    payment.policy.save(update_fields=["property_description"])
    standard = build(payment.billing_task, [])
    letter = pilot_letters.staff_letter(standard, kind)
    assert letter == dict(
        subject=standard["subject"],
        body=standard["body_text"],
        body_html=standard["body_html"],
    )
    html = letter["body_html"]
    # Decode only after removing the tags produced by BillingTask. Field markup is escaped.
    visible = unescape(re.sub(r"</?strong>", "", html.replace("<br>", "\n")))
    assert visible == letter["body"]
    assert unsafe not in html and str(escape(unsafe)) in html
    assert visible.count(pilot_letters.SIGN_OFF) == 1 and visible.endswith(
        pilot_letters.SIGN_OFF
    )
    assert f"Номер полиса: <strong>{payment.policy.policy_number}</strong>" in html
    assert "<strong>29 400,00 руб.</strong>" in html
    if kind == "forward":
        assert "<strong>ДОГОВОР СТРАХОВАНИЯ</strong>" in html
        assert "<strong>ПЛАТЁЖ</strong>" in html
    for token in (
        "[ТЕСТ БИЛЛИ]",
        "Не оплачивать",
        "Код запроса",
        "Рабочий маршрут",
        "@",
    ):
        assert token not in str(letter)
    with pytest.raises(Closed):
        pilot_letters.staff_letter(dict(standard, body_html=html + "<br>Подпись"), kind)


def test_request_card_and_de35_retain_html_without_recipients(queue, client):
    q = queue
    client.force_login(q.owner)
    q.save()
    q.approve()
    first = q.run("draft_list")["ready"][0]
    payment = next(p for p in (q.a, q.b) if p.pk == first["payment"])
    actual = q.run("draft_reserve", first)
    assert set(actual) == {"case", "subject", "body", "body_html"}
    assert actual["body_html"] == payment.billing_task.build_letter_html()
    response = client.get(
        detail(payment), {"period": payment.due_date.strftime("%Y-%m")}, secure=True
    )
    html = response.content.decode()
    assert actual["body_html"] in html
    assert "Gmail директора, без копий" in html
    assert "Gmail" not in actual["body_html"]


def test_forward_card_and_commit_match_employee_template(transfer, client):
    c = transfer
    c.run()
    approve(client, c.p, "forward")
    ticket, text, *_ = c.snap()
    standard = build_alliance_forward_email_payload(c.p.billing_task, [])
    assert text == dict(
        subject=standard["subject"],
        body=standard["body_text"],
        body_html=standard["body_html"],
    )
    html = client.get(detail(c.p), MONTH, secure=True).content.decode()
    assert text["body_html"] in html
    assert "Gmail директора, без копий" in html
    assert "Gmail" not in text["body_html"]
    assert ticket["target"]["private"]["sender_sha256"] == sha(
        "online@on-linebroker.ru"
    )
    assert pilot_letters.PROFILE == "billy_service"
    for altered in (
        dict(profile="personal_chatgpt"),
        dict(sender_sha256=sha("other@training.example")),
    ):
        with pytest.raises(Closed):
            pilot_letters.validate(dict(c.cfg, **altered))


def test_old_claim_remains_readable_and_blocks_new_profile(queue):
    q = queue
    q.save()
    q.approve()
    pending = q.run("draft_list")["ready"]
    old = pending[0]
    book = scheduled_drafts._book(old["payment"])
    v1 = "f" * 64
    scheduled_drafts._save(book, "start", v1, gmail=q.cfg["gmail_sha256"])
    scheduled_drafts._save(book, "result", v1, receipt="c" * 64)
    prior = [book.path(k).read_bytes() for k in ("start", "result")]
    assert scheduled_drafts.state(book, v1) == "created"
    assert q.run("draft_reserve", old) == {}
    assert q.run("draft_list") == dict(ready=[pending[1]], held=1)
    assert prior == [book.path(k).read_bytes() for k in ("start", "result")]
