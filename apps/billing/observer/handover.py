"""Read-only guidance. A receipt is evidence of a check, never a transferable PDF."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import os
from django.db.models import Count
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.communications.models import OutboundEmailRecipient
from . import daily
from .book_rules import MULTIPLE, resolve
from ..models import BillingTask, BillingTaskEvent

MSK = ZoneInfo("Europe/Moscow")
MONTH = date(2027, 1, 1)


def next_check(now):
    today = now.astimezone(MSK).date()
    for day in (today, today + timedelta(days=1)):
        for hour in (10, 18):
            moment = datetime.combine(day, time(hour), MSK)
            if moment > now:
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
    elif not daily.in_scope(month, timezone.localdate()):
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
        row.awaiting_check = True
        row.next_action = (
            "Сверить использованный адрес и допуск. Результат проверки недоступен."
        )


@sensitive_variables()
def project(request, row, receipt, month):
    advise(row, receipt, month)
    if not (
        enabled()
        and daily.in_scope(month, timezone.localdate())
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
    rule = resolve(row.payment, "forward")
    return dict(
        rule=rule,
        to=", ".join(rule["to"]),
        cc=", ".join(rule["cc"]),
        subject=task.build_alliance_letter_subject(),
        body=task.build_alliance_letter_text(),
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
    # The list does not fetch mail details. Count To only, once for the page.
    waiting = {
        row.letters[0].email.pk: row
        for row in mapping.values()
        if getattr(row, "awaiting_check", False)
    }
    if "row" in context:
        # The card already prefetches recipients, including CC when permitted.
        pairs = [
            pk
            for pk, row in waiting.items()
            if sum(
                r.recipient_type == OutboundEmailRecipient.TYPE_TO
                for r in row.letters[0].email.recipients.all()
            )
            == 2
        ]
    else:
        pairs = (
            OutboundEmailRecipient.objects.filter(
                email_id__in=waiting.keys(),
                recipient_type=OutboundEmailRecipient.TYPE_TO,
            )
            .values("email_id")
            .annotate(total=Count("pk"))
            .filter(total=2)
            .values_list("email_id", flat=True)
        )
    for pk in pairs:
        waiting[pk].next_action = (
            "Один запрос на два адреса. Повторно не отправляйте. "
            "Результата сверки пока нет. Если ответов несколько, проверьте их вручную."
        )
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
                rule = item["rule"]
                if rule["ready"]:
                    row.issues = [
                        "В справочнике несколько адресов. Сверьте выбор по правилу."
                        if message == MULTIPLE
                        else message
                        for message in row.issues
                    ]
                    row.next_action = "Адрес по правилу. Уточнить, был ли запрос вне Flow. До сверки не отправлять."
                else:
                    row.next_action = rule["reason"] + " Проверьте отправки вне Flow."


def enabled():
    return os.environ.get("BILLY_HANDOVER_ENABLED", "1") == "1"
