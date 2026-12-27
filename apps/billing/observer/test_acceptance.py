"""Независимый протокол 16.12.2026. Ожидания заданы вручную, один стенд на ID."""
from datetime import UTC, date, datetime, timedelta

import pytest
from django.contrib.auth.models import Permission, User
from django.utils import timezone

from ..models import BillingPeriod, BillingTask, BillingTaskEvent
from . import views
from .test_observer import (
    FORWARD,
    MONTH,
    Insurer,
    OutboundEmail,
    OutboundEmailAttachment,
    OutboundEmailRecipient,
    PaymentSchedule,
    Policy,
    admin,
    counts,
    detail,
    index,
    local,
    make_payment,
    read_only,
    supply_data_reply,
)
from .test_regressions import CLOSED, mail

pytestmark = pytest.mark.django_db
DUE = date(2027, 1, 14)
TODAY = date(2026, 12, 20)


def sample(number="А-1", city="Пермь", **kwargs):
    payment = make_payment(number, city, **kwargs)
    PaymentSchedule.objects.filter(pk=payment.pk).update(
        year_number=2, installment_number=1
    )
    return payment


def setup_graph(case):
    due = {
        2: date(2027, 1, 15),
        3: date(2027, 1, 2),
        4: date(2027, 1, 3),
        5: date(2027, 1, 4),
        6: date(2027, 1, 1),
        7: date(2028, 3, 14),
        8: date(2027, 3, 14),
        9: date(2028, 2, 29),
    }.get(case, DUE)
    city = {
        2: " МОСКВА ",
        3: "санкт-петербург",
        4: "Псков",
        10: "Москва",
        17: "Москва",
        19: "Псков",
    }.get(case, "Пермь")
    status = (
        "requested"
        if case in (13, 25, 29, 33)
        else "sent_to_leasing"
        if case in (26, 36, 39)
        else "to_request"
    )
    p = sample(
        city=city,
        due=due,
        status=status,
        period=case != 20,
        task=case not in (11, 14, 16, 18, 20, 21),
    )
    if case in (10, 11):
        PaymentSchedule.objects.update(
            year_number=1, installment_number=3 if case == 10 else 1
        )
    if case == 12:
        PaymentSchedule.objects.update(paid_date=date(2026, 12, 19))
    if case == 13:
        Policy.objects.update(broker_participation=False)
    if case == 14:
        Policy.objects.update(policy_active=False)
    if 15 <= case <= 19:
        Policy.objects.update(
            dfa_active=case == 19,
            dfa_deactivation_date={
                15: date(2027, 1, 13),
                16: DUE,
                17: date(2027, 1, 15),
                19: date(2027, 1, 13),
            }.get(case),
        )
    if case == 20:
        sample("А-2", "Москва", due=due, period=False)
    if case == 21:
        BillingPeriod.objects.update(status="archived")
    if case == 22:
        BillingTask.objects.update(
            period=BillingPeriod.objects.create(year=2027, month=2),
            invoice_request_deadline=date(2027, 1, 18),
        )
    if case == 23:
        BillingTask.objects.update(invoice_request_deadline=date(2026, 12, 30))
    if case == 24:
        # Имитируем историческую коллизию, которую форма сейчас не разрешает.
        PaymentSchedule.objects.bulk_create(
            [
                PaymentSchedule(
                    policy=p.policy,
                    year_number=2,
                    installment_number=2,
                    due_date=DUE,
                    amount=29400,
                    insurance_sum=1000000,
                )
            ]
        )
    if case == 40:
        sample("А-2", "Москва", due=due, task=False)
        paid = sample("А-3", "Псков", due=due)
        PaymentSchedule.objects.filter(pk=paid.pk).update(paid_date=TODAY)
    return p, {"period": due.strftime("%Y-%m")}


def setup_history(case, p, monkeypatch):
    if case in (25, 26, 29):
        BillingTaskEvent.objects.create(
            task=p.billing_task,
            event_type="status_changed",
            old_status="to_request",
            new_status=p.billing_task.status,
            user=User.objects.get(username="demo"),
        )
    if case in (26, 27, 35, 36):
        first = mail(p, "sent")
    if case == 28:
        mail(p, "draft")
        mail(p, "cancelled")
    if case == 29:
        mail(p, "queued")
    if case == 30:
        mail(p, "failed", attempts=())
    if case == 31:
        mail(p, "failed").delivery_attempts.update(
            error_message="synthetic connection closed"
        )
    if case == 32:
        supply_data_reply(monkeypatch, mail(p, "failed"))
        mail(p, "draft")
    if case == 33:
        mail(p, "sending")
    if case == 34:
        user = User.objects.get(username="demo")
        user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="communications",
                codename__in=["view_outboundemail", "view_outboundemailattachment"],
            )
        )
        email = mail(p, "sent", attempts=("failed", "sent"))
        supply_data_reply(monkeypatch, email)
        OutboundEmailRecipient.objects.create(
            email=email, address="second@insurer.example"
        )
        for n in (1, 2):
            OutboundEmailAttachment.objects.create(
                email=email, original_filename=f"Счёт-{n}.pdf", file=f"private-{n}.pdf"
            )
    if case == 35:
        later = timezone.now() + timedelta(seconds=61)
        second = mail(p, "sent")
        OutboundEmail.objects.filter(pk=second.pk).update(
            created_at=later, sending_started_at=later, sent_at=later
        )
        second.delivery_attempts.update(started_at=later, finished_at=later)
    if case in (36, 39):
        mail(p, "sent", kind=FORWARD)
    if case == 37:
        mail(p, "sent", model=BillingPeriod, address="foreign@insurer.example")
        mail(p, "draft")
    if case == 38:
        Insurer.objects.update(email_primary="old@insurer.example")
        mail(p, "sent", address="old@insurer.example")
        Insurer.objects.update(email_primary="new@insurer.example")
    if case == 39:
        mail(p, "failed", kind=FORWARD)


@pytest.mark.parametrize("case", range(1, 41), ids=[f"A{i:02}" for i in range(1, 41)])
def test_protocol(case, admin, monkeypatch):
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 20, 9, tzinfo=UTC))
    payment, params = setup_graph(case)
    setup_history(case, payment, monkeypatch)
    extra = ""
    if case == 40:
        monkeypatch.setattr(views, "PAGE_SIZE", 1)
    with read_only(monkeypatch):
        if case == 6:
            dec = admin.get(index(), {"period": "2026-12"})
            assert counts(dec) == (0, 0, 0, 0) and dec.context["following"] == date(
                2027, 1, 1
            )
            extra = "декабрь 0 → январь 1"
        page = admin.get(index(), params | {"scope": "all"})
        card = admin.get(detail(payment), params)
        assert page.context["today"] == TODAY
        if case == 40:
            second = admin.get(index(), params | {"scope": "all", "page": 2})
            one = admin.get(index(), params | {"cluster": "1"})
            two = admin.get(index(), params | {"cluster": "2"})
            assert counts(page) == counts(second) == (2, 1, 1, 1)
            assert len(page.context["page"]) == len(second.context["page"]) == 1
            assert (
                page.context["page"][0].payment.pk
                != second.context["page"][0].payment.pk
            )
            assert counts(one) == (1, 0, 1, 1) and counts(two) == (1, 1, 0, 0)
            extra = f"стр.2 {counts(second)}, К1 {counts(one)}, К2 {counts(two)}"
    actual = counts(page)
    if case in (11, 12, 13, 14, 15):
        assert (
            actual == (0, 0, 0, 0)
            and card.status_code == 404
            and not list(page.context["page"])
        )
        print(f"FACT A{case:02} {actual}, карточка {card.status_code}")
        return
    assert actual[0] == (2 if case in (20, 24, 40) else 1)
    row = card.context["row"]
    assert row.payment.pk == payment.pk and row.payment.amount == 29400
    assert row.cluster == (1 if case in (2, 3, 4, 10, 17, 19) else 2)
    assert (
        row.deadline
        == row.transfer
        == {
            2: date(2027, 1, 1),
            3: date(2026, 12, 19),
            4: TODAY,
            5: date(2026, 12, 21),
            6: date(2026, 12, 18),
            7: date(2028, 2, 29),
            8: date(2027, 2, 28),
            9: date(2028, 2, 15),
        }.get(case, date(2026, 12, 31))
    )
    text = card.content.decode()
    if case <= 10 or case == 17:
        assert actual == (1, 1, 0, 0) and row.requests == 0 and row.state == "pending"
    if case in (16, 18, 21):
        assert actual == (1, 0, 1, 1) and not row.proposal
    if case == 18:
        assert len(row.issues) == 2 and "закрыт без даты" in text
    if case == 19:
        assert actual == (1, 1, 0, 1) and "активен, но" in text
    if case == 20:
        assert actual == (2, 0, 2, 2) and "Нет периода" in text
    if case == 21:
        assert page.context["archived"] and "Архив" in text
    if case in (22, 23):
        old = "18.01.2027" if case == 22 else "30.12.2026"
        assert actual == (1, 1, 0, 1) and len(row.issues) == (2 if case == 22 else 1)
        for body in (text, page.content.decode()):
            assert old in body and "31.12.2026" in body
        extra = f"сохранено {old}"
        if case == 22:
            assert not row.proposal and "Период задачи 2027-02" in text
    if case == 24:
        assert actual == (2, 1, 1, 1)
        assert {r.payment.installment_number for r in page.context["page"]} == {1, 2}
        extra = "номера 1 и 2"
    if case >= 25:
        assert ("Результат проверки ответа здесь не показан." in text) == bool(
            row.requests
        )
        assert "Ответ не проверен" not in text
        assert "повтор" not in row.proposal.lower()
    if case == 25:
        assert "Изменен статус" in text and row.state == "marked" and not row.letters
    if case == 26:
        assert (row.requests, row.forwards) == (
            1,
            0,
        ) and "передача в лизинг без подтверждения" in text
    if case == 27:
        assert row.requests == 1 and "расходятся со статусом" in text
    if case == 28:
        assert [l.email.status for l in row.letters] == [
            "draft",
            "cancelled",
        ] and not row.requests
    if case == 29:
        assert row.state == "queued" and row.issues and not row.requests
    if case == 30:
        assert not row.letters[0].attempts and row.state == "preparation"
    if case in (31, 33):
        assert (
            row.state == "unknown"
            and row.issues
            and not row.requests
            and "почтовая служба отклонила письмо" not in text.lower()
        )
    if case == 32:
        assert len(row.letters) == 2 and not row.requests and row.state == "refused"
        assert (
            row.letters[1].email.status == "draft"
            and sum(l.refused for l in row.letters) == 1
        )
        extra = "DATA 550 (синтетика), 1 отказ и черновик"
    if case == 34:
        assert (
            row.requests == 1
            and len(row.letters) == 1
            and len(row.letters[0].attempts) == 2
        )
        assert row.letters[0].refused and "Риск дубля" not in text
        for name in (
            "requests@insurer.example",
            "second@insurer.example",
            "Счёт-1.pdf",
            "Счёт-2.pdf",
        ):
            assert name in text
        extra = "DATA 550 (синтетика), 2 попытки, 2 TO, 2 файла"
    if case == 35:
        assert len(row.letters) == row.requests == 2 and "Риск дубля" in text
        assert (
            row.letters[1].email.sent_at - row.letters[0].email.sent_at
        ).total_seconds() == 61
        extra = "61 с"
    if case == 36:
        assert (
            row.requests == row.forwards == 1
            and not row.issues
            and row.proposal == CLOSED
        )
        assert "Оплата не подтверждена" in text
    if case == 37:
        assert len(row.letters) == 1 and row.state == "draft" and "foreign@" not in text
        extra = "чужой адрес отсутствует"
    if case == 38:
        assert "old@insurer.example" in text and "new@insurer.example" not in text
        extra = "только исходный адрес"
    if case == 39:
        assert (
            row.forwards == 1
            and len(row.letters) == 2
            and row.issues
            and row.state == "unknown"
        )
    print(
        f"FACT A{case:02} {actual}, К{row.cluster}, {row.transfer:%d.%m.%Y}, {row.label}, писем {len(row.letters)}, SMTP {row.requests}/{row.forwards}, причин {len(row.issues)}. {extra}"
    )


@pytest.mark.parametrize("code", [None, 450])
def test_failed_history_without_permanent_reply(admin, monkeypatch, code):
    payment = sample(due=DUE)
    email = mail(payment, "failed")
    if code:
        supply_data_reply(monkeypatch, email, code)
    mail(payment, "draft")
    with read_only(monkeypatch):
        row = admin.get(detail(payment), MONTH).context["row"]
    assert row.state == "unknown" and not any(letter.refused for letter in row.letters)
