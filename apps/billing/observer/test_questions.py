"""Staff questions use live Flow observations and synthetic data, never delivery."""
from datetime import date

import pytest
from django.test import Client
from django.urls import reverse

from ..models import BillyQuestionEvent as Event
from . import one_case, one_invoice
from .test_book_rules import pair, route
from .test_invoice_list import signed_payment
from .test_observer import (
    MONTH,
    TODAY,
    User,
    OutboundEmail,
    BillingTask,
    BillingTaskEvent,
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db


def post(client, p, token, action="take", result="", **kwargs):
    url = reverse("digital_employees:question", args=[p.pk])
    return client.post(
        url + "?period=2027-01&handler=mine&scope=help",
        dict(action=action, token=token, result=result, **kwargs),
        secure=True,
    )


def question(client, p):
    response = client.get(detail(p), MONTH, secure=True)
    assert response.status_code == 200
    q = (
        response.context["row"].question
        if "row" in response.context
        else response.context["question"]
    )
    if q and q.token:
        assert response["Referrer-Policy"] == "strict-origin"
    return q


def test_claim_repeat_correct_address_then_status_and_ownership(admin, monkeypatch):
    p = make_payment()
    pair(p)
    user = User.objects.create_user("other", is_staff=True)
    BillingTask.objects.filter(pk=p.billing_task.pk).update(responsible=user)
    tasks = list(BillingTask.objects.values())
    other = Client()
    other.force_login(user)
    q, sibling = question(admin, p), question(other, p)
    assert q.state == sibling.state == "free"
    response = post(admin, p, q.token)
    assert (
        response.status_code == 302
        and "handler=mine" in response.url
        and response.url.endswith("#question")
    )
    assert post(other, p, sibling.token).status_code == 409
    assert post(admin, p, q.token).status_code == 409
    assert question(other, p).state == "other" and not question(other, p).token
    mine = question(admin, p)
    assert mine.state == "mine" and mine.holder == "demo"
    assert post(other, p, mine.token, "return", "подмена").status_code == 403
    assert post(admin, p, mine.token, "return", "а" * 1001).status_code == 400
    assert post(admin, p, mine.token, "return", "Проверил.").status_code == 302
    assert post(admin, p, mine.token, "return", "Дубль").status_code == 409
    same = question(admin, p)
    item = same.history[0]
    assert (
        same.state == "mine" and item["open"] and "остаётся открытым" in item["outcome"]
    )
    assert (
        item["result"] == "Проверил."
        and item["checked_at"]
        and item["since"] == mine.since
    )
    route(p, "email_primary")
    # An independent discrepancy replaces the resolved address question.
    task = BillingTask.objects.filter(pk=p.billing_task.pk)
    task.update(status=BillingTask.STATUS_REQUESTED)
    assert question(admin, p).title == mine.title
    assert (
        post(admin, p, same.token, "return", "Исправил правило СК").status_code == 302
    )
    next_q = question(admin, p)
    assert next_q.state == "free" and "статус" in next_q.title
    assert (
        not next_q.history[0]["open"]
        and "другой вопрос" in next_q.history[0]["outcome"]
    )
    assert post(other, p, question(other, p).token).status_code == 302
    before = question(other, p)
    task.update(status=BillingTask.STATUS_TO_REQUEST)
    with read_only(monkeypatch):
        assert question(other, p).state == "mine"
        listed = other.get(index(), MONTH | {"handler": "mine"}, secure=True)
        assert listed.context["page"][0].question.state == "mine"
        assert (
            admin.get(index(), MONTH | {"handler": "free"}, secure=True)
            .context["page"]
            .paginator.count
            == 0
        )
    assert post(other, p, before.token, "return", "Уточнил статус").status_code == 302
    done = question(admin, p)
    assert done.state == "done" and not done.token and len(done.history) == 3
    assert "Срок запроса" in done.history[0]["next_step"]
    assert list(BillingTask.objects.values()) == tasks
    assert not BillingTaskEvent.objects.exists() and not OutboundEmail.objects.exists()
    assert list(
        Event.objects.order_by("version").values_list("version", flat=True)
    ) == [1, 2, 3, 4, 5]


def test_access_csrf_stale_reason_and_filters(admin, settings):
    p = make_payment()
    pair(p)
    second = make_payment("Другой")
    token = question(admin, p).token
    url = reverse("digital_employees:question", args=[p.pk])
    assert admin.get(url, secure=True).status_code == 405
    assert post(admin, p, token + "x").status_code == 403
    assert post(admin, second, token).status_code == 403
    assert post(admin, p, token, "return", "не мой").status_code == 403
    disabled = Client(enforce_csrf_checks=True)
    disabled.force_login(User.objects.get(username="demo"))
    assert post(disabled, p, token).status_code == 403
    for user in (
        User.objects.create_user("reader"),
        User.objects.create_user("off", is_active=False, is_staff=True),
    ):
        other = Client()
        other.force_login(user)
        assert post(other, p, token).status_code == 403
    settings.DIGITAL_EMPLOYEES_ENABLED = False
    assert post(admin, p, token).status_code == 404
    settings.DIGITAL_EMPLOYEES_ENABLED = True
    rule = route(p, "email_primary", payment=p.pk)
    assert post(admin, p, token).status_code == 409
    assert not Event.objects.exists() and not question(admin, p)
    rule.status = "revoked"
    rule.save(update_fields=["status"])
    assert post(admin, p, question(admin, p).token).status_code == 302
    for handler, want in [("mine", [p.pk]), ("free", [second.pk])]:
        result = admin.get(index(), MONTH | {"handler": handler}, secure=True)
        assert [r.payment.pk for r in result.context["page"]] == want
        assert (
            dict((key, n) for key, _, n in result.context["attention_counters"])[
                "addresses"
            ]
            == 1
        )


def test_paid_with_open_tab_is_closed_without_a_comment(
    admin, django_capture_on_commit_callbacks
):
    p = make_payment()
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    assert post(admin, p, question(admin, p).token).status_code == 302
    before = question(admin, p)
    p.paid_date = TODAY
    with django_capture_on_commit_callbacks(execute=True):
        p.save(update_fields=["paid_date"])
    desk = admin.get(index(), MONTH | {"handler": "mine"}, secure=True)
    assert not desk.context["page"].object_list
    assert not desk.context["departed_questions"]
    assert question(admin, p).state == "done"
    assert not question(admin, p).token
    assert question(admin, p).history[0]["automatic"]
    other = Client()
    other.force_login(User.objects.create_user("other", is_staff=True))
    assert other.get(detail(p), MONTH, secure=True).status_code == 404
    assert post(admin, p, before.token, "return", "").status_code == 302
    q = question(admin, p)
    assert q.state == "done" and "16.12.2026" in q.history[0]["outcome"]
    assert not admin.get(index(), MONTH, secure=True).context["departed_questions"]


def test_duplicate_and_another_cause_do_not_disappear_on_return(admin):
    p = make_payment(status="requested")
    for _ in range(2):
        make_email(p, "sent", attempts=("sent",))
    assert post(admin, p, question(admin, p).token).status_code == 302
    current = question(admin, p)
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    assert post(admin, p, current.token, "return", "Закрыть вручную").status_code == 302
    updated = question(admin, p)
    assert updated.state == "mine" and updated.history[0]["open"]
    assert "Второе письмо отправили намеренно?" in updated.history[0]["next_step"]
    assert OutboundEmail.objects.count() == 2


def test_hidden_invoice_history_and_immutable_private_question(
    client, monkeypatch, tmp_path
):
    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(one_case.ENV, "synthetic")
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    user = User.objects.create_superuser("private-reviewer")
    client.force_login(user)
    p = signed_payment(user, "TEST", ledger).content_object.payment_schedule
    q = question(client, p)
    assert q.state == "free" and post(client, p, q.token).status_code == 302
    current = question(client, p)
    assert (
        post(client, p, current.token, "return", "Личные сведения").status_code == 302
    )
    assert question(client, p).state == "mine"
    # The ordinary timeline already names the sender. Use a marker
    # unique to the private claim to distinguish it from that history.
    Event.objects.filter(payment_id=p.pk).update(owner_name="PrivateClaimOwner")
    assert question(client, p).holder == "PrivateClaimOwner"
    client.force_login(User.objects.create_user("staff", is_staff=True))
    assert question(client, p) is None
    for page in (
        client.get(index(), MONTH, secure=True),
        client.get(detail(p), MONTH, secure=True),
    ):
        text = page.content.decode()
        assert (
            "Личные сведения" not in text
            and "PrivateClaimOwner" not in text
            and "Предварительно совпадает" not in text
        )


def test_no_reason_has_safe_default(admin, monkeypatch):
    from . import guidance

    original = guidance.annotate

    def without_category(row, *args, **kwargs):
        original(row, *args, **kwargs)
        row.question_reasons = []

    monkeypatch.setattr(guidance, "annotate", without_category)
    p = make_payment()
    assert post(admin, p, question(admin, p).token).status_code == 302
    mine = question(admin, p)
    assert mine.title and mine.history == ()
    assert post(admin, p, mine.token, "return", "Требует проверки").status_code == 302
    current = question(admin, p)
    assert current.state == "mine" and "?." not in current.history[0]["next_step"]
