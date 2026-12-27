"""One visible decision for the desk and card. No lookup, receipt or mail access."""
from dataclasses import dataclass, replace

from .book_rules import MULTIPLE
from .service import FORWARD
from .waiting import MSK


@dataclass(frozen=True)
class Guidance:
    question: str
    why: str
    action: str
    target: str
    link_label: str


_LINKS = {
    "": "",
    "history": "История отправок",
    "task": "Задача по взносу",
    "invoice": "Сверка счёта",
    "request_rule": "Правило запроса в СК",
    "forward_rule": "Правило передачи в Альянс",
}


def tip(question, why, action, target=""):
    return Guidance(question, why, action, target, _LINKS[target])


def short_date(day):
    return day.strftime("%d.%m.%Y")


def _sent(row, kind):
    for letter in row.letters:
        if letter.accepted and letter.email.kind == kind and letter.email.sent_at:
            return short_date(letter.email.sent_at.astimezone(MSK))
    return ""


# Only the categories already shown by the authenticated invoice reader are used.
# No mail text, addresses, previous decisions, amounts or projections enter these tips.
_RECEIPTS = {
    "project_review": (
        "Проверьте оригинал счёта",
        "Проверки документа не подтвердили номер полиса и сумму однозначно.",
    ),
    "multiple": (
        "Какой ответ относится к запросу?",
        "В переписке несколько возможных ответов.",
    ),
    "relation": (
        "Проверьте, на какой запрос пришёл ответ",
        "Связь письма с этим запросом не подтверждена.",
    ),
    "no_pdf": (
        "Найдите счёт в ответе страховщика",
        "В ответе нет вложения в формате PDF.",
    ),
    "many_pdf": ("Какой из файлов — нужный счёт?", "В ответе несколько PDF."),
    "uncertain": ("Проверьте ответ вручную", "Проверку ответа не удалось завершить."),
    "no_label": ("Найдите итог к оплате", "В счёте не найдена строка с итогом."),
    "no_rubles": (
        "Уточните сумму в рублях",
        "В счёте не удалось определить итог в рублях.",
    ),
    "policy_missing": (
        "Найдите номер полиса в счёте",
        "Билли не смог прочитать номер полиса.",
    ),
    "policy_other": (
        "Проверьте номер полиса",
        "В документе указан другой номер полиса.",
    ),
    "stale": (
        "Сверьте счёт заново вручную",
        "После предыдущей сверки данные изменились.",
    ),
    "withdrawal": (
        "Какой счёт сейчас действует?",
        "Страховщик мог отменить или заменить счёт.",
    ),
    "policy": (
        "К какому полису относится счёт?",
        "Номер полиса в документе не подтверждён.",
    ),
    "currency": ("Проверьте валюту в счёте", "Валюта платежа не подтверждена."),
    "amount": (
        "Уточните итог к оплате",
        "Не удалось однозначно определить сумму в счёте.",
    ),
    "conflict": (
        "Какая сумма верна?",
        "В письме или документе указаны противоречивые суммы.",
    ),
    "document": (
        "Проверьте документ страховщика",
        "Не удалось подтвердить, что перед нами один счёт.",
    ),
    "oversize": (
        "Откройте исходный счёт",
        "Текст слишком длинный для автоматической сверки.",
    ),
    "document_unavailable": (
        "Откройте исходный PDF",
        "Билли не удалось прочитать счёт.",
    ),
    "denied": ("Проверьте счёт вручную", "Разрешения на чтение ответа не было."),
    "review": ("Проверьте ответ вручную", "Сверка не завершена."),
}


def _invoice(row, status, forward_missing):
    if row.invoice_tone == "conflict":
        return tip(
            "Сумма в счёте верна?",
            "Сумма счёта отличается от суммы в графике.",
            "Сверьте оригинал с графиком. Пока не передавайте счёт в Альянс.",
            "invoice",
        )
    if row.invoice_tone == "requested":
        if forward_missing:
            return tip(
                "Кому в Альянсе передать счёт?",
                "Суммы предварительно совпали. Адресаты не подтверждены.",
                "Сверьте оригинал. Пока не отправляйте письмо.",
                "forward_rule",
            )
        return tip(
            "Сверьте оригинал счёта",
            "Сумма предварительно совпала с графиком.",
            "Проверьте полис, сумму и реквизиты. Убедитесь, что счёт ещё не отправляли.",
            "invoice",
        )
    key = row.invoice_detail if row.invoice_detail in _RECEIPTS else status
    question, why = _RECEIPTS.get(
        key, ("Проверьте ответ вручную", "Билли не смог подтвердить результат сверки.")
    )
    return tip(
        question,
        why,
        "Сверьте ответ, номер полиса и сумму с графиком. Пока не передавайте счёт в Альянс.",
        "invoice",
    )


def _pending(row, today, request_missing, forward_missing):
    when = short_date(row.deadline)
    overdue = row.deadline < today
    timing = (
        f"Срок запроса прошёл {when}."
        if overdue
        else (
            f"Срок запроса сегодня, {when}."
            if row.deadline == today
            else f"Запрос нужен к {when}."
        )
    )
    if request_missing:
        reason = (
            "У страховщика несколько адресов."
            if MULTIPLE in row.visible_issues
            else "Адрес запроса не подтверждён."
        )
        return tip(
            "Кому в страховой компании направить запрос счёта?",
            f"{timing} {reason}",
            "Выберите адрес для этого страховщика и филиала.",
            "request_rule",
        )
    if forward_missing:
        return tip(
            "Кому в Альянсе передать счёт?",
            f"{timing} Адрес СК есть. Получатели в Альянсе не подтверждены.",
            "Уточните, есть ли отдельное правило для менеджера сделки.",
            "forward_rule",
        )
    if row.deadline <= today:
        return tip(
            "Счёт уже запрашивали?",
            f"{timing} Отправка не подтверждена.",
            "Проверьте переписку вне Flow и отметки в задаче. Не отправляйте запрос повторно.",
            "task",
        )
    return tip(
        "Срок запроса ещё не наступил",
        timing,
        "До этой даты проверьте, не запрашивали ли счёт вне Flow.",
        "task",
    )


def _requested(row, forward_missing):
    status = getattr(row, "invoice_status", None)
    if status and status != "absent":
        return _invoice(row, status, forward_missing)
    if not row.waiting:
        return tip(
            "Уточните, что ответил страховщик",
            "Отправка запроса отмечена, итог по взносу неясен.",
            "Сверьте письма с задачей и перепиской вне Flow. Не отправляйте запрос повторно.",
            "history",
        )
    wait = row.waiting
    timing = f"Передача в Альянс — {short_date(row.transfer)}."
    if wait.overdue:
        timing = f"Срок передачи в Альянс прошёл {short_date(row.transfer)}."
    reminder = (
        ""
        if getattr(row, "response_note", "")
        else " Не отправляйте запрос повторно из почты."
    )
    why = f"{wait.elapsed.capitalize()}. {timing}"
    if wait.urgent or wait.remind:
        return tip(
            "Страховщик уже прислал счёт?" if wait.urgent else "Счёт пришёл напрямую?",
            why,
            ("Проверьте служебную почту сегодня. " if wait.urgent else "")
            + "Сверьте переписку с менеджером."
            + reminder,
            "history",
        )
    return tip(
        "Ждём ответа страховщика",
        why,
        "Если счёт пришёл напрямую, сверьте его с графиком." + reminder,
        "history",
    )


def _problems(row, issues):
    """Ordered causes. A higher-priority alert must not hide an unresolved claim."""
    due = short_date(row.payment.due_date)
    duplicate = next((i for i in issues if i.startswith("Риск дубля")), None)
    if duplicate or any("несколько успешных попыток" in i for i in issues):
        repeats = [issue for issue in issues if issue.startswith("Риск дубля")]
        twice = False
        if len(repeats) > 1:
            reason = "Есть повторные запросы в СК и передачи в Альянс. Проверьте обе группы писем."
        elif duplicate:
            name = (
                "с запросом в СК"
                if "запрос в СК" in duplicate
                else "со счётом в Альянс"
            )
            count = duplicate.rsplit(" ", 1)[-1].rstrip(".")
            accepted = row.requests if "запрос в СК" in duplicate else row.forwards
            twice = (
                count == "2"
                and accepted == 2
                and not any("несколько успешных попыток" in i for i in issues)
            )
            reason = f"Писем {name} — {count}."
        else:
            reason = "У одного письма несколько успешных попыток отправки."
        yield "duplicate", tip(
            "Второе письмо отправили намеренно?"
            if twice
            else "Все эти отправки были нужны?",
            reason,
            "Сверьте получателей и время отправки. Повторно ничего не отправляйте.",
            "history",
        )
    if row.payment.alliance_paid:
        yield "payment", tip(
            "Когда Альянс оплатил взнос?",
            f"Оплата отмечена без даты. По графику — {due}.",
            "Сверьте дату с подтверждением оплаты. Пока не запрашивайте новый счёт.",
            "task",
        )
    if not row.source_available:
        yield "source", tip(
            "Проверьте историю писем",
            "Flow не смог получить сведения об отправках.",
            "Обратитесь к администратору. До восстановления истории ничего не отправляйте.",
            "task",
        )
    if row.state == "unknown":
        yield "unknown", tip(
            "Письмо действительно ушло?",
            "Нет достоверного результата отправки.",
            "Сверьте последние попытки и папку «Отправленные». Не отправляйте письмо повторно.",
            "history",
        )
    if row.state == "conflict" or any(i.startswith("Письмо №") for i in issues):
        yield "conflict", tip(
            "Сверьте отметки об отправке",
            "Статус письма не совпадает с историей попыток.",
            "Сверьте даты и итог последней попытки. Не отправляйте письмо повторно.",
            "history",
        )
    if row.state == "preparation" or "Сбой подготовки до начала отправки." in issues:
        yield "preparation", tip(
            "Проверьте, почему письмо не подготовилось",
            "Ошибка возникла до начала отправки.",
            "Сверьте адреса и вложения в задаче. Проверьте другие попытки отправки.",
            "history",
        )
    if row.state == "refused" or "Получен подтверждённый отказ SMTP." in issues:
        yield "refused", tip(
            "Уточните причину отказа",
            "Почтовая служба отклонила письмо.",
            "Сверьте адрес и отправки. Не дублируйте письмо.",
            "history",
        )
    if any(i.startswith("Нет периода") for i in issues):
        yield "period", tip(
            "Проверьте месяц взноса",
            f"Для взноса на {due} нет месяца в «Очередных взносах».",
            "Сверьте дату в графике и список месяцев в разделе «Платежи».",
            "task",
        )
    if not row.task:
        yield "task", tip(
            "Почему нет задачи по взносу?",
            f"Взнос на {due} есть в графике, но задачи нет.",
            "Сверьте полис и дату в разделе «Очередные взносы». Уточните, не работали ли со взносом вне Flow.",
            "task",
        )
    if any(i.startswith("Период задачи") for i in issues):
        yield "month", tip(
            "За какой месяц этот взнос?",
            f"Задача за {row.task.period.code}, дата по графику — {due}.",
            "Сравните месяц задачи с датой платежа по полису. До сверки не запрашивайте счёт.",
            "task",
        )
    if any(i.startswith("Срок запроса в задаче") for i in issues):
        deadline = row.task.invoice_request_deadline
        actual = short_date(deadline) if deadline else "не указан"
        yield "deadline", tip(
            "Уточните срок запроса",
            f"В задаче срок — {actual}, по графику — {short_date(row.deadline)}.",
            "Сверьте дату взноса и срок в задаче. Не дублируйте запрос.",
            "task",
        )
    if any(i.startswith("ДФА") for i in issues):
        yield "contract", tip(
            "Договор ещё действует?",
            "Договор отмечен действующим, но есть дата закрытия."
            if row.payment.policy.dfa_active
            else "Договор закрыт без даты.",
            "Сверьте дату закрытия договора и дату взноса. Уточните, нужен ли счёт.",
            "task",
        )
    issues = [
        i
        for i in issues
        if i.startswith(
            (
                "Неизвестный статус",
                "В задаче",
                "Данные о",
                "Последнее изменение",
                "В истории",
            )
        )
    ]
    if issues or row.state == "marked":
        reason = (
            issues[0] if issues else "В задаче есть отметка без подтверждения отправки."
        )
        if "без подтверждения SMTP" in reason:
            reason = reason.replace(
                "без подтверждения SMTP", "без подтверждения отправки"
            )
        yield "status", tip(
            "Сверьте статус задачи",
            reason,
            "Сверьте задачу с письмами. До проверки ничего не отправляйте.",
            "history" if row.letters else "task",
        )


def annotate(row, today, *, archived, viewer_id):
    """Called after all eligibility checks, using only this viewer's visible evidence."""
    row.responsibility = ""
    if row.attention in {"help", "addresses"}:
        if not row.task:
            row.responsibility = "Нет задачи"
        elif row.task.responsible_id is None:
            row.responsibility = "Ответственный не назначен"
        elif row.task.responsible_id == viewer_id:
            row.responsibility = "Вы отвечаете за взнос"
        else:
            row.responsibility = "Другой ответственный"
    active = bool(row.proposal and not archived and not row.forwards)
    row.can_request_rule = active and row.state == "pending"
    destinations = getattr(row, "destinations", None) or {}
    missing_request = row.can_request_rule and destinations.get("request") is False
    missing_forward = active and destinations.get("forward") is False
    row.can_forward_rule = active and (
        row.state == "requested" or (row.state == "pending" and missing_forward)
    )
    issues = [i for i in row.visible_issues if i != MULTIPLE]
    problems = dict(_problems(row, issues))
    guide = next(iter(problems.values()), None)
    # Keep the identity of each current cause independent of wording and priority.
    row.question_reasons = list(problems)
    if missing_request:
        row.question_reasons.append("request_rule")
    if missing_forward and (
        row.state == "pending" or getattr(row, "invoice_tone", None) == "requested"
    ):
        row.question_reasons.append("forward_rule")
    if row.state == "pending" and row.deadline < today:
        row.question_reasons.append("overdue")
    if row.state in {"draft", "cancelled"}:
        row.question_reasons.append(row.state)
    if row.state == "requested":
        if getattr(row, "invoice_tone", None) in {"conflict", "gap", "queued"}:
            row.question_reasons.append("invoice")
        elif getattr(row, "waiting", None):
            row.question_reasons.append("waiting")
        elif getattr(row, "invoice_tone", None) in {None, "none"}:
            row.question_reasons.append("requested")
    extra = []
    if (
        active
        and row.deadline < today
        and (row.state in {"draft", "cancelled"} or (guide and row.state == "pending"))
    ):
        extra.append(f"Срок запроса прошёл {short_date(row.deadline)}.")
    if guide:
        if archived:
            extra.append("Месяц в архиве.")
        if row.payment.alliance_paid and guide.target == "history":
            extra.append("Оплата отмечена без даты.")
        if missing_request and not row.payment.alliance_paid:
            extra.append("Адрес запроса в СК не подтверждён.")
        if len(issues) > 1:
            extra.append(f"Замечаний — {len(row.visible_issues)}.")
    elif archived or not row.proposal:
        guide = tip(
            "Месяц в архиве" if archived else "Задача сейчас недоступна",
            f"Дата взноса по графику — {short_date(row.payment.due_date)}.",
            "Можно посмотреть прежние отметки. Не повторяйте отправку.",
            "history" if row.letters else "task",
        )
    elif row.state == "forwarded":
        sent = _sent(row, FORWARD)
        fact = (
            f"Счёт отправлен в Альянс {sent}."
            if sent
            else "В Flow отмечена отправка в Альянс."
        )
        guide = tip(
            "Повторно не отправляйте",
            fact + " Получение письма не подтверждено.",
            "Уточнять прежний адрес страховщика не нужно."
            if row.address_info_only
            else "По счёту больше ничего делать не нужно.",
            "history",
        )
    elif row.state == "queued":
        guide = tip(
            "Письмо ждёт отправки",
            "Письмо в очереди.",
            "Дождитесь результата. Не создавайте второе письмо.",
            "history",
        )
    elif row.state == "draft":
        guide = tip(
            "Проверьте черновик",
            "Письмо подготовлено. Отправка не подтверждена.",
            "Сверьте адрес и почту вне Flow. Не создавайте второе письмо.",
            "history",
        )
    elif row.state == "cancelled":
        guide = tip(
            "Почему отменили письмо?",
            "В Flow есть отменённое письмо.",
            "Спросите коллегу об отмене и проверьте переписку.",
            "history",
        )
    elif row.state == "pending":
        guide = _pending(row, today, missing_request, missing_forward)
    elif row.state == "requested":
        guide = _requested(row, missing_forward)
    else:
        guide = tip(
            "Проверьте статус взноса",
            "Данных для вывода недостаточно.",
            "Сверьте задачу с графиком. До проверки ничего не отправляйте.",
            "task",
        )
    if (
        missing_forward
        and guide.target != "forward_rule"
        and not row.payment.alliance_paid
    ):
        extra.append("Получатели в Альянсе не подтверждены.")
    row.guidance = replace(guide, why=" ".join([guide.why, *extra])) if extra else guide
