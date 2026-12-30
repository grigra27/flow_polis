"""One owner per instalment. An answer is evidence, never a workflow command."""
from dataclasses import dataclass
from datetime import date, datetime

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from apps.accounts.context_processors import can_manage_digital_employees
from apps.policies.models import PaymentSchedule
from ..models import BillyQuestionEvent as Event
from . import decisions, paid_questions

SALT = "billing.billy.question.v1"
OPEN = {"help", "addresses"}


@dataclass
class Question:
    state: str
    title: str = ""
    holder: str = ""
    since: datetime | None = None
    token: str = ""
    history: tuple = ()
    direct: str = ""
    mode: str = ""


def visible(event, user):
    # Never disclose another employee's private invoice findings or text.
    return not event.private or event.owner_id == user.pk and user.is_superuser


def state(user, event, row=None):
    if event and event.open:
        if visible(event, user):
            return Question(
                "mine" if event.owner_id == user.pk else "other",
                event.title,
                event.owner_name,
                event.since,
            )
        if row and row.attention in OPEN:
            return Question("other")
        return None
    if row and row.attention in OPEN:
        return Question("free")
    if event and visible(event, user):
        return Question("done", event.title, event.owner_name, event.since)


def filter_rows(request, month, selected, all_rows, today=None, archived=False):
    """One query, before counters. Never confuse claim ownership with BillingTask."""
    actor = request.user
    code = month.strftime("%Y-%m")
    current = {r.payment.pk for r in all_rows}
    latest = Event.objects.filter(payment_id=OuterRef("payment_id")).order_by(
        "-version"
    )
    entries = (
        Event.objects.filter(
            Q(payment_id__in=current)
            | Q(period_code=code, open=True, owner_id=actor.pk),
            version=Subquery(latest.values("version")[:1]),
        )
        .exclude(
            ~Q(payment_id__in=current),
            payment_id__in=PaymentSchedule.objects.filter(
                paid_date__isnull=False
            ).values("pk"),
        )
        .defer("result", "next_step")
    )
    by_id = {e.payment_id: e for e in entries}
    handler = request.GET.get("handler")
    rows = []
    for row in selected:
        last = by_id.get(row.payment.pk)
        if today and last and last.decision_data and visible(last, actor):
            from . import guidance

            guidance.annotate(row, today, archived=archived, viewer_id=actor.pk)
            decisions.project(row, last, today, actor.pk, archived)
        # A hidden claim must still keep this payment out of routine work.
        row._open_question = bool(last and last.open)
        row._delivery_blocked = decisions.delivery_blocked(last)
        q = row.question = state(actor, last, row)
        if handler not in {"mine", "free"} or q and q.state == handler:
            rows.append(row)
    departed = [
        dict(question=state(actor, e), payment_id=pk, code=code)
        for pk, e in by_id.items()
        if pk not in current and visible(e, actor) and handler != "free"
    ]
    return rows, departed if can_manage_digital_employees(actor) else []


def _reasons(row):
    return getattr(row, "question_reasons", None) or ("review",)


def _request_scope(row, reason):
    if reason == "request_rule" and row and row.direction:
        policy = row.payment.policy
        return [
            [
                policy.pk,
                policy.insurer_id,
                policy.branch_id,
                policy.insurance_type_id,
                row.direction,
            ]
        ]
    return []


def _question(request, code, pk, events, row=None):
    actor = request.user
    last = events[0] if events else None
    q = state(actor, last, row)
    if not q:
        return None
    if q.state == "free":
        q.title = row.guidance.question
    if q.state in {"free", "mine"}:
        # Only taking a question binds the reason; a return MUST accept corrected data.
        action, reason = (
            ("take", _reasons(row)[0]) if q.state == "free" else ("return", "")
        )
        q.token = signing.dumps(
            [
                actor.pk,
                pk,
                code,
                last.version if last else 0,
                action,
                reason,
                *_request_scope(row, reason),
            ],
            salt=SALT,
        )
    q.history = tuple(
        dict(
            automatic=decisions.action(e) in {"auto_paid", "auto_rule"},
            holder=e.owner_name,
            since=e.since,
            title=e.title,
            result=e.result,
            checked_at=e.checked_at,
            outcome=e.outcome,
            next_step=e.next_step,
            open=e.open,
        )
        for e in events
        if e.checked_at and visible(e, actor)
    )
    return q


def _events(pk):
    return Event.objects.filter(payment_id=pk).order_by("-version")


def _next_question_url(request, context, current, question):
    """First remaining visible question in the same filtered queue, without claiming it."""
    if not question or question.state != "done":
        return ""
    try:
        from .views import actionable_rows

        month = context["month"]
        options = {"installments": True} if context.get("installments") else {}
        for row in actionable_rows(request, month, context["today"], **options):
            # The list has already resolved visibility and ownership for this viewer.
            if not row.question or row.question.state not in {"mine", "free"}:
                continue
            payment = row.payment
            if payment.pk == current or payment.due_date.replace(day=1) != month:
                continue
            query = request.GET.copy()
            query["period"] = context["code"]
            return reverse(
                "policies:installment"
                if context.get("installments")
                else "digital_employees:payment",
                args=[payment.pk],
                query=query,
                fragment="question",
            )
    except Exception:
        # A failing optional queue lookup must not hide the completed answer.
        return ""
    return ""


def card(request, context, row):
    pk = row.payment.pk
    manage = can_manage_digital_employees(request.user)
    source = _events(pk)
    events = list(source if manage else source.defer("result", "next_step")[:1])
    last = events[0] if events else None
    if last and visible(last, request.user):
        decisions.project(
            row, last, context["today"], request.user.pk, context["archived"]
        )
    if not manage:
        # Показываем состояние вопроса без комментариев и подписей действий.
        row.question = state(request.user, last, row)
        return
    row.question = q = _question(request, context["code"], pk, events, row)
    if q and (q.state in {"free", "mine"} or getattr(row, "wait_until", None)):
        decisions.configure(q, row, request, context["today"])
        if q.state == "mine" and last.reason not in _reasons(row):
            q.mode = "finish"
        if q.mode == "review" and q.state == "free":
            q.mode = ""  # Принять переданную коллегой ручную проверку.
        if q.mode or q.state == "mine":
            q.direct = signing.dumps(
                [
                    request.user.pk,
                    pk,
                    context["code"],
                    last.version if last else 0,
                    "decide",
                    last.reason if q.mode == "finish" else _reasons(row)[0],
                    decisions.signature(row, context),
                    *_request_scope(
                        row, last.reason if q.mode == "finish" else _reasons(row)[0]
                    ),
                ],
                salt=SALT,
            )
    context["next_question_url"] = _next_question_url(
        request, context, pk, row.question
    )


def departed_card(request, context, payment_id):
    if not can_manage_digital_employees(request.user):
        return HttpResponseNotFound()
    events = list(_events(payment_id))
    if (
        not events
        or events[0].owner_id != request.user.pk
        or events[0].period_code != context["code"]
    ):
        return HttpResponseNotFound()
    q = _question(request, context["code"], payment_id, events)
    if not q:
        return HttpResponseNotFound()
    paid = PaymentSchedule.objects.filter(
        pk=payment_id, paid_date__isnull=False
    ).exists()
    if paid:
        q.state, q.token = "done", ""
    context.update(
        question=q,
        payment_id=payment_id,
        next_question_url=_next_question_url(request, context, payment_id, q),
        question_notice=(
            "Взнос оплачен. Вопрос больше не требует решения."
            if paid
            else "Взнос больше не входит в этот месяц. Сверьте изменения в графике."
        ),
    )
    response = render(request, "billing/observer/question_only.html", context)
    response.headers["Referrer-Policy"] = "strict-origin"
    return response


_CHECKS = {
    "request_rule": "Билли заново проверил адрес запроса в страховую компанию.",
    "forward_rule": "Билли заново проверил получателей счёта в Альянсе.",
    "payment": "Билли сверил отметку об оплате с датой в графике.",
    "duplicate": "Билли проверил число писем и попыток отправки.",
    "invoice": "Билли проверил доступный в Flow результат сверки счёта.",
    "waiting": "Билли проверил срок ожидания и отметки об ответе в Flow.",
    "overdue": "Билли проверил срок запроса и отправки в Flow.",
    "contract": "Билли проверил статус договора и дату закрытия.",
}


def _verdict(old, row, payment):
    if not row:
        if payment and payment.paid_date:
            return (
                False,
                f"В графике появилась дата оплаты {payment.paid_date:%d.%m.%Y}. Вопрос закрыт.",
                "Взнос больше не требует запроса счёта.",
            )
        return (
            False,
            "Билли проверил график. Взнос больше не входит в наблюдение.",
            "Сверьте актуальный график в Flow. Не повторяйте отправку.",
        )
    check = _CHECKS.get(
        old.reason, "Билли заново сверил график, задачу и историю писем в Flow."
    )
    if (
        old.private
        and row.state == "requested"
        and not getattr(row, "invoice_status", None)
    ):
        return (
            True,
            check + " Сверка ответа сейчас недоступна. Вопрос остаётся открытым.",
            "Проверьте доступность результата в карточке и верните вопрос ещё раз.",
        )
    remains = old.reason in _reasons(row) and row.attention in OPEN
    if remains:
        outcome = "Причина осталась. Вопрос остаётся открытым."
    elif row.attention in OPEN:
        outcome = "Прежняя причина устранена. Есть другой вопрос."
    else:
        outcome = "Прежний вопрос закрыт."
    step = row.guidance
    title = (
        step.question
        if step.question.endswith((".", "!", "?"))
        else step.question + "."
    )
    return (
        remains,
        f"{check} {outcome} {step.why}",
        f"{title} {step.action}",
    )


def _closed(request, code, installments):
    messages.success(request, "Данные уже обновлены. Вопрос закрыт автоматически.")
    query = request.GET.copy()
    query["period"] = code
    return redirect(
        reverse(
            "policies:installments" if installments else "digital_employees:index",
            query=query,
        )
    )


def _stale():
    return HttpResponse("Вопрос изменился или уже взят. Обновите карточку.", status=409)


@never_cache
@require_POST
@csrf_protect
@sensitive_post_parameters("token", "result")
def respond(request, payment_id, *, installments=False):
    from .views import read_card

    if not settings.DIGITAL_EMPLOYEES_ENABLED:
        return HttpResponseNotFound()
    if not can_manage_digital_employees(request.user):
        return HttpResponseForbidden()
    try:
        actor, pk, code, version, action, reason, *snapshot = signing.loads(
            request.POST.get("token", ""), salt=SALT
        )
        month = date.fromisoformat(code + "-01")
    except (signing.BadSignature, ValueError, TypeError):
        return HttpResponseForbidden()
    if (
        actor != request.user.pk
        or pk != payment_id
        or request.POST.get("action") != action
        or request.GET.get("period", code) != code
    ):
        return HttpResponseForbidden()
    result = request.POST.get("result", "").strip()
    if len(result) > 1000 or "\x00" in result:
        return HttpResponse(
            "Комментарий должен быть не длиннее 1000 знаков.", status=400
        )
    choice = request.POST.get("choice", "")
    try:
        with transaction.atomic():
            old = _events(pk).first()
            if (old.version if old else 0) != version:
                if (
                    old
                    and old.owner_id == actor
                    and decisions.action(old) in {"auto_paid", "auto_rule"}
                    and visible(old, request.user)
                ):
                    return _closed(request, code, installments)
                return _stale()
            if (
                action == "decide"
                and old
                and old.open
                and (old.owner_id != actor or not visible(old, request.user))
            ):
                return HttpResponseForbidden()
            if action == "return" and (
                not old
                or not old.open
                or old.owner_id != actor
                or not visible(old, request.user)
            ):
                return HttpResponseForbidden()
            payment = (
                PaymentSchedule.objects.filter(pk=pk)
                .only("due_date", "paid_date")
                .first()
            )
            if payment and payment.paid_date:
                paid_questions.close_if_paid(pk)
                return _closed(request, code, installments)
            if payment and action == "return":
                month = payment.due_date.replace(day=1)
            context = dict(today=timezone.localdate(), month=month)
            row = read_card(request, context, pk, recheck=True)
            now = timezone.now()
            private = bool(row and getattr(row, "invoice_status", None))
            if row and old and visible(old, request.user):
                decisions.project(
                    row, old, context["today"], actor, context["archived"]
                )
            if action == "decide":
                if not row:
                    return _stale()
                held = old and old.open
                # A recheck deliberately accepts changed evidence. A final verdict does not.
                if choice == "release" and not held:
                    return _stale()
                if (
                    choice == "check"
                    and not held
                    and reason not in {"request_rule", "forward_rule", "payment"}
                ):
                    return _stale()
                if choice != "release" and snapshot[1:] != _request_scope(row, reason):
                    return _stale()
                if choice not in {"check", "release"} and snapshot[:1] != [
                    decisions.signature(row, context)
                ]:
                    return _stale()
                if choice == "resume" and not getattr(row, "wait_until", None):
                    return _stale()
                if choice not in {"check", "release", "resume"} and (
                    row.attention not in OPEN or reason != _reasons(row)[0]
                ):
                    return _stale()
                name = (
                    request.user.get_full_name().strip() or request.user.get_username()
                )
                data = dict(decisions.carry(old), action=choice)
                keep = False
                step = ""
                if choice == "release":
                    message = "Вы освободили вопрос. Его может разобрать коллега."
                elif choice == "resume":
                    message = "Вопрос снова в очереди."
                elif choice == "check":
                    from types import SimpleNamespace

                    source = (
                        old if held else SimpleNamespace(reason=reason, private=False)
                    )
                    remains, message, step = _verdict(source, row, payment)
                    keep = bool(held and remains)
                    if remains and not keep:
                        message = "Данные ещё не изменились. " + row.guidance.action
                else:
                    try:
                        data, message = decisions.choose(
                            choice, row, old, request, context["today"]
                        )
                    except ValueError as exc:
                        return HttpResponse(
                            str(exc),
                            status=400,
                            content_type="text/plain; charset=utf-8",
                        )
                    keep = choice in decisions.REVIEW
                private = private or bool(held and old.private)
                details = dict(
                    title=old.title
                    if held and old.reason == reason
                    else row.guidance.question,
                    reason=reason,
                    owner_name=name[:255],
                    since=old.since if held else now,
                    result=result,
                    checked_at=now,
                    outcome=message,
                    next_step=step,
                    open=keep,
                    decision_data=data,
                )
            elif action == "take":
                if (
                    old
                    and old.open
                    or not row
                    or row.attention not in OPEN
                    or _reasons(row)[0] != reason
                    or snapshot != _request_scope(row, reason)
                ):
                    return _stale()
                name = (
                    request.user.get_full_name().strip() or request.user.get_username()
                )
                details = dict(
                    title=row.guidance.question,
                    decision_data=dict(decisions.carry(old), action="take"),
                    reason=reason,
                    owner_name=name[:255],
                    since=now,
                    open=True,
                )
                message = "Вы взяли вопрос. Ответственный за взнос не изменился."
            else:
                still_open, outcome, step = _verdict(old, row, payment)
                details = dict(
                    title=old.title,
                    reason=old.reason,
                    owner_name=old.owner_name,
                    since=old.since,
                    result=result,
                    decision_data=dict(decisions.carry(old), action="check"),
                    checked_at=now,
                    outcome=outcome,
                    next_step=step,
                    open=still_open,
                )
                private = old.private or private
                message = "Билли повторно проверил взнос. " + (
                    "Вопрос остаётся открытым." if still_open else "Результат сохранён."
                )
                if row:
                    code = month.strftime("%Y-%m")
            # All operations compete on (payment_id,version). No lock or write on employee records.
            Event.objects.create(
                payment_id=pk,
                period_code=code,
                version=version + 1,
                owner_id=actor,
                private=private,
                **details,
            )
            if details["open"]:
                paid_questions.schedule_check(pk)
    except IntegrityError:
        return _stale()
    if action == "decide" and choice == "check" and remains:
        messages.info(request, message)
    else:
        messages.success(request, message)
    query = request.GET.copy()
    query["period"] = code
    return redirect(
        reverse(
            "policies:installment" if installments else "digital_employees:payment",
            args=[pk],
        )
        + "?"
        + query.urlencode()
        + "#question"
    )
