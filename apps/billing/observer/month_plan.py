"""Работа по сроку запроса. Не создаёт задач и не разрешает отправку."""

from ..models import BillingPeriod
from . import addresses
from .service import observe_month
from .waiting import annotate_waiting


def _stage(row, today):
    if row.state == "pending" and row.deadline >= today:
        if row.deadline == today:
            return "today", "Срок запроса сегодня", ""
        return "planned", "Запрос по плану", ""
    if row.state == "queued":
        return "queued", "Письмо в очереди", "Отправка пока не подтверждена."
    if row.state == "requested":
        if getattr(row, "invoice_tone", None) == "requested":
            return "received", "Счёт получен", "Сумма предварительно совпадает."
        if getattr(row, "wait_until", None):
            return "waiting", "Ждём ответа", f"До {row.wait_until:%d.%m.%Y}"
        if row.waiting:
            return "waiting", "Ждём ответа", row.waiting.elapsed


def _items(context, rows, month, today):
    # Only the authorised address reviewer has groups with live, validated To/Cc.
    recipients = {
        item["pk"]: item["rule"]
        for group in context.get("address_groups", ())
        if group["purpose"] == "new"
        for item in group["items"]
        if item["rule"]["ready"]
    }
    for row in rows:
        if (
            not row.proposal
            or not row.payment.policy.dfa_active
            or row.payment.alliance_paid
            or row.forwards
            or row._delivery_blocked
            or (row.question and row.question.state != "done")
            or (row.deadline < month and not row.requests)
        ):
            continue
        stage = _stage(row, today)
        if stage:
            key, status, note = stage
            rule = recipients.get(row.payment.pk)
            yield dict(
                row=row,
                code=context["period"].code,
                date=row.deadline,
                stage=key,
                status=status,
                note=note,
                address=rule["to"][0] if rule else "",
                cc=rule["cc"] if rule else [],
            )


def attach(request, context, rows, select):
    """Use the classified current rows and the same queue rules across the boundary."""
    month, today, following = context["month"], context["today"], context["following"]
    plan = list(_items(context, rows, month, today))
    context["next_questions"] = 0
    if (
        following
        and BillingPeriod.objects.filter(
            year=following.year,
            month=following.month,
            status=BillingPeriod.STATUS_ACTIVE,
        ).exists()
    ):
        period, other = observe_month(following, for_display=True)
        early = [r for r in other if month <= r.deadline < following]
        if early and period and period.status == BillingPeriod.STATUS_ACTIVE:
            extra = dict(month=following, period=period, archived=False)
            annotate_waiting(early, today)
            addresses.attach(request, extra, early, pending_only=True)
            questions, _ = select(request, following, early, period, today)
            context["next_questions"] = len(questions)
            plan.extend(_items(extra, early, month, today))
    context["month_plan"] = sorted(
        plan, key=lambda item: (item["date"], item["row"].payment.pk)
    )
