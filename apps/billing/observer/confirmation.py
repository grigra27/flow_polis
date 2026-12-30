"""Employee approval on the parallel installments screen. Never send from web."""

from django.contrib import messages
from django.core import signing
from django.db import transaction
from django.http import HttpResponseForbidden, HttpResponseBadRequest
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from apps.policies.models import PaymentSchedule
from ..models import BillyLetterApproval, BillingTask
from . import approval, decisions, forward_projects
from .reviewers import allowed
from . import pilot_letters, scheduled_drafts, review_transfer
from .one_contract import Closed

SALT = "billing.installments.approval.v1"
LABELS = {
    "new": "На согласовании",
    "changed": "Проверить изменения",
    "approved": "Согласовано",
    "manual": "Отправлено вне Flow",
    "started": "Черновик подготовлен",
    "unknown": "Отправка не подтверждена",
}


def _items(context):
    return {
        i["pk"]: i
        for g in context.get("address_groups", [])
        if g["purpose"] == "new"
        for i in g["items"]
    }


def _request(payment_id, item):
    if not item or not item.get("eligible") or item["excluded"] or item["issues"]:
        return
    rule, project = item["rule"], item["project"]
    if not rule["ready"] or len(rule["to"]) != 1 or project.get("bcc"):
        return
    try:
        message = pilot_letters.staff_letter(project, "request")
    except Closed:
        return
    stage = None
    try:
        book = scheduled_drafts._book(payment_id)
        start = scheduled_drafts._read(book, "start")
        result = scheduled_drafts._read(book, "result")
        if start or result:
            stage = (
                "started"
                if start and result and start["revision"] == result["revision"]
                else "unknown"
            )
    except (Closed, OSError, ValueError, KeyError, TypeError):
        stage = "unknown"
    return dict(
        kind="request",
        rule=rule,
        digest=item["approval_digest"],
        rescheduled=bool(item.get("date_changes")),
        stage=stage,
        **message
    )


def _forward(draft):
    if (
        draft
        and draft.get("prepared")
        and draft.get("pilot_to")
        and draft.get("original_state") == "missing"
    ):
        return dict(
            kind="forward",
            rule=draft["rule"],
            digest=draft["approval_digest"],
            stage=None,
            subject=draft["subject"],
            body=draft["body"],
        )


def _status(letter, event, active):
    if letter["stage"]:
        return letter["stage"]
    if not event:
        return "new"
    if event.decision == "manual":
        return "manual"
    if (
        event.digest == letter["digest"]
        and event.pk in active
        and event.decision == ("reviewed" if letter.get("rescheduled") else "approve")
    ):
        return "approved"
    return "changed"


def annotate_page(request, context):
    """Use the same candidates before pagination. No letter content goes into the list."""
    if not allowed(request) or context.get("archived"):
        return
    context["can_confirm_installments"] = True
    items = _items(context)
    candidates = {}
    for row in context["page"]:
        if getattr(row, "_delivery_blocked", False) or not allowed(
            request, row.cluster
        ):
            continue
        pk = row.payment.pk
        letter = _request(pk, items.get(pk))
        if not letter and not request.user.is_superuser and row.state == "requested":
            letter = review_transfer.available(row)
        elif not letter and getattr(row, "invoice_tone", None) == "requested":
            # Only a signed matching invoice can warrant loading its project.
            from .views import read_card

            fresh = dict(
                month=context["month"], today=context["today"], code=context["code"]
            )
            if read_card(request, fresh, pk):
                letter = _forward(fresh.get("handover"))
        if letter:
            candidates[pk] = (row, letter)
    for kind in ("request", "forward"):
        selected = {k: v for k, v in candidates.items() if v[1]["kind"] == kind}
        if not selected:
            continue
        events = approval.latest(selected.keys(), kind)
        active = approval.valid_decisions(events.values())
        for pk, (row, letter) in selected.items():
            status = _status(letter, events.get(pk), active)
            row.confirmation_rescheduled = letter.get("rescheduled", False)
            row.confirmation_status = status
            row.confirmation_label = LABELS[status]
            row.confirmation_ready = status in ("new", "changed")
            row.confirmation_kind = kind


def attach(request, context, row):
    if not row or context.get("archived") or not allowed(request, row.cluster):
        return
    pk = row.payment.pk
    claim = forward_projects.claim(pk)
    if decisions.delivery_blocked(claim):
        return
    letter = _request(pk, _items(context).get(pk)) or _forward(context.get("handover"))
    if not letter and not request.user.is_superuser and row.state == "requested":
        letter = review_transfer.available(row)
    if not letter:
        return
    events = approval.latest([pk], letter["kind"])
    previous = events.get(pk)
    status = _status(letter, previous, approval.valid_decisions(events.values()))
    version = previous.version if previous else 0
    letter.update(
        status=status,
        label=LABELS[status],
        version=version,
        due=max(context["today"], row.deadline) if row.deadline else None,
    )
    if status in ("new", "changed"):
        letter["token"] = signing.dumps(
            [
                request.user.pk,
                pk,
                context["code"],
                letter["kind"],
                letter["digest"],
                version,
                claim.version if claim else 0,
            ],
            salt=SALT,
        )
    context["confirmation"] = letter
    return letter


@never_cache
@require_POST
@csrf_protect
def confirm(request, payment_id):
    from .views import read_card

    if not allowed(request):
        return HttpResponseForbidden()
    decision = request.POST.get("decision")
    if (
        decision not in ("approve", "manual", "reviewed")
        or not 0 < payment_id < 2**63
    ):
        return HttpResponseBadRequest()
    try:
        submitted = signing.loads(request.POST.get("token", ""), salt=SALT)
    except signing.BadSignature:
        return HttpResponseBadRequest("Откройте карточку заново.")
    if submitted[:2] != [request.user.pk, payment_id]:
        return HttpResponseForbidden()
    code = submitted[2]
    query = request.GET.copy()
    query["period"] = code
    back = reverse(
        "policies:installment",
        args=[payment_id],
        query=query,
        fragment="billy-confirmation",
    )
    with transaction.atomic():
        payment = (
            PaymentSchedule.objects.select_for_update().filter(pk=payment_id).first()
        )
        if (
            not payment
            or payment.paid_date
            or payment.alliance_paid
            or payment.due_date.strftime("%Y-%m") != code
        ):
            messages.warning(
                request, "Взнос оплачен или изменился. Письмо не согласовано."
            )
            return redirect(reverse("policies:installments", query=query))
        # Serialize two browser tabs and re-read the task, addresses and history.
        task = (
            BillingTask.objects.select_for_update()
            .filter(payment_schedule=payment)
            .first()
        )
        ctx = dict(
            month=payment.due_date.replace(day=1),
            code=code,
            today=timezone.localdate(),
            installments=True,
        )
        row = read_card(request, ctx, payment_id) if task else None
        if row and not allowed(request, row.cluster):
            return HttpResponseForbidden()
        letter = attach(request, ctx, row)
        if (
            not letter
            or not letter.get("token")
            or signing.loads(letter["token"], salt=SALT) != submitted
        ):
            messages.warning(
                request,
                "Данные или решение уже изменились. Проверьте карточку. Повторного действия не было.",
            )
            return redirect(back)
        if decision != "manual":
            expected = "reviewed" if letter.get("rescheduled") else "approve"
            if decision != expected:
                return HttpResponseBadRequest("Сверьте текущую дату и историю запроса.")
        BillyLetterApproval.objects.create(
            payment_id=payment_id,
            task_id=task.pk,
            kind=letter["kind"],
            author_id=request.user.pk,
            digest=letter["digest"],
            version=letter["version"] + 1,
            decision=decision,
        )
    messages.success(
        request,
        "Письмо согласовано. Повторно подтверждать его не нужно."
        if decision in ("approve", "reviewed")
        else "Билли не будет повторять этот шаг.",
    )
    return redirect(back)
