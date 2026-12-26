"""Only facts already visible to the current viewer, no mailbox or history lookup."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    label: str
    detail: str
    state: str


def _sent(label, count, available):
    if count > 1:
        return Step(label, f"Отправлено писем · {count}. Сверьте историю.", "attention")
    if count == 1:
        return Step(label, "Письмо отправлено.", "confirmed")
    if available:
        return Step(label, "Отправка не подтверждена.", "pending")
    return Step(label, "История недоступна.", "unknown")


def annotate(row, draft=None):
    steps = [_sent("Запрос страховщику", row.requests, row.source_available)]
    row.journey_summary = ""
    if row.state == "pending" and getattr(row, "manual_reply", False):
        row.journey_summary = "Адрес из правила не указан в карточке страховщика. Ответ проверьте вручную."
        steps.append(
            Step(
                "Ответ страховщика",
                "Адрес из правила отсутствует в карточке страховщика. Если запрос ушёл на этот адрес, проверьте ответ вручную. Не повторяйте запрос.",
                "attention",
            )
        )
    tone = getattr(row, "invoice_tone", None)
    status = getattr(row, "invoice_status", None)
    if status == "absent":
        steps.append(Step("Ответ", "Прямого ответа пока нет.", "pending"))
    elif status == "stale":
        steps.append(Step("Ответ", "Данные изменились после сверки.", "attention"))
    elif status == "preliminary" and tone == "requested":
        steps.append(Step("Ответ", "С запросом связан один PDF.", "confirmed"))
        steps.append(
            Step(
                "Сверка",
                "Предварительно совпали номер полиса и сумма взноса.",
                "confirmed",
            )
        )
    elif tone in ("conflict", "gap", "queued"):
        steps.append(Step("Сверка", "Нужна проверка человеком.", "attention"))
    elif row.requests and not row.forwards:
        steps.append(Step("Сверка", "Нет доступного результата.", "unknown"))
    if row.state == "requested" and not row.forwards:
        rule = getattr(row, "destinations", {}).get("forward")
        if rule is not None:
            steps.append(
                Step(
                    "Адресаты в Альянсе",
                    "По правилу адресаты выбраны."
                    if rule
                    else "Нужно уточнить получателей.",
                    "confirmed" if rule else "attention",
                )
            )
            if not rule and status == "preliminary" and tone == "requested":
                row.journey_summary = "Получатели в Альянсе не подтверждены"
        if draft and draft["prepared"]:
            steps.append(
                Step(
                    "Проект в Flow",
                    "Готов текст для директора без вложения.",
                    "confirmed",
                )
            )
        elif draft:
            steps.append(
                Step("Проект в Flow", "Доступен только предпросмотр.", "pending")
            )
        if draft and draft["prepared"] and draft.get("original_state") == "draft":
            steps.append(
                Step(
                    "Черновик в Assistant",
                    "Один проверенный PDF. Письмо не отправлено.",
                    "confirmed",
                )
            )
        elif draft and draft.get("original_state") in ("unconfirmed", "stale"):
            steps.append(
                Step(
                    "Черновик в Assistant",
                    "Нужно проверить статус черновика. Не повторяйте операцию.",
                    "attention",
                )
            )
    steps.append(_sent("Счёт в Альянс", row.forwards, row.source_available))
    row.journey = tuple(steps)
