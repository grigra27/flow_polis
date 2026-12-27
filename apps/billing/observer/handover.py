"""Read-only guidance. A receipt is evidence of a check, never a transferable PDF."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import os
from django.db.models import Count
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.communications.models import OutboundEmailRecipient
from . import daily
from .book_rules import resolve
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
    # Only a result already disclosed by the existing reader may change the
    # reminder. A hidden result must not be inferred from the owner's ledger.
    row.response_note = ""
    if receipt and (receipt.get("invoice") or not receipt.get("ticket")):
        row.waiting_resolved = receipt.get("status") != "absent"
        if row.waiting_resolved:
            row.waiting = None
    if not row.proposal or not enabled():
        return
    if row.state == "forwarded" and row.forwards == 1:
        return
    if row.state != "requested" or row.requests != 1 or row.forwards:
        return
    row.action_due = row.transfer
    status = (receipt or {}).get("status")
    if row.issues or len(row.letters) != 1:
        row.next_action = "Сверьте историю писем с отметками в задаче. До проверки не отправляйте запрос снова."
    elif not daily.in_scope(month, timezone.localdate()):
        row.next_action = (
            "Проверка за этот месяц здесь недоступна. Не дублируйте запрос."
        )
    elif status == "absent":
        moment = next_check(timezone.now())
        row.next_action = (
            "Прямого ответа пока нет в проверенной служебной почте. Не отправляйте запрос повторно. Следующая проверка по расписанию "
            + moment.strftime("%d.%m в %H:%M МСК.")
            if moment
            else "Проверить ответ вручную. Срок наблюдения истёк."
        )
        row.response_note = row.next_action
    elif status in ("same", "preliminary") and receipt.get("equal"):
        row.next_action = "Суммы предварительно совпадают. Перед отправкой в Альянс сверьте оригинал счёта."
    elif status in ("different", "preliminary"):
        row.next_action = "Суммы расходятся. Сверьте оригинал со страховщиком. Пока не отправляйте счёт в Альянс."
    elif status == "policy":
        row.next_action = (
            "Неясно, к какому полису относится счёт. Сверьте номер в оригинале."
        )
    elif status == "withdrawal":
        row.next_action = "Уточните у страховщика, не заменили ли счёт. Пока не отправляйте его в Альянс."
    elif not status and receipt and receipt.get("invoice") and receipt.get("ticket"):
        row.next_action = (
            "Сверьте счёт из ответа с графиком. Не отправляйте запрос повторно."
        )
        row.response_note = row.next_action
    elif status or (receipt and receipt.get("message")):
        row.next_action = receipt.get(
            "message", "Результат не подтверждён. Проверьте ответ вручную."
        )
    else:
        row.awaiting_check = True
        row.next_action = "Результат проверки здесь не показан. Не дублируйте запрос."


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
        and not receipt.get("project_review")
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
            "Проверьте изменения в задаче и историю отправок. Проект письма недоступен."
        )
        return
    rule = resolve(row.payment, "forward")
    from .forward_projects import annotate

    draft = dict(
        rule=rule,
        to=", ".join(rule["to"]),
        cc=", ".join(rule["cc"]),
        subject=task.build_alliance_letter_subject(),
        body=task.build_alliance_letter_text(),
        body_html=task.build_alliance_letter_html(),
        bill=receipt["bill"],
        when=receipt["when"],
        request_no=row.letters[0].email.pk,
    )
    annotate(request.user, row, draft)
    return draft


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
            "Результат проверки здесь не показан. Если ответов несколько, сверьте их вручную."
        )
        waiting[pk].response_note = waiting[pk].next_action
    for group in context.get("address_groups", ()):
        for item in group["items"]:
            row = mapping.get(item["pk"])
            if not row or not row.proposal:
                continue
            if group["purpose"] == "used" and row.state == "requested":
                if (
                    row.issues
                    or len(row.letters) != 1
                    or hasattr(row, "waiting_resolved")
                ):
                    # Keep the warning or the visible result above the old address.
                    continue
                row.action_due = row.transfer
                row.next_action = (
                    "Адрес подтверждён. Сверьте ответ в переписке. Не дублируйте запрос."
                    if item.get("address")
                    else "Подтвердите адрес из отправленного запроса. Не отправляйте его повторно."
                )
            elif group["purpose"] == "new" and row.state == "pending":
                row.action_due = row.deadline
                rule = item["rule"]
                if rule["ready"]:
                    row.next_action = "Адрес есть в правиле. Уточните, не запрашивал ли сотрудник счёт вне Flow. До проверки не отправляйте."
                else:
                    row.next_action = (
                        rule["reason"] + " Проверьте правило и переписку вне Flow."
                    )


def enabled():
    return os.environ.get("BILLY_HANDOVER_ENABLED", "1") == "1"
