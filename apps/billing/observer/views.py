from datetime import date

from django.conf import settings
from django.urls import reverse
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.http import (
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotFound,
)
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from django.views.decorators.vary import vary_on_cookie

from apps.accounts.context_processors import can_view_digital_employees
from .delivery import PREPARATION, SMTP_ACCEPTED

from ..models import BillingPeriod
from ..services import add_months, parse_period_code, visible_period_months
from .service import FORWARD, STATES, observe_month


def _timeline(row):
    facts = []
    for event in row.events:
        text = event.get_event_type_display()
        if event.new_status:
            text += f" · {event.old_status_label or '—'} → {event.new_status_label}"
        facts.append((event.created_at, "Задача", text, event.user))
    for letter in row.letters:
        email = letter.email
        source = f"Письмо № {email.pk}"
        facts.append(
            (
                email.created_at,
                source,
                f"Создано · {email.get_kind_display()}",
                email.created_by,
            )
        )
        if email.queued_at:
            facts.append((email.queued_at, source, "Поставлено в очередь", None))
        if email.sending_started_at and not letter.attempts:
            facts.append(
                (email.sending_started_at, source, "Отметка начала отправки", None)
            )
        for attempt in letter.attempts:
            label = f"Попытка № {attempt.attempt_number}"
            if attempt.started_at:
                facts.append((attempt.started_at, source, f"{label} · начало", None))
            if attempt.finished_at:
                facts.append(
                    (
                        attempt.finished_at,
                        source,
                        f"{label} · {attempt.label}",
                        email.sent_by if attempt.outcome == SMTP_ACCEPTED else None,
                    )
                )
        if email.failed_at and not letter.attempts:
            facts.append(
                (
                    email.failed_at,
                    source,
                    PREPARATION if letter.preparation else "Отметка ошибки",
                    None,
                )
            )
    return sorted(facts, key=lambda item: item[0], reverse=True)


PAGE_SIZE = 25


def _list_context(params, month, rows):
    branches = {}
    insurers = {}
    selected = []
    search = params.get("q", "").strip()[:150]
    for row in rows:
        policy = row.payment.policy
        branches[str(policy.branch_id)] = policy.branch.branch_name
        insurers[str(policy.insurer_id)] = policy.insurer.insurer_name
        if params.get("branch") and str(policy.branch_id) != params["branch"]:
            continue
        if params.get("insurer") and str(policy.insurer_id) != params["insurer"]:
            continue
        if params.get("cluster") and str(row.cluster) != params["cluster"]:
            continue
        if params.get("state") and row.state != params["state"]:
            continue
        if search and not any(
            search.casefold() in field.casefold()
            for field in (
                policy.policy_number,
                policy.insurer.insurer_name,
                policy.branch.branch_name,
            )
        ):
            continue
        selected.append(row)

    # При переходе на другой месяц не теряем активный фильтр, даже если
    # в этом месяце нет строк с соответствующим филиалом или страховщиком.
    for key, options in (("branch", branches), ("insurer", insurers)):
        if params.get(key):
            options.setdefault(params[key], "Нет в этом месяце")

    # Карточки — альтернативные срезы одних и тех же отфильтрованных данных.
    groups = {
        "all": ("По графику", selected),
        "found": ("С задачей", [r for r in selected if r.task]),
        "missing": ("Без задачи", [r for r in selected if not r.task]),
        "review": ("Нужно проверить", [r for r in selected if r.issues]),
    }
    scope = params.get("scope", "all")
    if scope not in groups:
        scope = "all"
    page = Paginator(groups[scope][1], PAGE_SIZE).get_page(params.get("page"))
    archives = list(
        BillingPeriod.objects.filter(status=BillingPeriod.STATUS_ARCHIVED).order_by(
            "-year", "-month"
        )
    )
    months = {
        m.strftime("%Y-%m"): m
        for m in visible_period_months(month)
        if 2 <= m.year <= 9998
    }
    return {
        "months": months.items(),
        "page": page,
        "scope": scope,
        "scope_label": groups[scope][0],
        "counters": [
            (key, label, len(items)) for key, (label, items) in groups.items()
        ],
        "branches": sorted(branches.items(), key=lambda item: item[1]),
        "insurers": sorted(insurers.items(), key=lambda item: item[1]),
        "states": STATES.items(),
        "search": search,
        "empty_month": not rows,
        "previous": add_months(month, -1) if month > date(2, 1, 1) else None,
        "following": add_months(month, 1) if month < date(9998, 12, 1) else None,
        "archives": archives,
    }


@never_cache
@vary_on_cookie
@require_GET
def observer(request, payment_id=None):
    if not settings.DIGITAL_EMPLOYEES_ENABLED:
        return HttpResponseNotFound()
    if not request.user.is_authenticated:
        dest = request.path
        if payment_id is not None and 0 < payment_id < 2**63:
            period = request.GET.get("period", "")
            parsed = parse_period_code(period)
            if (
                parsed
                and 2 <= parsed[0] <= 9998
                and period == f"{parsed[0]:04d}-{parsed[1]:02d}"
                and request.META.get("QUERY_STRING") == "period=" + period
            ):
                dest = (
                    reverse(
                        "digital_employees:payment", kwargs={"payment_id": payment_id}
                    )
                    + "?period="
                    + period
                )
        return redirect_to_login(dest)
    if not can_view_digital_employees(request.user):
        return HttpResponseForbidden()

    today = timezone.localdate()
    parsed = parse_period_code(request.GET.get("period", today.strftime("%Y-%m")))
    if not parsed or not 2 <= parsed[0] <= 9998:
        return HttpResponseBadRequest("Некорректный месяц.")
    month = date(*parsed, 1)
    context = {
        "today": today,
        "month": month,
        "code": month.strftime("%Y-%m"),
        "employee": settings.DIGITAL_EMPLOYEES["billy"],
    }
    from .addresses import allowed

    if payment_id is None and request.GET.get("recipients") == "1":
        if not allowed(request):
            return HttpResponseForbidden()
        from .recipient_review import review

        context.update(review(month, today, request.user))
        response = render(request, "billing/observer/recipient_review.html", context)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if payment_id is not None:
        if payment_id > 2**63 - 1:
            return HttpResponseNotFound()
        # TO, тема и автор уже доступны в карточке BillingTask. Дополнительные
        # сведения из админки требуют соответствующих прав. BCC не показываем.
        mail_access = request.user.has_perm("communications.view_outboundemail")
        show_cc = mail_access and request.user.has_perm(
            "communications.view_outboundemailrecipient"
        )
        show_files = mail_access and request.user.has_perm(
            "communications.view_outboundemailattachment"
        )
        period, rows = observe_month(
            month, payment_id=payment_id, show_cc=show_cc, show_files=show_files
        )
        if not rows:
            return HttpResponseNotFound()
        context.update(row=rows[0], timeline=_timeline(rows[0]), show_files=show_files)
        from .one_reply import panel

        context["one_reply"] = panel(request, rows[0], period)
        from .handover import project

        context["handover"] = project(request, rows[0], context["one_reply"], month)
        template = "billing/observer/payment.html"
    else:
        context["can_review_recipients"] = allowed(request)
        period, rows = observe_month(month)
        context.update(_list_context(request.GET, month, rows))
        from .invoice_list import annotate_page

        annotate_page(request, month, period, context["page"])
        from .handover import advise

        for item in context["page"]:
            if not hasattr(item, "next_action"):
                advise(item, None, month)
        template = "billing/observer/index.html"
    context.update(
        period=period,
        archived=bool(period and period.status == BillingPeriod.STATUS_ARCHIVED),
    )
    from .addresses import attach

    attach(request, context)
    from .handover import routes

    routes(context)
    if payment_id is not None:
        row = context["row"]
        row.is_card = True
        # The card prefetches only recipients visible to this viewer.
        row.visible_forward_copy = show_cc and any(
            recipient.recipient_type == "cc"
            for letter in row.letters
            if letter.accepted and letter.email.kind == FORWARD
            for recipient in letter.email.recipients.all()
        )
    # The original issue strings participate in review signatures. Translate
    # only the rendered rows, after all eligibility and revision checks.
    for item in [context["row"]] if payment_id is not None else context["page"]:
        item.issues = [
            issue.replace("без подтверждения SMTP", "без подтверждения отправки")
            .replace(
                "Получен подтверждённый отказ SMTP.",
                "Почтовая служба отклонила письмо.",
            )
            .replace(
                "Источник писем недоступен. Нет типа объекта задачи.",
                "Не удалось проверить письма по задаче. Обратитесь к администратору.",
            )
            for issue in item.issues
        ]
    response = render(request, template, context)
    # no-referrer may turn Origin into null on a browser POST.
    response.headers["Referrer-Policy"] = (
        "strict-origin"
        if context.get("address_groups")
        or (context.get("one_reply") or {}).get("ticket")
        else "no-referrer"
    )
    return response
