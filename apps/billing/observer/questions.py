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

from apps.accounts.context_processors import can_view_digital_employees
from apps.policies.models import PaymentSchedule
from ..models import BillyQuestionEvent as Event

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


def filter_rows(request, month, selected, all_rows):
    """One query, before counters. Never confuse claim ownership with BillingTask."""
    actor = request.user
    code = month.strftime("%Y-%m")
    current = {r.payment.pk for r in all_rows}
    latest = Event.objects.filter(payment_id=OuterRef("payment_id")).order_by(
        "-version"
    )
    entries = Event.objects.filter(
        Q(payment_id__in=current) | Q(period_code=code, open=True, owner_id=actor.pk),
        version=Subquery(latest.values("version")[:1]),
    ).defer("result", "outcome", "next_step")
    by_id = {e.payment_id: e for e in entries}
    handler = request.GET.get("handler")
    rows = []
    for row in selected:
        q = row.question = state(actor, by_id.get(row.payment.pk), row)
        if handler not in {"mine", "free"} or q and q.state == handler:
            rows.append(row)
    departed = [
        dict(question=state(actor, e), payment_id=pk, code=code)
        for pk, e in by_id.items()
        if pk not in current and visible(e, actor) and handler != "free"
    ]
    return rows, departed


def _reasons(row):
    return getattr(row, "question_reasons", None) or ("review",)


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
            [actor.pk, pk, code, last.version if last else 0, action, reason], salt=SALT
        )
    q.history = tuple(
        dict(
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
        for row in actionable_rows(request, month, context["today"]):
            # The list has already resolved visibility and ownership for this viewer.
            if not row.question or row.question.state not in {"mine", "free"}:
                continue
            payment = row.payment
            if payment.pk == current or payment.due_date.replace(day=1) != month:
                continue
            query = request.GET.copy()
            query["period"] = context["code"]
            return reverse(
                "digital_employees:payment",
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
    row.question = _question(request, context["code"], pk, list(_events(pk)), row)
    context["next_question_url"] = _next_question_url(
        request, context, pk, row.question
    )


def departed_card(request, context, payment_id):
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
    context.update(
        question=q,
        payment_id=payment_id,
        next_question_url=_next_question_url(request, context, payment_id, q),
        question_notice="В этом месяце Билли больше не наблюдает взнос. Здесь остался ваш вопрос.",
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


def _stale():
    return HttpResponse("Вопрос изменился или уже взят. Обновите карточку.", status=409)


@never_cache
@require_POST
@csrf_protect
@sensitive_post_parameters("token", "result")
def respond(request, payment_id):
    from .views import read_card

    if not settings.DIGITAL_EMPLOYEES_ENABLED:
        return HttpResponseNotFound()
    if not can_view_digital_employees(request.user):
        return HttpResponseForbidden()
    try:
        actor, pk, code, version, action, reason = signing.loads(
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
    if action == "return" and (not result or len(result) > 1000 or "\x00" in result):
        return HttpResponse(
            "Опишите результат проверки, от 1 до 1000 знаков.", status=400
        )
    try:
        with transaction.atomic():
            old = _events(pk).first()
            if (old.version if old else 0) != version:
                return _stale()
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
            if payment and action == "return":
                month = payment.due_date.replace(day=1)
            context = dict(today=timezone.localdate(), month=month)
            row = read_card(request, context, pk, recheck=True)
            now = timezone.now()
            private = bool(row and getattr(row, "invoice_status", None))
            if action == "take":
                if (
                    old
                    and old.open
                    or not row
                    or row.attention not in OPEN
                    or _reasons(row)[0] != reason
                ):
                    return _stale()
                name = (
                    request.user.get_full_name().strip() or request.user.get_username()
                )
                details = dict(
                    title=row.guidance.question,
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
    except IntegrityError:
        return _stale()
    messages.success(request, message)
    query = request.GET.copy()
    query["period"] = code
    return redirect(
        reverse("digital_employees:payment", args=[pk])
        + "?"
        + query.urlencode()
        + "#question"
    )
