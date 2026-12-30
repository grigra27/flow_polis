"""Короткие подписи списка. Используем только доступные сотруднику факты."""

from typing import NamedTuple

from django import template

register = template.Library()


class Caption(NamedTuple):
    title: str
    detail: str = ""
    tone: str = "normal"


# Keys come from guidance.annotate after decisions.project. Never display a
# previous question title, a mail error or an employee's answer as an action.
_ACTIONS = {
    "payment": "Уточнить дату оплаты",
    "source": "Проверить историю писем",
    "unknown": "Проверить отправку",
    "conflict": "Сверить историю писем",
    "preparation": "Проверить адреса и вложения",
    "refused": "Уточнить причину отказа",
    "period": "Сверить месяц платежа",
    "task": "Проверить график полиса",
    "month": "Сверить месяц платежа",
    "deadline": "Сверить срок запроса",
    "contract": "Проверить срок ДФА",
    "status": "Сверить задачу с письмами",
    "request_rule": "Уточнить адрес страховщика",
    "forward_rule": "Уточнить адрес в Альянсе",
    "overdue": "Проверить переписку",
    "draft": "Проверить черновик",
    "cancelled": "Уточнить причину отмены",
    "invoice": "Сверить ответ страховщика",
    "waiting": "Проверить ответ страховщика",
    "requested": "Проверить ответ страховщика",
}


@register.simple_tag
def installment_caption(row, archived):
    reasons = row.question_reasons
    if "duplicate" in reasons:
        return Caption("Возможен повтор", "Не отправляйте повторно", "risk")
    if archived:
        return Caption(row.label, "Архив")
    if row.held_by_other:
        return Caption(
            "У коллеги в работе", row.question.holder if row.question else ""
        )

    status = getattr(row, "confirmation_status", None)
    if getattr(row, "confirmation_ready", False):
        if row.confirmation_kind == "forward":
            title = "Проверить передачу счёта"
        elif getattr(row, "confirmation_rescheduled", False):
            title = "Сверить новую дату и переписку"
        else:
            title = "Проверить проект запроса"
        return Caption(title, row.confirmation_label, "review")
    if status == "approved":
        title = (
            "Проверить оригинал счёта"
            if row.confirmation_kind == "forward"
            else "Ждём проверки Билли"
        )
        return Caption(title, row.confirmation_label)
    if status in {"manual", "started", "unknown"}:
        return Caption("Не отправляйте повторно", row.confirmation_label, "risk")

    if getattr(row, "wait_until", None):
        return Caption(f"Отложено до {row.wait_until:%d.%m.%Y}", row.label)
    if getattr(row, "manual_review", None):
        return Caption(row.guidance.question, "Нужна проверка", "review")
    if row.installment_group == "month_sent":
        return Caption("Счёт передан", "В Альянс", "sent")
    if getattr(row, "decision_applied", False) and not reasons:
        return Caption(row.guidance.question, "Не отправляйте повторно")
    if row.installment_group == "month_decision":
        reason = reasons[0] if reasons else ""
        title = _ACTIONS.get(reason, "Проверить взнос")
        detail = row.label
        if reason == "payment":
            detail = "Оплата отмечена без даты"
        elif reason == "invoice" and row.invoice_tone == "conflict":
            title, detail = "Сверить сумму", "Счёт и график расходятся"
        elif reason == "request_rule":
            detail = row.direction_label or "Для запроса счёта"
        elif reason == "forward_rule":
            detail = "Для передачи счёта"
        elif reason in {"unknown", "conflict", "source", "status"}:
            detail = "Не отправляйте повторно"
        return Caption(title, detail, "review")
    if row.state == "pending":
        return Caption("Запрос по графику")
    if row.state == "requested":
        if row.forward_due:
            return Caption("Сверить оригинал счёта", row.label)
        return Caption("Ждём ответа страховщика", row.label)
    return Caption(row.label)
