"""Read-only guidance. A receipt is evidence of a check, never a transferable PDF."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import os
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from ..mail_builders import (
    build_alliance_forward_email_payload,
    get_alliance_backup_manager,
)
from ..models import BillingTask, BillingTaskEvent

MSK = ZoneInfo("Europe/Moscow")
MONTH = date(2027, 1, 1)


def next_check(now):
    today = now.astimezone(MSK).date()
    for day in (today, today + timedelta(days=1)):
        for hour in (10, 18):
            moment = datetime.combine(day, time(hour), MSK)
            if moment > now and moment.date() < date(2027, 2, 1):
                return moment


def advise(row, receipt, month):
    if not row.proposal or not enabled():
        return
    if row.state == "forwarded" and row.forwards == 1:
        row.transfer_note = "По данным Flow передано. Отсутствие подтверждения копии не требует повторной отправки."
        return
    if row.state != "requested" or row.requests != 1 or row.forwards:
        return
    row.action_due = row.transfer
    status = (receipt or {}).get("status")
    if row.issues or len(row.letters) != 1:
        row.next_action = "Сверить историю и исключения вручную."
    elif month != MONTH:
        row.next_action = "Проверить ответ вручную. Месяц вне почтового допуска."
    elif status == "absent":
        moment = next_check(timezone.now())
        row.next_action = (
            "Дождаться прямого ответа. По расписанию следующая проверка "
            + moment.strftime("%d.%m в %H:%M МСК.")
            if moment
            else "Проверить ответ вручную. Срок наблюдения истёк."
        )
    elif status in ("same", "preliminary") and receipt.get("equal"):
        row.next_action = (
            "Сверить оригинал перед передачей. Суммы совпали предварительно."
        )
    elif status in ("different", "preliminary"):
        row.next_action = (
            "Разобрать расхождение сумм по оригиналу. Передача заблокирована."
        )
    elif status == "policy":
        row.next_action = (
            "Сверить номер полиса по оригиналу. Принадлежность счёта не доказана."
        )
    elif status == "withdrawal":
        row.next_action = "Проверить отзыв или замену документа. Счёт не передавать."
    elif status:
        row.next_action = "Проверить вручную. " + receipt.get(
            "message", "Сверка не подтверждена."
        )
    else:
        row.next_action = (
            "Сверить использованный адрес и допуск. Результат проверки недоступен."
        )


def address(raw):
    value = (raw or "").strip()
    try:
        validate_email(value)
    except ValidationError:
        return ""
    return value


@sensitive_variables()
def project(request, row, receipt, month):
    advise(row, receipt, month)
    if not (
        enabled()
        and month == MONTH
        and receipt
        and receipt.get("invoice")
        and receipt.get("status") in ("same", "preliminary")
        and receipt.get("equal")
        and receipt.get("bill")
        and request.is_secure()
        and request.user.is_active
        and request.user.is_superuser
        and row.proposal
        and row.state == "requested"
        and not row.issues
        and row.requests == 1
        and len(row.letters) == 1
        and row.source_available
        and not row.forwards
    ):
        return
    task = row.task
    policy = row.payment.policy
    if (
        not policy.dfa_active
        or not task.is_actual
        or task.sent_to_leasing_at
        or task.status != BillingTask.STATUS_REQUESTED
        or row.payment.alliance_paid
        or row.payment.paid_date
        or not row.letters[0].accepted
        or task.comment
        or any(e.event_type == BillingTaskEvent.EVENT_SYNCED for e in row.events)
    ):
        row.next_action = (
            "Сверить изменения сотрудника и историю передачи. Проект закрыт."
        )
        return
    manager = policy.leasing_manager
    to = address(manager.email) if manager else ""
    backup = get_alliance_backup_manager()
    cc = address(backup.email) if backup else ""
    if cc.casefold() == to.casefold():
        cc = ""
    draft = build_alliance_forward_email_payload(task, [to] if to else [])
    options = draft["metadata"]["manager_emails_snapshot"]
    if to and to not in options:
        return
    if cc and cc not in options:
        return
    return dict(
        to=to,
        cc=cc,
        subject=draft["subject"],
        body=draft["body_text"],
        bill=receipt["bill"],
        when=receipt["when"],
        request_no=row.letters[0].email.pk,
    )


def routes(context):
    """A scoped To decision can inform the operator, never open mailbox access."""
    if not enabled():
        return
    rows = [context["row"]] if "row" in context else context["page"]
    mapping = {row.payment.pk: row for row in rows}
    for group in context.get("address_groups", ()):
        for item in group["items"]:
            row = mapping.get(item["pk"])
            if not row or not row.proposal:
                continue
            if group["purpose"] == "used" and row.state == "requested":
                row.action_due = row.transfer
                row.next_action = (
                    "Адрес подтверждён. Для этого запроса нет отдельного почтового допуска."
                    if item.get("address")
                    else "Подтвердить адрес отправленного запроса. Без допуска почта не проверяется."
                )
            elif group["purpose"] == "new" and row.state == "pending":
                row.action_due = row.deadline
                row.next_action = (
                    "Уточнить у сотрудника, был ли запрос вне Flow. Проект готов."
                    if item.get("address")
                    else "Уточнить адресата запроса у ответственного сотрудника."
                )


def enabled():
    return os.environ.get("BILLY_HANDOVER_ENABLED", "1") == "1"
