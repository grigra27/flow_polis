"""Решения сотрудника. Отображение не меняет исходные письма и факты расчёта."""
from datetime import date, timedelta
from hashlib import sha256
import json

from django.urls import reverse

from apps.policies.card_edits import can_edit_card_field
from apps.policies.models import PaymentSchedule
from . import guidance

OPTIONS = {
    "request_rule": {"check"},
    "forward_rule": {"check"},
    "payment": {"check"},
    "duplicate": {"intentional", "duplicate"},
    "waiting": {"received", "remind", "wait"},
    "amount": {"invoice_valid", "correction", "manual"},
}
FOLLOW_UP = {"remind", "correction"}
REVIEW = {
    "received": ("Счёт уже получен", "Сверьте счёт и отметки в задаче по взносу."),
    "invoice_valid": (
        "Сумму счёта подтвердили",
        "Сверьте график в полисе. Изменения суммы вносятся отдельно.",
    ),
    "manual": (
        "Счёт на ручной проверке",
        "Уточните расхождение в оригинале и графике.",
    ),
}


def action(event):
    return (event.decision_data or {}).get("action") if event else None


def delivery_blocked(event):
    """Решение о повторе нельзя использовать как разрешение на ещё одну отправку."""
    return bool(
        event and (event.open or (event.decision_data or {}).get("block_delivery"))
    )


def mode(row):
    reasons = row.question_reasons
    reason = reasons[0] if reasons else None
    if reason == "invoice" and getattr(row, "invoice_tone", None) == "conflict":
        return "amount"
    if reason == "waiting" and not row.waiting:
        return ""
    return reason if reason in OPTIONS else ""


def stamp(row):
    # Одинаковые в списке и карточке поля. Без текста, адресов и содержимого файлов.
    letters = [
        (
            x.email.pk,
            x.email.kind,
            x.email.status,
            x.email.sent_at,
            [(a.attempt_number, a.finished_at, a.outcome) for a in x.attempts],
        )
        for x in row.letters
    ]
    facts = [
        row.payment.pk,
        row.payment.due_date,
        row.payment.amount,
        row.task.pk if row.task else None,
        letters,
    ]
    if getattr(row, "direction", "") and row.state == "pending":
        policy = row.payment.policy
        facts.extend(
            [
                policy.pk,
                policy.insurer_id,
                policy.branch_id,
                policy.insurance_type_id,
                row.direction,
            ]
        )
    return sha256(json.dumps(facts, default=str).encode()).hexdigest()


def signature(row, context):
    # Не разрешаем отвечать по старой вкладке, если изменились полученные сведения.
    result = context.get("one_reply") or {}
    values = [
        stamp(row),
        mode(row),
        row.question_reasons,
        row.state,
        getattr(row, "invoice_status", None),
        result.get("bill"),
        result.get("when"),
    ]
    return sha256(json.dumps(values, default=str).encode()).hexdigest()


def review_key(row):
    return [stamp(row), getattr(row, "invoice_revision", None)]


def carry(last):
    return {
        k: v
        for k, v in ((last.decision_data or {}) if last else {}).items()
        if k in ("duplicate_key", "block_delivery", "review", "review_key")
    }


def project(row, event, today, viewer_id, archived):
    """Применяем решение к текущей очереди, только пока соответствуют исходные факты."""
    if not event or not event.decision_data:
        return
    data = event.decision_data
    key = stamp(row)
    if data.get("duplicate_key") == key and "duplicate" in row.question_reasons:
        row.decision_applied = True
        row.visible_issues = [
            x
            for x in row.visible_issues
            if not (x.startswith("Риск дубля") or "несколько успешных попыток" in x)
        ]
        guidance.annotate(row, today, archived=archived, viewer_id=viewer_id)
        if row.visible_issues or row.payment.alliance_paid:
            row.attention_priority = 1
            return
        row.attention, row.attention_label, row.attention_priority = (
            "info",
            "Для сведения",
            4,
        )
        row.guidance = guidance.tip(
            "Письмо повторно отправили по ошибке"
            if data.get("block_delivery")
            else "Отправки проверены",
            "Билли остановил автоматическую отправку по этому взносу."
            if data.get("block_delivery")
            else "Все отправки были нужны.",
            "История отправок сохранена.",
            "history",
        )
        row.question_reasons = []
        return
    if (
        data.get("review") in REVIEW
        and data.get("review_key") == review_key(row)
        and (
            (data["review"] == "received" and mode(row) == "waiting")
            or (data["review"] != "received" and mode(row) == "amount")
        )
    ):
        title, hint = REVIEW[data["review"]]
        row.decision_applied = True
        row.manual_review = data["review"]
        row.guidance = guidance.tip(
            title, hint, "После проверки обновите данные в Flow.", "task"
        )
        row.waiting = None
        row.attention, row.attention_label, row.attention_priority = (
            "help",
            "Нужна проверка",
            1,
        )
        return
    if data.get("key") != key or data.get("mode") != mode(row) or event.open:
        return
    until = data.get("until")
    if (
        until
        and date.fromisoformat(until) > today
        and data.get("reasons") == row.question_reasons
        and data.get("invoice_revision") == getattr(row, "invoice_revision", None)
    ):
        row.decision_applied = True
        row.wait_until = date.fromisoformat(until)
        row.attention, row.attention_label, row.attention_priority = (
            "info",
            "Отложено",
            4,
        )
        row.guidance = guidance.tip(
            f"Отложено до {row.wait_until:%d.%m.%Y}",
            event.outcome,
            "Вопрос снова появится в очереди в этот день.",
            "history",
        )
        row.question_reasons = []


def configure(q, row, request, today):
    q.mode = mode(row)
    if getattr(row, "manual_review", None):
        q.mode = "review"
    if getattr(row, "wait_until", None):
        q.mode = "paused"
    if q.mode in ("payment", "review"):
        p = row.payment
        q.policy_url = reverse(
            "policies:detail",
            args=[p.policy_id],
            query={"payment": p.pk},
            fragment=f"installment-{p.pk}",
        )
        q.can_edit = can_edit_card_field(request.user, PaymentSchedule)
    if q.mode in ("amount", "waiting"):
        from .followup_drafts import notice

        q.tomorrow = today + timedelta(days=1)
        q.unavailable = notice(
            row, "remind" if q.mode == "waiting" else "correction", request.user
        )


def choose(choice, row, old, request, today):
    """Непосредственные решения. Нет ни записи графика, ни вызова почтового сервиса."""
    kind = mode(row)
    if choice not in OPTIONS.get(kind, ()) or getattr(row, "manual_review", None):
        raise ValueError("Обновите карточку. Этот вариант больше не доступен.")
    key = stamp(row)
    data = dict(
        carry(old), action=choice, key=key, mode=kind, reasons=row.question_reasons
    )
    if getattr(row, "invoice_revision", None):
        data["invoice_revision"] = row.invoice_revision
    if choice in ("intentional", "duplicate"):
        data["duplicate_key"] = key
        if choice == "duplicate":
            data["block_delivery"] = True
            return (
                data,
                "Письмо отправили повторно по ошибке. Билли больше не будет отправлять письма по этому взносу автоматически.",
            )
        return data, "Сотрудник подтвердил, что все отправки были нужны."
    if choice == "wait":
        try:
            day = date.fromisoformat(request.POST.get("until", ""))
        except ValueError:
            raise ValueError("Укажите дату, к которой обещали прислать счёт.") from None
        if day <= today:
            raise ValueError("Выберите дату после сегодняшнего дня.")
        data["until"] = day.isoformat()
        return data, f"Счёт обещали к {day:%d.%m.%Y}."
    if choice in REVIEW:
        data.update(review=choice, review_key=review_key(row))
        return data, REVIEW[choice][0] + ". " + REVIEW[choice][1]
    if choice in FOLLOW_UP:
        from . import followup_drafts

        problem = followup_drafts.notice(row, choice, request.user)
        if problem:
            raise ValueError(problem)
        data.update(
            source=row.letters[0].email.pk,
            snapshot=followup_drafts.snapshot(row),
            until=(today + timedelta(days=1)).isoformat(),
        )
        message = (
            "Повторный запрос" if choice == "remind" else "Запрос исправленного счёта"
        )
        return (
            data,
            message
            + " передан на подготовку по расписанию. Только для директора. Отправка не подтверждена.",
        )
    raise ValueError("Выберите решение.")
