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

from apps.accounts.context_processors import (
    can_manage_digital_employees,
    can_view_digital_employees,
)
from .delivery import PREPARATION, SMTP_ACCEPTED

from ..models import BillingPeriod
from ..services import add_months, parse_period_code, visible_period_months
from . import attention, guidance, questions, journey, month_plan, month_summary
from .invoice_list import annotate_page, display_result
from .service import FORWARD, STATES, observe_month
from .waiting import annotate_waiting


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


def _work_sort(row):
    # A visible open question stays actionable even if the original issue has
    # just disappeared. The person who claimed it can still return the result.
    state = row.question.state if row.question else ""
    due = row.transfer if row.state == "requested" else row.deadline
    return (row.attention_priority, state != "mine", due or date.max, row.payment.pk)


def _installment_groups(request, context, selected, requested):
    """Та же классификация Билли, но фильтры применяются ко всем вкладкам."""
    from . import confirmation

    if context["archived"]:
        return {"month_all": ("Все взносы", selected)}, "month_all", None
    groups = month_summary.groups(sorted(selected, key=_work_sort))
    ordered = []
    for key in ("month_decision", "month_billy", "month_sent"):
        for row in groups[key][1]:
            row.installment_group = key
            row.held_by_other = row._open_question and (
                not row.question or row.question.state == "other"
            )
            ordered.append(row)
    groups["month_all"] = (month_summary.LABELS["month_all"], ordered)
    # Проекты могут попасть на любую страницу. Фильтруем их один раз до
    # пагинации, сохраняя три исходные группы сверки Билли без пересечений.
    context["page"] = ordered
    confirmation.annotate_page(request, context)
    eligible = None
    if context.get("can_confirm_installments"):
        eligible = [row for row in ordered if getattr(row, "confirmation_ready", False)]
    if requested is None and eligible and context.get("assigned_cluster"):
        return groups, "confirmation", eligible
    if requested == "confirmation" and eligible is not None:
        return groups, requested, eligible
    return groups, requested if requested in groups else "month_all", eligible


def _selection(
    request, month, rows, period, today, *, desk=False, installment_context=None
):
    installments = installment_context is not None
    archived = bool(period and period.status == BillingPeriod.STATUS_ARCHIVED)
    requested = request.GET.get("scope")
    month_scope = (
        not installments and not archived and requested in month_summary.LABELS
    )
    params = {} if month_scope else request.GET
    branch_ids = [v for v in params.getlist("branch") if v] if installments else []
    directions = {}
    branches = {}
    insurers = {}
    selected = []
    search = params.get("q", "").strip()[:150]
    for row in rows:
        policy = row.payment.policy
        if row.direction:
            directions[row.direction] = row.direction_label
        branches[str(policy.branch_id)] = policy.branch.branch_name
        insurers[str(policy.insurer_id)] = policy.insurer.insurer_name
        if params.get("direction") and row.direction != params["direction"]:
            continue
        if branch_ids and str(policy.branch_id) not in branch_ids:
            continue
        if (
            not installments
            and params.get("branch")
            and str(policy.branch_id) != params["branch"]
        ):
            continue
        if params.get("insurer") and str(policy.insurer_id) != params["insurer"]:
            continue
        if params.get("cluster") and str(row.cluster) != params["cluster"]:
            continue
        responsible = row.task.responsible_id if row.task else None
        if params.get("owner") == "mine" and (
            responsible is None or responsible != request.user.pk
        ):
            continue
        if params.get("owner") == "free" and responsible is not None:
            continue
        if params.get("state") and row.state != params["state"]:
            continue
        if search:
            fields = (
                policy.policy_number,
                policy.insurer.insurer_name,
                policy.branch.branch_name,
            )
            if installments:
                fields += (
                    policy.dfa_number,
                    policy.property_description,
                    policy.policyholder.client_name if policy.policyholder else "",
                    policy.client.client_name if policy.client else "",
                )
            if not any(
                search.casefold() in (field or "").casefold() for field in fields
            ):
                continue
        selected.append(row)

    # При переходе на другой месяц не теряем активный фильтр, даже если
    # в этом месяце нет строк с соответствующим филиалом или страховщиком.
    for key, options in (("branch", branches), ("insurer", insurers)):
        if params.get(key):
            options.setdefault(params[key], "Нет в этом месяце")

    # The month totals and the list share one classification, including decisions
    # and only those invoice results the signed reader allows this viewer to see.
    candidates = rows if desk and not archived else selected
    requests = [r for r in candidates if r.state == "requested" and len(r.letters) == 1]
    if requests:
        annotate_page(request, month, period, requests)
    for row in candidates:
        attention.classify(row, today, invoice_tone=getattr(row, "invoice_tone", None))
    handled, departed = questions.filter_rows(
        request, month, candidates, rows, today, archived
    )
    if params.get("handler") in {"mine", "free"}:
        visible_ids = {r.payment.pk for r in handled}
        selected = [r for r in selected if r.payment.pk in visible_ids]
    if installments:
        for branch in branch_ids:
            branches.setdefault(branch, "Нет в этом месяце")
        groups, scope, eligible = _installment_groups(
            request, installment_context, selected, requested
        )
        visible = eligible if scope == "confirmation" else groups[scope][1]
        return visible, {
            "selected_branches": branch_ids,
            "confirmation_count": len(eligible) if eligible is not None else None,
            "desk": True,
            "scope": scope,
            "month_summary": [
                (key, label, len(items)) for key, (label, items) in groups.items()
            ],
            "search": search,
            "states": STATES.items(),
            "branches": sorted(branches.items(), key=lambda item: item[1]),
            "insurers": sorted(insurers.items(), key=lambda item: item[1]),
        }
    summary = (
        month_summary.groups(rows) if not archived and (desk or month_scope) else {}
    )
    if month_scope:
        departed = []
        for row in rows:
            row.held_by_other = row._open_question and (
                not row.question or row.question.state == "other"
            )
    selected.sort(key=lambda row: row.attention_priority)
    todo = sorted(
        (r for r in selected if r.question and r.question.state in {"mine", "free"}),
        key=_work_sort,
    )

    # Карточки — альтернативные срезы одних и тех же отфильтрованных данных.
    groups = {
        "all": ("По графику", selected),
        "found": ("С задачей", [r for r in selected if r.task]),
        "missing": ("Без задачи", [r for r in selected if not r.task]),
        "review": ("Нужно проверить", [r for r in selected if r.visible_issues]),
    }
    attention_groups = attention.groups(selected)
    scopes = {**groups, **attention_groups, **summary}
    scopes["inbox"] = ("Требуют решения", todo)
    filters = ("direction", "branch", "insurer", "owner", "state", "cluster")
    filtered = bool(search or any(params.get(name) for name in filters))
    scope = requested if requested is not None else ("all" if filtered else "inbox")
    if scope not in scopes:
        scope = "all"
    return scopes[scope][1], {
        "month_summary": [
            (key, label, len(items)) for key, (label, items) in summary.items()
        ],
        "month_scope": month_scope,
        "personal_queue": bool(
            summary and len(summary["month_decision"][1]) != len(todo)
        ),
        "departed_questions": departed,
        "scope": scope,
        "scope_label": scopes[scope][0],
        "queue_count": len(scopes["inbox"][1]),
        "filtered": filtered,
        "desk": True,
        "missing_routes": attention.missing_routes(scopes[scope][1])
        if scope == "addresses"
        else [],
        "attention_counters": [
            (key, label, len(items)) for key, (label, items) in attention_groups.items()
        ],
        "counters": [
            (key, label, len(items)) for key, (label, items) in groups.items()
        ],
        "directions": sorted(directions.items()),
        "branches": sorted(branches.items(), key=lambda item: item[1]),
        "insurers": sorted(insurers.items(), key=lambda item: item[1]),
        "states": STATES.items(),
        "search": search,
    }


def actionable_rows(request, month, today, *, installments=False):
    """Rebuild the same visible queue after a return, without reserving anything."""
    from .addresses import attach

    period, rows = observe_month(month, for_display=installments)
    annotate_waiting(rows, today)
    context = dict(
        month=month,
        code=month.strftime("%Y-%m"),
        today=today,
        period=period,
        archived=bool(period and period.status == BillingPeriod.STATUS_ARCHIVED),
    )
    attach(request, context, rows)
    selected, _ = _selection(
        request,
        month,
        rows,
        period,
        today,
        installment_context=context if installments else None,
    )
    return [r for r in selected if r.question and r.question.state in {"mine", "free"}]


def _month_strip(month, today):
    """Six stable slots, starting one month before today in the current block."""
    anchor = add_months(today, -1)
    offset = (month.year - anchor.year) * 12 + month.month - anchor.month
    first = add_months(anchor, offset // 6 * 6)
    first = min(max(first, date(2, 1, 1)), date(9998, 7, 1))
    return [add_months(first, step) for step in range(6)]


def _list_context(request, month, rows, period, today, *, installment_context=None):
    installments = installment_context is not None
    selected, details = _selection(
        request,
        month,
        rows,
        period,
        today,
        desk=not installments,
        installment_context=installment_context,
    )
    size = max(1, len(selected)) if details.get("month_scope") else PAGE_SIZE
    page = Paginator(selected, size).get_page(request.GET.get("page"))
    details.update(
        page=page,
        month_strip=_month_strip(month, today),
        empty_month=not rows,
        previous=add_months(month, -1) if month > date(2, 1, 1) else None,
        following=add_months(month, 1) if month < date(9998, 12, 1) else None,
    )
    if installments:
        return details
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
    return dict(details, months=months.items(), archives=archives)


def read_card(request, context, payment_id, *, recheck=False):
    """Same fresh observation, routing and visible receipt for GET and hand-back."""
    from .addresses import attach
    from .handover import advise, project, routes
    from .one_reply import panel

    manage = can_manage_digital_employees(request.user)
    mail_access = manage and request.user.has_perm("communications.view_outboundemail")
    show_cc = mail_access and request.user.has_perm(
        "communications.view_outboundemailrecipient"
    )
    show_files = mail_access and request.user.has_perm(
        "communications.view_outboundemailattachment"
    )
    month, today = context["month"], context["today"]
    period, rows = observe_month(
        month,
        payment_id=payment_id,
        show_cc=show_cc,
        show_files=show_files,
        for_display=not recheck,
        show_history=manage,
    )
    context.update(
        period=period,
        archived=bool(period and period.status == BillingPeriod.STATUS_ARCHIVED),
    )
    if not rows:
        return None
    row = rows[0]
    annotate_waiting(rows, today)
    context.update(row=row, show_cc=show_cc, show_files=show_files)
    attach(request, context, rows)
    receipt = panel(request, row, period) if manage else None
    if recheck:
        context["one_reply"] = receipt
        advise(row, receipt, month)
    else:
        context.update(
            timeline=_timeline(row) if manage else [],
            one_reply=receipt,
            handover=project(request, row, receipt, month),
        )
    if receipt and receipt.get("invoice") and not receipt.get("ticket"):
        display_result(row, receipt)
    attention.classify(row, today, invoice_tone=getattr(row, "invoice_tone", None))
    if manage:
        routes(context)
    guidance.annotate(
        row, today, archived=context["archived"], viewer_id=request.user.pk
    )
    return row


@never_cache
@vary_on_cookie
@require_GET
def observer(request, payment_id=None, *, readiness_page=False, installments=False):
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
                        "policies:installment"
                        if installments
                        else "digital_employees:payment",
                        kwargs={"payment_id": payment_id},
                    )
                    + "?period="
                    + period
                )
        return redirect_to_login(dest)
    if not can_view_digital_employees(request.user) or (
        readiness_page and not can_manage_digital_employees(request.user)
    ):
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
        "installments": installments,
    }
    from .addresses import allowed, attach

    if installments:
        from .reviewers import assigned, first_month

        context["assigned_cluster"] = assigned(request)
        if payment_id is None and not request.GET and context["assigned_cluster"]:
            from django.shortcuts import redirect

            return redirect(
                reverse(
                    "policies:installments",
                    query={
                        "period": first_month(today, context["assigned_cluster"]),
                        "cluster": context["assigned_cluster"],
                    },
                )
            )
    if readiness_page:
        from .readiness import dashboard

        context.update(dashboard(request, today))
        response = render(request, "billing/observer/readiness.html", context)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if not installments and payment_id is None and request.GET.get("recipients") == "1":
        if not can_manage_digital_employees(request.user) or not allowed(request):
            return HttpResponseForbidden()
        from .recipient_review import review

        context.update(review(month, today, request.user), recipient_review_page=True)
        response = render(request, "billing/observer/recipient_review.html", context)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if payment_id is not None:
        if payment_id > 2**63 - 1:
            return HttpResponseNotFound()
        row = read_card(request, context, payment_id)
        if row is None:
            if installments:
                from django.contrib import messages
                from django.shortcuts import redirect

                messages.info(
                    request, "Этот взнос больше не требует проверки в выбранном месяце."
                )
                return redirect(reverse("policies:installments", query=request.GET))
            return questions.departed_card(request, context, payment_id)
        show_cc = context["show_cc"]
        questions.card(request, context, row)
        if installments:
            from . import confirmation

            context["can_confirm_installments"] = not context[
                "archived"
            ] and confirmation.allowed(request, row.cluster)
            context["last_sent_letter"] = max(
                (
                    letter
                    for letter in row.letters
                    if letter.accepted
                    and not letter.uncertain
                    and not letter.discrepancies
                    and letter.email.sent_at
                ),
                key=lambda letter: letter.email.sent_at,
                default=None,
            )
            confirmation.attach(request, context, row)
            template = "billing/observer/installment_card.html"
        else:
            template = "billing/observer/payment.html"
    else:
        context["can_review_recipients"] = can_manage_digital_employees(
            request.user
        ) and allowed(request)
        period, rows = observe_month(month, for_display=True)
        annotate_waiting(rows, today)
        context.update(
            period=period,
            archived=bool(period and period.status == BillingPeriod.STATUS_ARCHIVED),
        )
        attach(request, context, rows)
        context.update(
            _list_context(
                request,
                month,
                rows,
                period,
                today,
                installment_context=context if installments else None,
            )
        )
        if (
            not installments
            and context["scope"] == "inbox"
            and not context["filtered"]
            and not request.GET.get("handler")
            and not context["archived"]
        ):
            month_plan.attach(request, context, rows, _selection)
        # Preserve page-local historical badges for other states, without
        # re-reading requests or opening unrelated letters outside this page.
        remaining = [
            r for r in context["page"] if r.state != "requested" and len(r.letters) == 1
        ]
        if remaining:
            annotate_page(request, month, period, remaining)
        from .handover import advise

        for item in context["page"]:
            if not hasattr(item, "next_action"):
                advise(item, None, month)
        template = (
            "billing/observer/installments.html"
            if installments
            else "billing/observer/index.html"
        )
        from .handover import routes

        if can_manage_digital_employees(request.user):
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
        if payment_id is None:
            if not getattr(item, "decision_applied", False):
                guidance.annotate(
                    item, today, archived=context["archived"], viewer_id=request.user.pk
                )
            if item.question and item.question.state == "free":
                item.question.title = item.guidance.question
        journey.annotate(item, context.get("handover"))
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
            for issue in item.visible_issues
        ]
    response = render(request, template, context)
    # no-referrer may turn Origin into null on a browser POST.
    response.headers["Referrer-Policy"] = (
        "strict-origin"
        if (
            payment_id is not None
            and (
                installments
                or (row.question and (row.question.token or row.question.direct))
            )
        )
        or context.get("address_groups")
        or (context.get("one_reply") or {}).get("ticket")
        else "no-referrer"
    )
    return response
