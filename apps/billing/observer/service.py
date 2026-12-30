"""Наблюдение за взносами. Все связи читаются от графика, без синхронизации."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, Exists, OuterRef, Prefetch, Q

from apps.address_book import directions
from apps.communications.models import (
    EmailDeliveryAttempt as Attempt,
    OutboundEmail as Email,
    OutboundEmailAttachment,
    OutboundEmailRecipient,
)
from apps.policies.models import PaymentSchedule, dfa_deactivated_payments_q

from .delivery import Letter, classify
from ..models import BillingPeriod, BillingTask, BillingTaskEvent
from ..services import (
    BRANCH_GROUP_1,
    FIRST_YEAR_FIRST_INSTALLMENT_FILTER,
    get_branch_ids_for_group,
    invoice_deadline_for_due_date,
)

REQUEST = Email.KIND_BILLING_INSURER_REQUEST
FORWARD = Email.KIND_BILLING_ALLIANCE_FORWARD
STATES = {
    "gap": "Нет задачи по взносу",
    "unknown": "Итог неизвестен",
    "preparation": "Не удалось подготовить письмо",
    "refused": "Письмо отклонено",
    "conflict": "Данные отправки расходятся",
    "queued": "В очереди на отправку",
    "forwarded": "Счёт отправлен в Альянс",
    "requested": "Запрос отправлен",
    "marked": "Есть отметка, отправка не подтверждена",
    "draft": "Черновик",
    "cancelled": "Письмо отменено",
    "pending": "В Flow нет отметки об отправке запроса",
}


@dataclass
class Observation:
    payment: PaymentSchedule
    task: BillingTask | None
    cluster: int
    deadline: date
    transfer: date
    letters: list[Letter]
    events: list[BillingTaskEvent]
    requests: int
    forwards: int
    source_available: bool
    issues: list[str]
    state: str
    proposal: str
    direction: str = ""

    @property
    def direction_label(self):
        return directions.label(self.direction) if self.direction else ""

    @property
    def label(self):
        return STATES[self.state]


def _letters(task_ids, *, detail, show_cc, show_files, snapshot=False):
    # get_for_model / for_object могут создать ContentType при его отсутствии.
    opts = BillingTask._meta
    result = defaultdict(list)
    type_id = (
        ContentType.objects.filter(app_label=opts.app_label, model=opts.model_name)
        .values_list("pk", flat=True)
        .first()
    )
    if type_id is None:
        return False, result
    emails = (
        Email.objects.select_related("account")
        .filter(
            content_type_id=type_id,
            object_id__in=task_ids,
            kind__in=(REQUEST, FORWARD),
        )
        .order_by("created_at", "pk")
    )
    fields = [
        "object_id",
        "kind",
        "status",
        "sent_at",
        "created_at",
        "failed_at",
        "sending_started_at",
        "account__provider",
    ]
    if snapshot:
        emails = emails.select_related("content_type").annotate(
            unique_parent=~Exists(
                Email.objects.filter(message_id=OuterRef("message_id")).exclude(
                    pk=OuterRef("pk")
                )
            )
        )
        fields.extend(
            [
                "content_type",
                "message_id",
                "metadata",
                "headers",
                "body_text",
                "body_html",
                "from_email",
                "reply_to",
                "updated_at",
            ]
        )
    if detail:
        fields.extend(["subject", "queued_at"])
        for name in ("sent_by", "created_by"):
            fields.extend(
                f"{name}__{attr}" for attr in ("username", "first_name", "last_name")
            )
        types = ["to", "cc"] if show_cc else ["to"]
        emails = emails.select_related("sent_by", "created_by").prefetch_related(
            Prefetch(
                "recipients",
                queryset=OutboundEmailRecipient.objects.filter(recipient_type__in=types)
                .only("email_id", "address", "recipient_type")
                .order_by("pk"),
            )
        )
        if show_files:
            emails = emails.prefetch_related(
                Prefetch(
                    "attachments",
                    queryset=OutboundEmailAttachment.objects.only(
                        "email_id", "original_filename"
                    ),
                )
            )
    attempts = (
        Attempt.objects.only(
            "email_id", "attempt_number", "status", "started_at", "finished_at"
        )
        .annotate(smtp_success=Q(provider_response="smtp sent count: 1"))
        .order_by("attempt_number", "pk")
    )
    for email in emails.only(*fields).prefetch_related(
        Prefetch("delivery_attempts", queryset=attempts, to_attr="attempts")
    ):
        result[email.object_id].append(classify(email))
    return True, result


def _state(task, letters, requests, forwards):
    if not task:
        return "gap"
    if any(letter.uncertain for letter in letters):
        return "unknown"
    statuses = {letter.email.status for letter in letters}
    if Email.STATUS_QUEUED in statuses:
        return "queued"
    if any(letter.discrepancies for letter in letters):
        return "conflict"
    if any(letter.preparation for letter in letters):
        return "preparation"
    if any(letter.refused and not letter.accepted for letter in letters):
        return "refused"
    if forwards:
        return "forwarded"
    if requests:
        return "requested"
    if task.status != BillingTask.STATUS_TO_REQUEST:
        return "marked"
    if Email.STATUS_DRAFT in statuses:
        return "draft"
    if Email.STATUS_CANCELLED in statuses:
        return "cancelled"
    return "pending"


def _check_task(task, events, period, deadline, requests, forwards):
    issues = []
    if not period:
        issues.append("Нет периода для месяца платежа.")
    if not task:
        return issues + ["Нет задачи по строке графика."]
    if task.period != period:
        issues.append(
            f"Период задачи {task.period.code} не совпадает с месяцем платежа."
        )
    if task.invoice_request_deadline != deadline:
        issues.append("Срок запроса в задаче отличается от расчёта по графику.")
    if task.status not in dict(BillingTask.STATUS_CHOICES):
        issues.append("Неизвестный статус задачи.")
    if task.status == BillingTask.STATUS_SENT_TO_LEASING:
        if not forwards:
            issues.append("В задаче отмечена передача в лизинг без подтверждения SMTP.")
    elif forwards or task.sent_to_leasing_at:
        issues.append("Данные о передаче расходятся со статусом задачи.")
    if task.status == BillingTask.STATUS_REQUESTED and not requests:
        issues.append("В задаче отмечен запрос без подтверждения SMTP.")
    if task.status == BillingTask.STATUS_TO_REQUEST and (requests or task.requested_at):
        issues.append("Данные о запросе расходятся со статусом задачи.")
    changes = [
        e for e in events if e.event_type == BillingTaskEvent.EVENT_STATUS_CHANGED
    ]
    if changes and changes[-1].new_status != task.status:
        issues.append("Последнее изменение статуса расходится с задачей.")
    elif task.status == BillingTask.STATUS_TO_REQUEST and any(
        status in (BillingTask.STATUS_REQUESTED, BillingTask.STATUS_SENT_TO_LEASING)
        for event in changes
        for status in (event.old_status, event.new_status)
    ):
        issues.append("В истории уже была отметка запроса или передачи.")
    return issues


def _observe(payment, period, cluster, letters, events, source_available):
    policy = payment.policy
    task = getattr(payment, "billing_task", None)
    deadline = invoice_deadline_for_due_date(payment.due_date)
    transfer = payment.due_date - timedelta(days=14)
    requests = sum(
        letter.accepted and letter.email.kind == REQUEST for letter in letters
    )
    forwards = sum(
        letter.accepted and letter.email.kind == FORWARD for letter in letters
    )
    issues = _check_task(task, events, period, deadline, requests, forwards)
    if policy.dfa_active and policy.dfa_deactivation_date:
        issues.append("ДФА активен, но указана дата закрытия.")
    if not policy.dfa_active and not policy.dfa_deactivation_date:
        issues.append("ДФА закрыт без даты.")
    if payment.alliance_paid:
        issues.append("Есть отметка оплаты Альянсом, но дата оплаты не заполнена.")
    if len(set(policy.insurer.emails)) > 1 and not requests:
        issues.append("У страховщика несколько адресов. Адресат не подтверждён.")
    # Риск определяется различными письмами одной операции, без окна времени.
    live = defaultdict(set)
    for letter in letters:
        if letter.accepted or letter.email.status in (
            Email.STATUS_QUEUED,
            Email.STATUS_SENDING,
        ):
            live[letter.email.kind].add(letter.email.pk)
    priority = []
    for kind, ids in live.items():
        if len(ids) > 1:
            operation = "запрос в СК" if kind == REQUEST else "передача в лизинг"
            priority.append(f"Риск дубля · {operation}, писем {len(ids)}.")
    if any(letter.uncertain for letter in letters):
        priority.append("Итог отправки неизвестен. Нужна проверка человеком.")
    if not source_available:
        priority.append("Источник писем недоступен. Нет типа объекта задачи.")
    for letter in letters:
        for reason in letter.discrepancies:
            priority.append(f"Письмо № {letter.email.pk} · {reason}.")
        if letter.preparation:
            priority.append("Сбой подготовки до начала отправки.")
        if letter.refused and not letter.accepted:
            priority.append("Получен подтверждённый отказ SMTP.")
    issues = list(dict.fromkeys(priority + issues))
    state = _state(task, letters, requests, forwards) if source_available else "unknown"
    if (
        not period
        or period.status != BillingPeriod.STATUS_ACTIVE
        or not task
        or task.period != period
    ):
        proposal = ""
    elif issues:
        proposal = "Сверить исключения вручную"
    else:
        proposal = {
            "queued": "Дождаться результата очереди",
            "forwarded": "Счёт передан в лизинг. Действий по счёту нет",
            "requested": "Проверить входящую почту",
            "draft": "Проверить черновик",
            "cancelled": "Уточнить причину отмены",
            "pending": "Проверить переписку до запроса",
        }.get(state, "Проверить историю")
    return Observation(
        payment,
        task,
        cluster,
        deadline,
        transfer,
        letters,
        events,
        requests,
        forwards,
        source_available,
        issues,
        state,
        proposal,
    )


def observe_month(
    month,
    *,
    payment_id=None,
    show_cc=False,
    show_files=False,
    snapshot_ids=None,
    pending_only=False,
    for_display=False,
    show_history=True,
):
    """Единственный источник строк — подходящие платежи, включая архив и пропуски."""
    period = BillingPeriod.objects.filter(year=month.year, month=month.month).first()
    # Load reference data in the page query, never once per row. Background
    # checks and signed snapshots keep their existing projections.
    relations, fields = [], []
    if for_display:
        relations.append("policy__client")
        fields.extend(("policy__dfa_number", "policy__client__client_name"))
        if payment_id is None:
            relations.append("policy__policyholder")
            fields.extend(
                (
                    "policy__policyholder__client_name",
                    "policy__property_description",
                    "billing_task__comment",
                )
            )
        else:
            relations.extend(("policy__policyholder", "policy__leasing_manager"))
            fields.extend(
                (
                    "policy__policyholder__client_name",
                    "policy__leasing_manager__name",
                    "policy__leasing_manager__full_name",
                    "policy__start_date",
                    "policy__end_date",
                    "policy__property_description",
                    "insurance_sum",
                )
            )
    payments = (
        PaymentSchedule.objects.filter(
            due_date__range=(
                month.replace(day=1),
                month.replace(day=monthrange(month.year, month.month)[1]),
            ),
            paid_date__isnull=True,
            policy__policy_active=True,
            policy__broker_participation=True,
        )
        .exclude(FIRST_YEAR_FIRST_INSTALLMENT_FILTER)
        .exclude(dfa_deactivated_payments_q())
        .select_related(
            "policy__branch",
            "policy__insurer",
            "policy__insurance_type",
            "billing_task__period",
            *relations,
        )
        .only(
            "year_number",
            "installment_number",
            "amount",
            "due_date",
            "alliance_paid",
            "policy__policy_number",
            "policy__insurance_type__name",
            "policy__leasing_manager_id",
            "policy__dfa_active",
            "policy__dfa_deactivation_date",
            "policy__branch__branch_name",
            "policy__branch__logo",
            "policy__insurer__insurer_name",
            "policy__insurer__logo",
            "policy__insurer__email_primary",
            "policy__insurer__email_secondary",
            "billing_task__period__year",
            "billing_task__period__month",
            "billing_task__period__status",
            "billing_task__status",
            "billing_task__responsible_id",
            "billing_task__requested_at",
            "billing_task__sent_to_leasing_at",
            "billing_task__invoice_request_deadline",
            *fields,
        )
        .order_by("due_date", "pk")
    )
    if pending_only:
        # Rebuild the exact pending groups and their revisions without reading
        # any mail contents, recipients or author details for staff.
        payments = payments.filter(billing_task__status=BillingTask.STATUS_TO_REQUEST)
    detail = snapshot_ids is not None or (payment_id is not None and show_history)
    if snapshot_ids is not None:
        counts = (
            PaymentSchedule.objects.filter(
                policy_id=OuterRef("policy_id"), year_number=OuterRef("year_number")
            )
            .order_by()
            .values("policy_id")
            .annotate(n=Count("pk"))
            .values("n")
        )
        payments = (
            payments.filter(pk__in=snapshot_ids)
            .select_related("policy__client", "policy__policyholder")
            .defer(None)
            .annotate(installments_in_year=counts)
        )
    if payment_id is not None:
        payments = payments.filter(pk=payment_id)
    payments = list(payments)
    branches = {p.policy.branch_id: p.policy.branch for p in payments}
    first_group = set(get_branch_ids_for_group(branches.values(), BRANCH_GROUP_1))
    task_ids = [p.billing_task.pk for p in payments if hasattr(p, "billing_task")]
    source_available, letters = _letters(
        task_ids,
        detail=detail and not pending_only,
        show_cc=show_cc,
        show_files=show_files,
        snapshot=snapshot_ids is not None and not pending_only,
    )
    events = defaultdict(list)
    history = BillingTaskEvent.objects.filter(task_id__in=task_ids).order_by(
        "created_at", "pk"
    )
    if detail:
        history = history.select_related("user").only(
            "task_id",
            "event_type",
            "created_at",
            "old_status",
            "new_status",
            "user__username",
            "user__first_name",
            "user__last_name",
        )
    else:
        history = history.filter(event_type=BillingTaskEvent.EVENT_STATUS_CHANGED).only(
            "task_id", "event_type", "old_status", "new_status"
        )
    for event in history:
        events[event.task_id].append(event)
    rows = []
    split_ids = directions.split_ids() if payments else set()
    for payment in payments:
        task = getattr(payment, "billing_task", None)
        key = task.pk if task else None
        cluster = 1 if payment.policy.branch_id in first_group else 2
        row = _observe(
            payment, period, cluster, letters[key], events[key], source_available
        )
        row.direction = directions.for_policy(payment.policy, split_ids=split_ids)
        rows.append(row)
    return period, rows
