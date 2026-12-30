"""Проверки 01B. Эти же тесты запускаются на снимке 01 до исправлений."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from ..models import BillingTask
from .test_observer import (
    FORWARD,
    REQUEST,
    MONTH,
    admin,
    local,
    counts,
    detail,
    index,
    make_email,
    make_payment,
    read_only,
    MailAccount,
    OutboundEmail,
    EmailDeliveryAttempt,
)

pytestmark = pytest.mark.django_db
CLOSED = "Счёт передан в лизинг. Действий по счёту нет"


def mail(payment, status, *, attempts=None, kind=REQUEST, **kwargs):
    if attempts is None:
        attempts = (status,) if status in ("sent", "sending", "failed") else ()
    email = make_email(payment, status, attempts=attempts, kind=kind, **kwargs)
    now = timezone.now()
    OutboundEmail.objects.filter(pk=email.pk).update(
        sending_started_at=now if attempts else None,
        failed_at=now if status == "failed" else None,
    )
    email.delivery_attempts.filter(status="sent").update(
        provider_response="smtp sent count: 1"
    )
    return email


@pytest.mark.parametrize(
    "first,second,unknown",
    [
        ("queued", "queued", False),
        ("queued", "sending", True),
        ("sent", "queued", False),
        ("sent", "sent", False),
        ("sending", "sending", True),
        ("sent", "sending", True),
    ],
)
@pytest.mark.parametrize("kind", [REQUEST, FORWARD])
def test_duplicate(first, second, unknown, kind, admin, monkeypatch):
    payment = make_payment()
    mail(payment, first, kind=kind)
    mail(payment, second, kind=kind)
    with read_only(monkeypatch):
        page = admin.get(index(), MONTH | {"scope": "all"})
        card = admin.get(detail(payment), MONTH)
    row = card.context["row"]
    print(first, second, kind, counts(page), row.state, row.issues)
    assert counts(page) == (1, 1, 0, 1)
    assert sum("Риск дубля" in issue for issue in row.issues) == 1
    assert (row.state == "unknown") == unknown
    assert (
        "Риск дубля" in page.content.decode() and "Риск дубля" in card.content.decode()
    )
    if unknown:
        assert "Итог неизвестен" in page.content.decode()
        assert f"{len(row.issues)} замечан" in page.content.decode()
    prompt = (
        "Второе письмо отправили намеренно?"
        if first == second == "sent"
        else "Все эти отправки были нужны?"
    )
    for response in (page, card):
        assert prompt in response.content.decode()
    html = card.content.decode()
    assert "Да, все отправки были нужны" in html and "Нет, это ошибочный повтор" in html
    assert "заблокирует дальнейшую автоматическую отправку" in html
    assert 'value="later"' not in html and "Разобраться завтра" not in html
    assert "Сверьте получателей и время" in card.content.decode()
    assert "Повторно ничего не отправляйте." in card.content.decode()


def test_finished_scope_is_invoice_not_payment(admin):
    payment = make_payment(status="sent_to_leasing")
    mail(payment, "sent")
    mail(payment, "sent", kind=FORWARD)
    response = admin.get(index(), MONTH | {"scope": "all"})
    card = admin.get(detail(payment), MONTH)
    assert counts(response) == (1, 1, 0, 0)
    assert "Доставка не подтверждена" in response.content.decode()
    assert "Отправка не подтверждает доставку." in card.content.decode()
    assert card.context["row"].proposal == CLOSED
    assert "По счёту больше ничего делать не нужно" in card.content.decode()
    for text in (response.content.decode(), card.content.decode()):
        assert (
            "Счёт отправлен в Альянс" in text
            and text.count("Повторно не отправляйте") == 1
            and "получение копии" not in text
            and "Проверить оплату" not in text
        )


def test_two_successes_same_id(admin):
    payment = make_payment(status="requested")
    mail(payment, "sent", attempts=("sent", "sent"))
    row = admin.get(detail(payment), MONTH).context["row"]
    assert row.requests == 1
    assert any("несколько успешных попыток" in i for i in row.issues)
    assert not any("Риск дубля" in i for i in row.issues)


@pytest.mark.parametrize(
    "case", ["other-provider", "missing-proof", "misleading-text", "zero-count"]
)
def test_success_not_always_smtp(case, admin):
    payment = make_payment(status="requested")
    email = mail(payment, "sent")
    if case == "other-provider":
        MailAccount.objects.update(provider="other")
    else:
        email.delivery_attempts.update(
            provider_response={
                "missing-proof": "",
                "misleading-text": "opaque smtp sent count: 1 debug",
                "zero-count": "smtp sent count: 0",
            }[case]
        )
    response = admin.get(detail(payment), MONTH)
    row = response.context["row"]
    assert row.requests == 0 and row.issues
    text = response.content.decode()
    assert (
        "есть отметка об успехе, отправка не подтверждена" in text
        and "· письмо отправлено" not in text
    )
    assert "opaque" not in text and "smtp sent count" not in text


@pytest.mark.parametrize(
    "case,expected",
    [
        ("no-attempt", "нет завершённой попытки"),
        ("no-sent-at", "нет даты отправки"),
        ("disagree", "время отправки расходится"),
        ("no-start", "нет времени начала"),
        ("no-finish", "нет времени завершения"),
        ("start-disagrees", "время начала расходится"),
        ("reverse", "раньше начала"),
    ],
)
def test_inconsistent_dates(case, expected, admin):
    payment = make_payment(status="requested")
    email = mail(payment, "sent")
    if case == "no-attempt":
        email.delivery_attempts.all().delete()
    elif case == "no-sent-at":
        OutboundEmail.objects.update(sent_at=None)
    elif case == "disagree":
        OutboundEmail.objects.update(sent_at=timezone.now() + timedelta(seconds=1))
    elif case == "no-start":
        email.delivery_attempts.update(started_at=None)
    elif case == "no-finish":
        email.delivery_attempts.update(finished_at=None)
    elif case == "start-disagrees":
        OutboundEmail.objects.update(
            sending_started_at=timezone.now() - timedelta(seconds=1)
        )
    else:
        email.delivery_attempts.update(
            finished_at=timezone.now() - timedelta(seconds=1)
        )
    card = admin.get(detail(payment), MONTH)
    row = card.context["row"]
    assert row.issues and expected in card.content.decode().lower()
    assert row.requests == int(case not in ("no-attempt", "no-finish"))
    assert row.proposal == "Сверить исключения вручную"


@pytest.mark.parametrize(
    "message", ["550 recipient rejected", "smtp sent count: 1", "timeout", ""]
)
def test_failed_attempt_ambiguous(message, admin):
    payment = make_payment()
    email = mail(payment, "failed")
    email.delivery_attempts.update(error_message=message, provider_response=message)
    response = admin.get(detail(payment), MONTH)
    row = response.context["row"]
    assert row.state == "unknown" and row.requests == 0
    text = response.content.decode()
    assert (
        "итог неизвестен" in text.lower()
        and "почтовая служба отклонила письмо" not in text.lower()
    )
    assert "повтор" not in row.proposal.lower()
    if message:
        assert message not in text


def test_no_attempt_preparation(admin):
    payment = make_payment()
    mail(payment, "failed", attempts=())
    card = admin.get(detail(payment), MONTH)
    assert "Сбой подготовки" in card.content.decode()
    OutboundEmail.objects.update(sending_started_at=timezone.now())
    assert admin.get(detail(payment), MONTH).context["row"].state == "unknown"


def test_missing_type_is_incomplete(admin, monkeypatch):
    payment = make_payment()
    ContentType.objects.filter(app_label="billing", model="billingtask").delete()
    ContentType.objects.clear_cache()
    with read_only(monkeypatch):
        page = admin.get(index(), MONTH)
        card = admin.get(detail(payment), MONTH)
    assert counts(page) == (1, 1, 0, 1)
    assert "не удалось проверить письма по задаче" in card.content.decode().lower()
    assert "Связанных писем в Flow нет" not in card.content.decode()


def test_cache_and_id_after_change_of_user(client, settings, monkeypatch):
    payment = make_payment()
    existing = detail(payment)
    payment.pk += 10000
    missing = detail(payment)
    first = User.objects.create_user("first", is_staff=True)
    ordinary = User.objects.create_user("ordinary")
    inactive = User.objects.create_user("off", is_active=False, is_staff=True)
    for user, status in [
        (first, 200),
        (ordinary, 200),
        (inactive, 302),
        (None, 302),
        (first, 200),
        (first, 404),
    ]:
        client.logout()
        if user:
            client.force_login(user)
        settings.DIGITAL_EMPLOYEES_ENABLED = status != 404
        with read_only(monkeypatch):
            for url in (existing, missing, index()):
                response = client.get(url, MONTH)
                code = 404 if url == missing and status == 200 else status
                assert response.status_code == code
                assert (
                    "no-store" in response["Cache-Control"]
                    and "private" in response["Cache-Control"]
                )
                assert (payment.policy.policy_number in response.content.decode()) == (
                    code == 200
                )
                assert client.post(url).status_code == 405


@pytest.mark.parametrize(
    "case,expected",
    [
        (
            "forwarded",
            "Повторно не отправляйте",
        ),
        ("duplicate", "Второе письмо отправили намеренно?"),
        ("unknown", "Письмо действительно ушло?"),
        (
            "pending",
            "Кому в страховой компании направить запрос счёта?",
        ),
        ("marked", "Сверьте статус задачи"),
        ("archived", "Месяц в архиве"),
        ("missing", "Почему нет задачи по взносу?"),
    ],
)
def test_next_step_with_multiple_addresses(case, expected, admin, monkeypatch):
    payment = make_payment(
        task=case != "missing",
        status="to_request" if case == "pending" else "sent_to_leasing",
    )
    insurer = payment.policy.insurer
    insurer.email_primary = "a@insurer.example"
    insurer.email_secondary = "b@insurer.example"
    insurer.save(update_fields=["email_primary", "email_secondary"])
    if case in ("forwarded", "duplicate", "archived"):
        mail(payment, "sent", kind=FORWARD)
    if case == "duplicate":
        mail(payment, "sent", kind=FORWARD)
    if case == "unknown":
        mail(payment, "sending", kind=FORWARD)
    if case == "archived":
        period = payment.billing_task.period
        period.status = period.STATUS_ARCHIVED
        period.save(update_fields=["status"])

    with read_only(monkeypatch):
        page = admin.get(index(), MONTH | {"scope": "all"})
        card = admin.get(detail(payment), MONTH)
    row = card.context["row"]
    warning = "У страховщика несколько адресов. Адресат не подтверждён."
    assert warning in row.issues and warning in card.content.decode()
    if case == "forwarded":
        assert counts(page) == (1, 1, 0, 1)
        assert (row.state, row.requests, row.forwards) == ("forwarded", 0, 1)
        assert row.issues == [warning] and "Для сведения" in page.content.decode()
        assert "Уточнять прежний адрес страховщика не нужно" in card.content.decode()
        assert row.proposal == "Сверить исключения вручную"
    for response in (page, card):
        text = response.content.decode()
        assert expected in text
        if case == "forwarded":
            assert text.count("Повторно не отправляйте") == 1
        assert ("Кому в страховой компании направить запрос счёта?" in text) == (
            case == "pending"
        )
    assert row.guidance.question == page.context["page"][0].guidance.question
    assert row.guidance.action in card.content.decode()
    if case == "unknown":
        assert "Не отправляйте письмо повторно" in row.guidance.action
    if case == "marked":
        assert "До проверки ничего не отправляйте" in row.guidance.action


@pytest.mark.parametrize(
    "status,kind,label",
    [
        ("requested", REQUEST, "Запрос отправлен"),
        ("sent_to_leasing", FORWARD, "Счёт отправлен в Альянс"),
        ("sent_to_leasing", None, "Есть отметка, отправка не подтверждена"),
    ],
)
def test_staff_facing_history(admin, monkeypatch, status, kind, label):
    from django.template.loader import render_to_string

    payment = make_payment(status=status)
    if kind:
        mail(payment, "sent", kind=kind)
    with read_only(monkeypatch):
        page = admin.get(index(), MONTH | {"scope": "all"})
        card = admin.get(detail(payment), MONTH)
        row = card.context["row"]
        text = render_to_string(
            "billing/observer/history.html",
            dict(row=row, timeline=card.context["timeline"]),
        )
        assert page.context["page"][0].label == row.label == label
        assert label in page.content.decode() and label in card.content.decode()
        assert "Билли не проверяет" not in card.content.decode()
        if kind:
            assert "Письмо отправлено." in text
            assert "Отправка не подтверждает доставку." in card.content.decode()
            assert "Попытка № 1 · письмо отправлено" in text
        else:
            assert not row.requests and not row.forwards
            assert "Связанных писем в Flow нет" in text
            assert "без подтверждения отправки" in card.content.decode()
        for word in ("SMTP", "IMAP", "INBOX", "Message-ID", "допуск"):
            assert (
                word not in text
                and word not in page.content.decode()
                and word not in card.content.decode()
            )


def test_copy_warning_only_for_visible_forward_copy(admin, monkeypatch):
    from .test_observer import OutboundEmailRecipient, User

    payment = make_payment(status="sent_to_leasing")
    email = mail(payment, "sent", kind=FORWARD)
    OutboundEmailRecipient.objects.create(
        email=email, recipient_type="cc", address="copy@example.org"
    )
    owner = User.objects.create_superuser("editor")
    for privileged in (False, True):
        if privileged:
            admin.force_login(owner)
        with read_only(monkeypatch):
            html = admin.get(detail(payment), MONTH).content.decode()
            assert ("copy@example.org" in html) == privileged
            assert ("получение копии" in html) == privileged
            assert html.lower().count("повторно") == 1
