"""Контрольные примеры 01–36 независимы. Фиксированный месяц — часть задания."""
from contextlib import ExitStack, contextmanager
from smtplib import SMTPDataError
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.clients.models import Client
from apps.communications.models import (
    EmailDeliveryAttempt,
    MailAccount,
    OutboundEmail,
    OutboundEmailAttachment,
    OutboundEmailRecipient,
)
from apps.insurers.models import Branch, InsuranceType, Insurer, LeasingManager
from apps.policies.models import PaymentSchedule, Policy

from ..models import BillingPeriod, BillingTask, BillingTaskEvent
from .service import FORWARD, REQUEST, observe_month

pytestmark = pytest.mark.django_db
JAN = date(2027, 1, 1)
DUE = date(2027, 1, 10)
TODAY = date(2026, 12, 16)
MONTH = {"period": "2027-01"}


def make_payment(
    number="ДЕМО-1547",
    city="Краснодар",
    *,
    due=DUE,
    company="Вектор",
    amount=29400,
    period=True,
    task=True,
    status="to_request",
):
    policy = Policy.objects.create(
        policy_number=number,
        dfa_number=f"ДФА-{number}",
        client=Client.objects.get_or_create(client_name="Учебная компания")[0],
        insurer=Insurer.objects.get_or_create(insurer_name=company)[0],
        insurance_type=InsuranceType.objects.get_or_create(name="КАСКО")[0],
        branch=Branch.objects.get_or_create(branch_name=city)[0],
        property_description="Учебный объект",
        start_date=date(2026, 7, 1),
        end_date=date(2027, 6, 30),
    )
    payment = PaymentSchedule.objects.create(
        policy=policy,
        year_number=1,
        installment_number=2,
        due_date=due,
        amount=amount,
        insurance_sum=1000000,
    )
    if period:
        month = BillingPeriod.objects.get_or_create(year=due.year, month=due.month)[0]
        if task:
            BillingTask.objects.create(
                payment_schedule=payment,
                period=month,
                status=status,
                invoice_request_deadline=due - timedelta(days=14),
            )
    return payment


def make_email(
    payment,
    status,
    *,
    kind=REQUEST,
    attempts=(),
    model=BillingTask,
    author=None,
    address="requests@insurer.example",
):
    now = timezone.now()
    email = OutboundEmail.objects.create(
        account=MailAccount.objects.get_or_create(
            code="demo",
            defaults={"name": "Учебная почта", "email": "office@broker.example"},
        )[0],
        content_type=ContentType.objects.get_for_model(model),
        object_id=payment.billing_task.pk,
        kind=kind,
        status=status,
        from_email="office@broker.example",
        created_by=author,
        sent_by=author if status not in ("draft", "cancelled") else None,
        subject=f"{'Запрос' if kind==REQUEST else 'Передача'} счёта · {payment.policy.policy_number}",
        body_html="<b>hidden-html</b>",
        body_text="hidden-body",
        last_error="hidden-error",
        metadata={"manager_emails_snapshot": ["hidden@manager.example"]},
        sent_at=now if status == "sent" else None,
        sending_started_at=now if attempts else None,
        failed_at=now if status == "failed" else None,
    )
    OutboundEmailRecipient.objects.create(email=email, address=address)
    for number, result in enumerate(attempts, start=1):
        EmailDeliveryAttempt.objects.create(
            email=email,
            attempt_number=number,
            status=result,
            started_at=now,
            finished_at=None if result == "sending" else now,
            provider_response="smtp sent count: 1"
            if result == "sent"
            else "hidden-response",
            error_message="550 hidden-detail" if result == "failed" else "",
        )
    return email


@pytest.fixture(autouse=True)
def local(settings, monkeypatch):
    settings.DIGITAL_EMPLOYEES_ENABLED = True
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 16, 9, tzinfo=UTC))
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin(client):
    client.force_login(User.objects.create_user("demo", is_staff=True))
    return client


def detail(payment):
    return reverse("digital_employees:payment", args=[payment.pk])


def index():
    return reverse("digital_employees:index")


def counts(response):
    return tuple(count for _, _, count in response.context["counters"])


@contextmanager
def read_only(monkeypatch):
    """После подготовки и входа запрещены даже откатываемые записи и отложенные вызовы."""

    def check(execute, sql, params, many, context):
        assert sql.lstrip().upper().startswith("SELECT "), sql.split()[0]
        return execute(sql, params, many, context)

    forbidden = Mock(side_effect=AssertionError("Побочное действие при чтении"))
    with monkeypatch.context() as patch, ExitStack() as stack:
        for db in connections.all():
            stack.enter_context(db.execute_wrapper(check))
        for name in (
            "apps.billing.views.resolve_selected_period",
            "apps.billing.services.resolve_selected_period",
            "apps.billing.views.sync_period",
            "apps.billing.services.sync_period",
            "apps.billing.views.preload_periods",
            "apps.billing.services.preload_periods",
            "apps.billing.views.BillingPeriodListView.get",
            "apps.communications.services.create_outbound_email",
            "apps.communications.services.queue_outbound_email",
            "apps.communications.services.send_outbound_email_now",
            "apps.communications.providers.smtp.SmtpEmailProvider.send",
            "django.core.mail.message.EmailMessage.send",
            "django.db.transaction.on_commit",
            "django.db.models.query.QuerySet.get_or_create",
            "celery.app.task.Task.delay",
            "celery.app.task.Task.apply_async",
            "celery.app.base.Celery.send_task",
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "socket.getaddrinfo",
            "socket.create_connection",
        ):
            patch.setattr(name, forbidden)
        yield
        forbidden.assert_not_called()


@pytest.mark.parametrize(
    "change,cluster,transfer,warning",
    [
        pytest.param({}, 1, "2026-12-27", None, id="01-base"),
        pytest.param({"city": "Архангельск"}, 2, "2026-12-27", None, id="02-group2"),
        pytest.param({"city": "Санкт Петербург"}, 1, "2026-12-27", None, id="03-alias"),
        pytest.param({"installment_number": 1}, None, None, None, id="04-first"),
        pytest.param(
            {"year_number": 2, "installment_number": 1},
            1,
            "2026-12-27",
            None,
            id="05-renewal",
        ),
        pytest.param({"broker_participation": False}, None, None, None, id="06-direct"),
        pytest.param({"policy_active": False}, None, None, None, id="07-inactive"),
        pytest.param({"paid_date": TODAY}, None, None, None, id="08-paid"),
        pytest.param({"due": date(2026, 12, 31)}, None, None, None, id="09-december"),
        pytest.param({"due": JAN}, 1, "2026-12-18", None, id="10-first-day"),
        pytest.param(
            {"due": date(2027, 1, 31)}, 1, "2027-01-17", None, id="11-last-day"
        ),
        pytest.param({"due": date(2027, 2, 1)}, None, None, None, id="12-february"),
        pytest.param(
            {"dfa_active": False},
            1,
            "2026-12-27",
            "закрыт без даты",
            id="13-closed-no-date",
        ),
        pytest.param(
            {"dfa_active": False, "dfa_deactivation_date": date(2027, 1, 9)},
            None,
            None,
            None,
            id="14-closed-before",
        ),
        pytest.param(
            {"dfa_active": False, "dfa_deactivation_date": DUE},
            1,
            "2026-12-27",
            None,
            id="15-equal",
        ),
        pytest.param(
            {"dfa_active": False, "dfa_deactivation_date": date(2027, 1, 11)},
            1,
            "2026-12-27",
            None,
            id="16-closed-after",
        ),
        pytest.param(
            {"dfa_deactivation_date": date(2027, 1, 9)},
            1,
            "2026-12-27",
            "ДФА активен",
            id="17-active-with-date",
        ),
    ],
)
def test_selection(change, cluster, transfer, warning, admin, monkeypatch):
    fields = change.copy()
    payment = make_payment(
        city=fields.pop("city", "Краснодар"), due=fields.pop("due", DUE)
    )
    if fields:
        if fields.keys() & {"paid_date", "installment_number"}:
            PaymentSchedule.objects.filter(pk=payment.pk).update(**fields)
        else:
            Policy.objects.filter(pk=payment.policy_id).update(**fields)
    with read_only(monkeypatch):
        response = admin.get(index(), MONTH)
        card = admin.get(detail(payment), MONTH)
    if cluster is None:
        assert counts(response) == (0, 0, 0, 0)
        assert card.status_code == 404
        return
    assert counts(response) == (1, 1, 0, int(bool(warning)))
    row = card.context["row"]
    assert row.cluster == cluster and row.transfer.isoformat() == transfer
    assert row.state == "pending" and row.requests == row.forwards == 0
    assert "По этому взносу пока нет событий" in card.content.decode()
    if warning:
        assert warning in row.issues[0]


@pytest.mark.parametrize(
    "has_period,has_task,archived,moved,expected",
    [
        pytest.param(False, False, False, False, "Нет периода", id="18-no-period"),
        pytest.param(True, False, False, False, "Нет задачи", id="19-no-task"),
        pytest.param(True, True, True, False, "Архив", id="20-archive"),
        pytest.param(True, True, False, True, "Период задачи 2026-12", id="21-moved"),
    ],
)
def test_reconciliation(
    has_period, has_task, archived, moved, expected, admin, monkeypatch
):
    payment = make_payment(period=has_period, task=has_task)
    if archived:
        BillingPeriod.objects.update(status="archived")
    if moved:
        old = BillingPeriod.objects.create(year=2026, month=12)
        BillingTask.objects.update(
            period=old, invoice_request_deadline=date(2026, 11, 26)
        )
    with read_only(monkeypatch):
        response = admin.get(index(), MONTH | {"scope": "all"})
        card = admin.get(detail(payment), MONTH)
        assert not observe_month(TODAY)[1]
    assert counts(response) == (1, int(has_task), int(not has_task), int(not archived))
    assert expected in card.content.decode()
    assert not card.context["row"].proposal
    if moved:
        assert "26.11.2026" in response.content.decode()
        assert "отличается" in card.content.decode()


@pytest.mark.parametrize(
    "task,mail,attempts,kind,state,requests,forwards,review",
    [
        pytest.param(
            "requested", None, (), REQUEST, "marked", 0, 0, True, id="22-manual"
        ),
        pytest.param(
            "to_request", "draft", (), REQUEST, "draft", 0, 0, False, id="23-draft"
        ),
        pytest.param(
            "to_request", "queued", (), REQUEST, "queued", 0, 0, False, id="24-queued"
        ),
        pytest.param(
            "to_request",
            "sending",
            ("sending",),
            REQUEST,
            "unknown",
            0,
            0,
            True,
            id="25-stuck",
        ),
        pytest.param(
            "to_request",
            "failed",
            ("failed",),
            REQUEST,
            "refused",
            0,
            0,
            True,
            id="26-failed",
        ),
        pytest.param(
            "to_request",
            "sent",
            ("sent",),
            REQUEST,
            "requested",
            1,
            0,
            True,
            id="27-smtp-request-stale-task",
        ),
        pytest.param(
            "to_request",
            "cancelled",
            (),
            REQUEST,
            "cancelled",
            0,
            0,
            False,
            id="28-cancelled",
        ),
        pytest.param(
            "to_request",
            "sent",
            ("sent",),
            FORWARD,
            "forwarded",
            0,
            1,
            True,
            id="29-forward-unpaid",
        ),
        pytest.param(
            "to_request",
            "sent",
            ("failed", "sent"),
            REQUEST,
            "requested",
            1,
            0,
            True,
            id="31-retry",
        ),
        pytest.param(
            "sent_to_leasing",
            "failed",
            ("failed",),
            FORWARD,
            "unknown",
            0,
            0,
            True,
            id="33-conflict",
        ),
        pytest.param(
            "requested",
            "sent",
            (),
            REQUEST,
            "unknown",
            0,
            0,
            True,
            id="sent-no-attempt",
        ),
        pytest.param(
            "sent_to_leasing",
            "sent",
            ("sent",),
            FORWARD,
            "forwarded",
            0,
            1,
            False,
            id="forward-agrees",
        ),
    ],
)
def test_mail(
    task, mail, attempts, kind, state, requests, forwards, review, admin, monkeypatch
):
    payment = make_payment(status=task)
    if mail:
        email = make_email(payment, mail, kind=kind, attempts=attempts)
        if attempts and attempts[0] == "failed" and kind == REQUEST:
            supply_data_reply(monkeypatch, email)
    with read_only(monkeypatch):
        response = admin.get(index(), MONTH | {"scope": "all"})
        card = admin.get(detail(payment), MONTH)
    row = card.context["row"]
    assert counts(response) == (1, 1, 0, int(review))
    assert row.state == state == response.context["page"][0].state
    assert (row.requests, row.forwards) == (requests, forwards)
    assert sum(len(letter.attempts) for letter in row.letters) == len(attempts)
    text = card.content.decode()
    assert ("Результат проверки ответа здесь не показан." in text) == bool(row.requests)
    assert "Ответ не проверен" not in text
    assert "Оплата не подтверждена" in text
    assert "доставлено" not in text.lower() and "повтор" not in row.proposal.lower()
    if state == "marked" or (state == "unknown" and kind == FORWARD):
        assert "без подтверждения отправки" in text
    if state == "unknown":
        assert "проверка человеком" in text
    if attempts == ("failed", "sent"):
        assert (
            "Попытка № 2 · письмо отправлено" in text
            and "Попытка № 1 · почтовая служба отклонила письмо" in text
        )


def test_30_foreign_content_type_and_unrelated_kind(admin, monkeypatch):
    payment = make_payment()
    make_email(payment, "sent", model=BillingPeriod, attempts=("sent",))
    make_email(payment, "sent", kind="prolongation_forward", attempts=("sent",))
    with read_only(monkeypatch):
        row = admin.get(detail(payment), MONTH).context["row"]
    assert not row.letters and row.state == "pending"


def test_32_two_requests_one_installment(admin, monkeypatch):
    payment = make_payment()
    for _ in range(2):
        make_email(payment, "sent", attempts=("sent",))
    with read_only(monkeypatch):
        response = admin.get(index(), MONTH)
        card = admin.get(detail(payment), MONTH)
    assert counts(response) == (1, 1, 0, 1)
    assert card.context["row"].requests == 2
    assert "Риск дубля" in card.content.decode()


def test_34_no_priority_between_addresses(admin, monkeypatch):
    payment = make_payment()
    Insurer.objects.update(
        email_primary="a@insurer.example", email_secondary="b@insurer.example"
    )
    with read_only(monkeypatch):
        card = admin.get(detail(payment), MONTH)
    assert "Адресат не подтверждён" in card.content.decode()
    assert b"@insurer.example" not in card.content


def test_35_candidates_are_not_recipients(settings, admin, monkeypatch):
    payment = make_payment()
    manager = LeasingManager.objects.create(
        name="Менеджер", email="m@leasing.example", branch=payment.policy.branch
    )
    backup = LeasingManager.objects.create(
        name="Резерв", email="b@leasing.example", branch=payment.policy.branch
    )
    Policy.objects.update(leasing_manager=manager)
    settings.ALLIANCE_BACKUP_MANAGER_ID = backup.pk
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
        payment.policy.branch_id: ["e@leasing.example"]
    }
    with read_only(monkeypatch):
        card = admin.get(detail(payment), MONTH)
    assert b"@leasing.example" not in card.content
    assert "Связанных писем в Flow нет" in card.content.decode()


def test_36_clusters_filters_and_counters(admin, monkeypatch):
    first = make_payment()
    second = make_payment("ДЕМО-1548", "Архангельск", company="Север", task=False)
    with read_only(monkeypatch):
        for query, expected, ids in [
            ({}, (2, 1, 1, 1), [first.pk, second.pk]),
            ({"cluster": 1}, (1, 1, 0, 0), [first.pk]),
            ({"cluster": 2}, (1, 0, 1, 1), [second.pk]),
            ({"branch": first.policy.branch_id}, (1, 1, 0, 0), [first.pk]),
            ({"insurer": second.policy.insurer_id}, (1, 0, 1, 1), [second.pk]),
            ({"q": "  аРхАНГ "}, (1, 0, 1, 1), [second.pk]),
            ({"q": "дЕмО-1547"}, (1, 1, 0, 0), [first.pk]),
            ({"q": "север", "state": "gap"}, (1, 0, 1, 1), [second.pk]),
            ({"scope": "found"}, (2, 1, 1, 1), [first.pk]),
            ({"scope": "missing"}, (2, 1, 1, 1), [second.pk]),
            ({"scope": "review"}, (2, 1, 1, 1), [second.pk]),
            ({"scope": "review", "cluster": 1}, (1, 1, 0, 0), []),
        ]:
            response = admin.get(index(), MONTH | query)
            assert counts(response) == expected
            assert [r.payment.pk for r in response.context["page"]] == ids


@pytest.mark.parametrize(
    "user,enabled,expected",
    [
        pytest.param(None, True, 302, id="anonymous"),
        pytest.param({}, True, 200, id="regular"),
        pytest.param({"is_staff": True}, True, 200, id="admin"),
        pytest.param(
            {"is_superuser": True, "is_staff": False}, True, 200, id="super-no-staff"
        ),
        pytest.param(
            {"is_staff": True, "is_active": False}, True, 302, id="inactive-session"
        ),
        pytest.param(
            {"is_superuser": True, "is_staff": True}, False, 404, id="disabled"
        ),
        pytest.param(None, False, 404, id="anonymous-disabled"),
    ],
)
def test_access_to_list_card_and_menu(
    user, enabled, expected, client, settings, monkeypatch
):
    settings.DIGITAL_EMPLOYEES_ENABLED = enabled
    payment = make_payment()
    if user is not None:
        client.force_login(User.objects.create_user("reader", **user))
    if expected != 200:
        monkeypatch.setattr(
            "apps.billing.observer.views.observe_month",
            Mock(side_effect=AssertionError()),
        )
    for url in (index(), detail(payment)):
        response = client.get(url, MONTH)
        assert response.status_code == expected
        assert (
            "no-store" in response["Cache-Control"]
            and "private" in response["Cache-Control"]
        )
        assert "Cookie" in response["Vary"]
        assert (payment.policy.policy_number in response.content.decode()) == (
            expected == 200
        )
    if user is not None and user.get("is_active", True):
        dashboard = client.get(reverse("core:dashboard"))
        assert dashboard.status_code == 200
        assert (index() in dashboard.content.decode()) == (expected == 200)


def test_direct_inactive_object_refused(rf):
    from .views import observer

    req = rf.get(index())
    req.user = User(is_staff=True, is_active=False, is_superuser=True)
    assert observer(req).status_code == 403
    assert observer(req, payment_id=1).status_code == 403


def test_no_mutation_routes_no_stale_detail_after_disable(admin, settings):
    payment = make_payment()
    for url in (index(), detail(payment)):
        assert admin.post(url).status_code == 405
    assert admin.get(detail(payment), MONTH).status_code == 200
    settings.DIGITAL_EMPLOYEES_ENABLED = False
    assert admin.get(detail(payment), MONTH).status_code == 404
    assert admin.get(index(), MONTH).status_code == 404


def test_default_month_rollover_empty_and_invalid(admin):
    response = admin.get(index())
    assert response.context["month"] == date(2026, 12, 1)
    assert response.context["following"] == JAN
    assert "нет подходящих взносов" in response.content.decode()
    assert counts(response) == (0, 0, 0, 0)
    assert admin.get(index(), MONTH).context["previous"] == date(2026, 12, 1)
    for invalid in ("2027-13", "2026-00", "0000-01", "bad", "99999-01"):
        assert admin.get(index(), {"period": invalid}).status_code == 400
    assert not BillingPeriod.objects.exists()


def test_profile_and_dates_are_independent(settings, admin, monkeypatch):
    payment = make_payment()
    response = admin.get(index(), MONTH)
    assert "Билли" in response.content.decode()
    assert "Специалист по очередным взносам" in response.content.decode()
    assert "Без отправки писем" in response.content.decode()
    settings.DIGITAL_EMPLOYEES = {
        "billy": dict(
            name="Тестовое имя",
            position="Тестовая должность",
            description="Другое описание",
            avatar="other.svg",
        )
    }
    monkeypatch.setattr(
        "apps.billing.observer.service.invoice_deadline_for_due_date",
        lambda _: date(2026, 12, 20),
    )
    card = admin.get(detail(payment), MONTH)
    for fragment in (
        "Тестовое имя",
        "Тестовая должность",
        "Другое описание",
        "other.svg",
        "20.12.2026",
        "27.12.2026",
    ):
        assert fragment in card.content.decode()
    assert card.context["row"].transfer == date(2026, 12, 27)
    assert "Билли" not in card.content.decode()


@pytest.mark.parametrize("superuser", [False, True])
def test_history_permissions_and_escaping(superuser, client, monkeypatch):
    author = User.objects.create_user("author", first_name="Демо", last_name="Оператор")
    client.force_login(
        User.objects.create_user("viewer", is_staff=True, is_superuser=superuser)
    )
    payment = make_payment(status="requested")
    address = "a" * 60 + "@" + "b" * 60 + ".example"
    email = make_email(
        payment, "sent", author=author, address=address, attempts=("sent",)
    )
    OutboundEmail.objects.update(subject="<script>unsafe()</script>")
    OutboundEmailRecipient.objects.create(
        email=email, recipient_type="cc", address="cc@audit.example"
    )
    OutboundEmailRecipient.objects.create(
        email=email, recipient_type="bcc", address="bcc@private.example"
    )
    OutboundEmailAttachment.objects.create(
        email=email, original_filename="Счёт.pdf", file="hidden-file.pdf"
    )
    BillingTaskEvent.objects.create(
        task=payment.billing_task,
        event_type="status_changed",
        new_status="requested",
        user=author,
        comment="hidden-comment",
    )
    with read_only(monkeypatch):
        card = client.get(detail(payment), MONTH)
    text = card.content.decode()
    assert address in text and "Демо Оператор" in text
    assert "&lt;script&gt;unsafe()" in text and "<script>unsafe()" not in text
    assert "Изменен статус" in text and "письмо отправлено" in text
    assert ("Счёт.pdf" in text) == superuser
    assert ("cc@audit.example" in text) == superuser
    assert (
        "hidden-" not in text
        and "hidden@" not in text
        and "bcc@private.example" not in text
    )


def test_task_event_mismatch_and_same_month_deadline(admin):
    payment = make_payment()
    BillingTaskEvent.objects.create(
        task=payment.billing_task, event_type="status_changed", new_status="requested"
    )
    BillingTask.objects.update(invoice_request_deadline=date(2026, 12, 25))
    row = admin.get(detail(payment), MONTH).context["row"]
    assert len(row.issues) == 2
    assert "Срок запроса" in row.issues[0] and "изменение статуса" in row.issues[1]
    assert row.proposal == "Сверить исключения вручную"


def test_read_only_twice_with_table_snapshots(admin, monkeypatch):
    from auditlog.models import LogEntry
    from django_celery_beat.models import PeriodicTask

    payment = make_payment(status="requested")
    make_payment("ДЕМО-1548", task=False)
    BillingTaskEvent.objects.create(
        task=payment.billing_task, event_type="status_changed", new_status="requested"
    )
    email = make_email(payment, "sent", attempts=("failed", "sent"))
    OutboundEmailAttachment.objects.create(
        email=email, file="file.pdf", original_filename="test.pdf"
    )
    models = (
        User,
        Client,
        Policy,
        PaymentSchedule,
        Branch,
        Insurer,
        LeasingManager,
        InsuranceType,
        BillingPeriod,
        BillingTask,
        BillingTaskEvent,
        MailAccount,
        OutboundEmail,
        OutboundEmailAttachment,
        OutboundEmailRecipient,
        EmailDeliveryAttempt,
        ContentType,
        LogEntry,
        PeriodicTask,
    )

    def snapshot():
        return {model: list(model.objects.order_by("pk").values()) for model in models}

    before = snapshot()
    with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
        for _ in range(2):
            # Нет задачи и неясен исход первой попытки другого взноса.
            assert counts(admin.get(index(), MONTH)) == (2, 1, 1, 2)
            assert len(admin.get(detail(payment), MONTH).context["timeline"]) == 6
            assert counts(admin.get(index(), {"period": "2027-02"})) == (0, 0, 0, 0)
    assert before == snapshot()
    print(
        f"Repeated HTTP: 6 GET, {len(queries)} SELECT, 0 writes, {len(models)} tables unchanged"
    )


def test_query_count_and_pagination(admin, monkeypatch):
    payment = make_payment(status="requested")
    make_email(payment, "sent", attempts=("sent",))

    def measure(url):
        with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
            response = admin.get(url, MONTH)
            assert response.status_code == 200
        return len(queries)

    admin.get(index(), MONTH)  # прогреваем только штатный футер
    single = measure(index())
    single_detail = measure(detail(payment))
    for i in range(30):
        if i == 24:
            assert measure(index()) == single
            print(f"SQL list 1/25 payments: {single}/{single}")
        extra = make_payment(f"ДЕМО-{i}", status="requested")
        make_email(extra, "sent", attempts=("sent",))
        make_email(payment, "failed", attempts=("failed",))
        BillingTaskEvent.objects.create(task=payment.billing_task, event_type="created")
    many = measure(index())
    many_detail = measure(detail(payment))
    print(
        f"SQL list 1/31 payments: {single}/{many}. Card 1/31 letters: {single_detail}/{many_detail}"
    )
    assert single == many and single_detail == many_detail
    first = admin.get(index(), MONTH | {"scope": "found", "q": "ДЕМО"})
    second = admin.get(index(), MONTH | {"scope": "found", "q": "ДЕМО", "page": 2})
    assert counts(first) == counts(second) == (31, 31, 0, 1)
    assert len(first.context["page"]) == 25 and len(second.context["page"]) == 6
    assert (
        len(
            {
                r.payment.pk
                for response in (first, second)
                for r in response.context["page"]
            }
        )
        == 31
    )


def test_queued_after_acceptance_is_duplicate_risk(admin):
    payment = make_payment(status="requested")
    make_email(payment, "sent", attempts=("sent",))
    make_email(payment, "queued")
    row = admin.get(detail(payment), MONTH).context["row"]
    assert row.state == "queued" and row.requests == 1
    assert any("Риск дубля" in issue for issue in row.issues)


def test_rollback_event_does_not_erase_previous_mark(admin):
    payment = make_payment()
    BillingTaskEvent.objects.create(
        task=payment.billing_task,
        event_type="status_changed",
        old_status="requested",
        new_status="to_request",
    )
    response = admin.get(index(), MONTH)
    assert counts(response) == (1, 1, 0, 1)
    assert "В истории" in response.context["page"][0].issues[0]


def test_missing_content_type_never_created(admin, monkeypatch):
    payment = make_payment()
    types = ContentType.objects.filter(app_label="billing", model="billingtask")
    types.delete()
    ContentType.objects.clear_cache()
    with read_only(monkeypatch):
        row = admin.get(detail(payment), MONTH).context["row"]
    assert row.state == "unknown" and not row.letters and not types.exists()


def test_no_billing_calculation_in_other_sections(admin, monkeypatch):
    forbidden = Mock(side_effect=AssertionError())
    monkeypatch.setattr("apps.billing.observer.views.observe_month", forbidden)
    assert admin.get(reverse("core:dashboard")).status_code == 200
    forbidden.assert_not_called()


def test_real_local_midnight_belongs_to_january(client, monkeypatch):
    with timezone.override("Europe/Moscow"):
        monkeypatch.setattr(
            timezone, "now", lambda: datetime(2026, 12, 31, 21, 5, tzinfo=UTC)
        )
        client.force_login(User.objects.create_user("midnight", is_staff=True))
        assert client.get(index()).context["month"] == JAN


def supply_data_reply(monkeypatch, email, code=550):
    """Только синтетический DATA-ответ конкретной попытки. Нет чтения текста ошибки."""
    from . import delivery

    original = delivery.attempt_outcome
    pk = email.delivery_attempts.get(attempt_number=1).pk

    def with_data_reply(attempt, provider):
        error = SMTPDataError(code, b"synthetic") if attempt.pk == pk else None
        return original(attempt, provider, data_error=error)

    monkeypatch.setattr(delivery, "attempt_outcome", with_data_reply)
