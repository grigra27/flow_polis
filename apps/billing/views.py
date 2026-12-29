from datetime import date

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import DetailView, TemplateView

from apps.address_book import directions
from apps.communications.models import OutboundEmail
from apps.communications.services import (
    CommunicationsError,
    create_outbound_email,
    queue_outbound_email,
    retry_outbound_email,
)

from . import prolongation_services as prol
from .forms import AllianceEmailForm, ManualRecipientEmailForm, ProlongationEmailForm
from .mail_builders import (
    get_alliance_backup_manager,
    get_alliance_branch_extra_emails,
    get_alliance_branch_managers,
    build_alliance_forward_email_payload,
    build_insurer_request_email_payload,
    build_prolongation_forward_email_payload,
)
from .models import MONTH_NAMES_RU, BillingTask, ProlongationBatch
from .services import (
    BRANCH_GROUP_1,
    BRANCH_GROUP_2,
    BRANCH_GROUP_CHOICES,
    build_period_options,
    get_filter_options,
    get_branch_ids_for_group,
    get_tasks_queryset,
    parse_int_list_query_param,
    parse_period_code,
    preload_periods,
    resolve_selected_period,
    sync_period,
    update_task,
)

_WEEKDAY_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def _plural_days(n: int) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return "дней"
    last = n % 10
    if last == 1:
        return "день"
    if 2 <= last <= 4:
        return "дня"
    return "дней"


def _date_hint(target, today: date) -> dict:
    if target is None:
        return {"dow": "", "text": "", "tone": ""}
    delta = (target - today).days
    dow = _WEEKDAY_RU[target.weekday()]
    if delta == 0:
        return {"dow": dow, "text": "сегодня", "tone": "warn"}
    if delta == 1:
        return {"dow": dow, "text": "завтра", "tone": "warn"}
    if delta == -1:
        return {"dow": dow, "text": "вчера", "tone": "danger"}
    abs_d = abs(delta)
    word = _plural_days(abs_d)
    if delta < 0:
        return {"dow": dow, "text": f"просрочен на {abs_d} {word}", "tone": "danger"}
    if delta <= 3:
        return {"dow": dow, "text": f"через {abs_d} {word}", "tone": "warn"}
    return {"dow": dow, "text": f"через {abs_d} {word}", "tone": ""}


def _payment_context(task: BillingTask) -> str:
    payment = task.payment_schedule
    payments_in_year = task.policy.payment_schedule.filter(
        year_number=payment.year_number
    ).count()
    is_yearly = payment.installment_number == 1 and payments_in_year <= 1
    head = (
        "Годовой платёж"
        if is_yearly
        else f"Рассрочка · {payment.installment_number} из {payments_in_year}"
    )
    return f"{head} · {payment.year_number}-й год"


class BillingPeriodListView(LoginRequiredMixin, TemplateView):
    template_name = "billing/period_list.html"
    paginate_by = 50

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        periods = preload_periods()
        selected_period = resolve_selected_period(
            periods, self.request.GET.get("period")
        )
        if all(period.id != selected_period.id for period in periods):
            periods = sorted(
                [*periods, selected_period],
                key=lambda period: (period.year, period.month),
            )
        # Фоновая синхронизация выполняется Celery-задачей sync_billing_periods.
        # Здесь оставлен идемпотентный fallback на случай, если beat не запущен
        # или в выбранный период попал свежесозданный платёж.
        selected_period = sync_period(selected_period.year, selected_period.month)

        filter_options = get_filter_options()
        branches = list(filter_options["branches"])
        group1_branch_ids = get_branch_ids_for_group(branches, BRANCH_GROUP_1)
        group2_branch_ids = get_branch_ids_for_group(branches, BRANCH_GROUP_2)
        branch_name_map = {branch.id: branch.branch_name for branch in branches}
        group1_branch_names = [
            branch_name_map[branch_id]
            for branch_id in group1_branch_ids
            if branch_id in branch_name_map
        ]
        group2_branch_names = [
            branch_name_map[branch_id]
            for branch_id in group2_branch_ids
            if branch_id in branch_name_map
        ]
        requested_branch_ids = parse_int_list_query_param(self.request.GET, "branch")
        requested_branch_group = self.request.GET.get("branch_group", "")
        branch_group_ids = []
        if requested_branch_group == BRANCH_GROUP_1:
            branch_group_ids = group1_branch_ids
        elif requested_branch_group == BRANCH_GROUP_2:
            branch_group_ids = group2_branch_ids

        if requested_branch_ids:
            selected_branch_ids = requested_branch_ids
            active_branch_group = ""
            branch_ids_filter = selected_branch_ids
        elif requested_branch_group in BRANCH_GROUP_CHOICES:
            selected_branch_ids = branch_group_ids
            active_branch_group = requested_branch_group
            branch_ids_filter = selected_branch_ids
        else:
            selected_branch_ids = []
            active_branch_group = ""
            branch_ids_filter = None

        tasks_queryset = get_tasks_queryset(
            selected_period,
            self.request.GET,
            branch_ids_filter=branch_ids_filter,
        )
        paginator = Paginator(tasks_queryset, self.paginate_by)
        page_obj = paginator.get_page(self.request.GET.get("page"))

        selected_branches = [str(branch_id) for branch_id in selected_branch_ids]

        period_params = self.request.GET.copy()
        period_params.pop("period", None)
        period_params.pop("page", None)
        period_query = period_params.urlencode()
        period_query_suffix = f"&{period_query}" if period_query else ""

        def _group_filter_url(group_code):
            params = self.request.GET.copy()
            params.pop("page", None)
            params.pop("branch", None)
            params.pop("branch_group", None)
            params["period"] = selected_period.code
            params["branch_group"] = group_code
            return f"{reverse('policies:scheduled_payments')}?{params.urlencode()}"

        group1_url = _group_filter_url(BRANCH_GROUP_1)
        group2_url = _group_filter_url(BRANCH_GROUP_2)
        context.update(
            {
                "period_options": build_period_options(periods, selected_period),
                "selected_period": selected_period,
                "tasks": page_obj.object_list,
                "page_obj": page_obj,
                "paginator": paginator,
                "status_choices": BillingTask.STATUS_CHOICES,
                "selected_status": self.request.GET.get("status", "all"),
                "selected_insurer": self.request.GET.get("insurer", ""),
                "selected_branches": selected_branches,
                "active_branch_group": active_branch_group,
                "branch_group_1": BRANCH_GROUP_1,
                "branch_group_2": BRANCH_GROUP_2,
                "group1_url": group1_url,
                "group2_url": group2_url,
                "group1_branch_names": group1_branch_names,
                "group2_branch_names": group2_branch_names,
                "period_query_suffix": period_query_suffix,
                "search_query": self.request.GET.get("q", ""),
                "insurers": filter_options["insurers"],
                "branches": branches,
                "total_filtered": paginator.count,
            }
        )
        return context


class ProlongationListView(LoginRequiredMixin, TemplateView):
    """Раздел «Пролонгация»: помесячный просмотр договоров с окончанием срока
    страхования и отправка таблицы одним письмом с Excel-вложением."""

    template_name = "billing/prolongation_list.html"
    paginate_by = 50

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        months = prol.visible_prolongation_months()
        selected_year, selected_month = prol.resolve_selected_month(
            months, self.request.GET.get("period")
        )
        selected_code = f"{selected_year:04d}-{selected_month:02d}"

        requested_branch_ids = parse_int_list_query_param(self.request.GET, "branch")
        branch_ids_filter = requested_branch_ids or None

        policies_qs = prol.get_prolongation_policies(
            selected_year,
            selected_month,
            self.request.GET,
            branch_ids_filter=branch_ids_filter,
        )
        paginator = Paginator(policies_qs, self.paginate_by)
        page_obj = paginator.get_page(self.request.GET.get("page"))

        # Полное число договоров за месяц (без UI-фильтров) — именно оно
        # попадает в письмо: фильтры на странице нужны только для просмотра.
        full_month_count = prol.get_prolongation_policies(
            selected_year, selected_month
        ).count()

        batch = prol.get_existing_batch(selected_year, selected_month)
        outbound_emails = []
        if batch:
            outbound_emails = (
                OutboundEmail.objects.for_object(batch)
                .select_related("created_by", "sent_by")
                .prefetch_related("recipients", "attachments", "delivery_attempts")
            )

        filter_options = prol.get_filter_options()
        selected_label = (
            f"{MONTH_NAMES_RU.get(selected_month, selected_month)} {selected_year}"
        )

        period_params = self.request.GET.copy()
        period_params.pop("period", None)
        period_params.pop("page", None)
        period_query = period_params.urlencode()
        period_query_suffix = f"&{period_query}" if period_query else ""

        # Предпросмотр письма строим на несохранённой партии — запись в БД
        # создаётся только при фактической отправке.
        preview_batch = ProlongationBatch(year=selected_year, month=selected_month)
        month_start, month_end = prol.month_bounds(selected_year, selected_month)

        # Адрес по умолчанию — тот же резервный менеджер лизинга, что
        # подставляется в очередных взносах (ALLIANCE_BACKUP_MANAGER_ID).
        backup_manager = get_alliance_backup_manager()
        default_recipient_email = (
            (backup_manager.email or "").strip() if backup_manager else ""
        )

        context.update(
            {
                "month_options": prol.build_prolongation_month_options(
                    months, selected_year, selected_month
                ),
                "selected_code": selected_code,
                "selected_label": selected_label,
                "policies": page_obj.object_list,
                "page_obj": page_obj,
                "paginator": paginator,
                "total_filtered": paginator.count,
                "full_month_count": full_month_count,
                "selected_insurer": self.request.GET.get("insurer", ""),
                "selected_branches": [str(b) for b in requested_branch_ids],
                "search_query": self.request.GET.get("q", ""),
                "insurers": filter_options["insurers"],
                "branches": filter_options["branches"],
                "period_query_suffix": period_query_suffix,
                "month_start": month_start,
                "month_end": month_end,
                "default_recipient_email": default_recipient_email,
                "backup_manager": backup_manager,
                "outbound_emails": outbound_emails,
                "letter_subject": preview_batch.build_letter_subject(),
                "letter_text": preview_batch.build_letter_text(full_month_count),
                "letter_html": preview_batch.build_letter_html(full_month_count),
                "can_send_outbound_email": user_can_send_outbound_email(
                    self.request.user
                ),
                "prolongation_form": ProlongationEmailForm(),
                "outbound_failed_status": OutboundEmail.STATUS_FAILED,
            }
        )
        return context


class BillingTaskDetailView(LoginRequiredMixin, DetailView):
    model = BillingTask
    template_name = "billing/task_detail.html"
    context_object_name = "task"

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .select_related(
                "period",
                "responsible",
                "payment_schedule",
                "payment_schedule__policy",
                "payment_schedule__policy__client",
                "payment_schedule__policy__policyholder",
                "payment_schedule__policy__insurer",
                "payment_schedule__policy__branch",
                "payment_schedule__policy__leasing_manager",
            )
            .filter(payment_schedule__policy__broker_participation=True)
            .prefetch_related("events__user")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        task = self.object
        outbound_emails = (
            OutboundEmail.objects.for_object(task)
            .select_related("created_by", "sent_by")
            .prefetch_related("recipients", "attachments", "delivery_attempts")
        )
        branch_managers = get_alliance_branch_managers(task.payment_schedule.policy)
        context.update(
            {
                "status_choices": BillingTask.STATUS_CHOICES,
                "letter_subject": task.build_letter_subject(),
                "letter_text": task.build_letter_text(),
                "letter_html": task.build_letter_html(),
                "alliance_letter_subject": task.build_alliance_letter_subject(),
                "alliance_letter_text": task.build_alliance_letter_text(),
                "alliance_letter_html": task.build_alliance_letter_html(),
                "return_url": self.request.GET.get(
                    "next",
                    f"{reverse('policies:scheduled_payments')}?period={task.period.code}",
                ),
                "deadline_hint": _date_hint(task.invoice_request_deadline, today),
                "due_hint": _date_hint(task.payment_schedule.due_date, today),
                "payment_context": _payment_context(task),
                "outbound_emails": outbound_emails,
                "manual_recipient_form": ManualRecipientEmailForm(),
                "split_request": directions.split(task.payment_schedule.policy.insurer),
                "alliance_email_form": AllianceEmailForm(),
                "alliance_branch_managers": branch_managers,
                "alliance_branch_manager_emails": [m.email for m in branch_managers],
                "alliance_backup_manager": get_alliance_backup_manager(),
                "alliance_branch_extra_emails": get_alliance_branch_extra_emails(
                    task.payment_schedule.policy
                ),
                "can_send_outbound_email": user_can_send_outbound_email(
                    self.request.user
                ),
                "outbound_failed_status": OutboundEmail.STATUS_FAILED,
            }
        )
        return context


class BillingTaskUpdateView(LoginRequiredMixin, View):
    """Только редактирование комментария задачи.

    Статус двигается автоматически после успешной отправки писем (см.
    apps.billing.mail_handlers). Для аварийной ручной правки статуса —
    Django admin /admin/billing/billingtask/.
    """

    def post(self, request, pk):
        task = get_object_or_404(
            BillingTask,
            pk=pk,
            payment_schedule__policy__broker_participation=True,
        )
        next_url = request.POST.get("next") or task.get_absolute_url()
        comment = request.POST.get("comment")

        update_task(task, request.user, comment=comment)
        messages.success(request, "Комментарий сохранен")
        return redirect(next_url)


def user_can_send_outbound_email(user):
    """Гейт на отправку писем из системы.

    Пока флаг COMMUNICATIONS_RESTRICT_TO_SUPERUSER=True, доступ есть только у
    суперпользователей — это режим тестирования из плана. После снятия флага
    отправка доступна любому авторизованному пользователю, которому открыт
    раздел «Очередные взносы» (там же, где он меняет статусы). Все действия
    фиксируются в OutboundEmail.created_by/sent_by и в auditlog.

    Django-permission communications.send_outbound_email остаётся в БД на
    случай, если потом потребуется более тонкая ролевая модель — сейчас он
    не проверяется.
    """
    if not user.is_authenticated:
        return False
    if settings.COMMUNICATIONS_RESTRICT_TO_SUPERUSER:
        return bool(user.is_superuser)
    return True


class EmailSendPermissionMixin:
    def dispatch(self, request, *args, **kwargs):
        if not user_can_send_outbound_email(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_task(self, pk):
        return get_object_or_404(
            BillingTask.objects.select_related(
                "period",
                "responsible",
                "payment_schedule",
                "payment_schedule__policy",
                "payment_schedule__policy__client",
                "payment_schedule__policy__policyholder",
                "payment_schedule__policy__insurer",
                "payment_schedule__policy__branch",
                "payment_schedule__policy__leasing_manager",
            ),
            pk=pk,
            payment_schedule__policy__broker_participation=True,
        )

    def get_next_url(self, request, task):
        return request.POST.get("next") or task.get_absolute_url()

    def create_and_queue_email(self, request, payload, attachments=None):
        from .contact_book import snapshot

        snapshot(request, payload["content_object"], payload)
        outbound_email = create_outbound_email(
            **payload,
            created_by=request.user,
            attachments=attachments,
        )
        return queue_outbound_email(outbound_email, user=request.user)


class BillingTaskSendInsurerEmailView(
    LoginRequiredMixin, EmailSendPermissionMixin, View
):
    def post(self, request, pk):
        task = self.get_task(pk)
        next_url = self.get_next_url(request, task)
        form = ManualRecipientEmailForm(request.POST)
        if not form.is_valid():
            error_text = "Укажите корректный email получателя"
            if form.errors:
                first_errors = next(iter(form.errors.values()))
                if first_errors:
                    error_text = first_errors[0]
            messages.warning(request, error_text)
            return redirect(next_url)

        try:
            payload = build_insurer_request_email_payload(
                task, form.cleaned_data["recipient_email"]
            )
            self.create_and_queue_email(request, payload)
        except (CommunicationsError, ValidationError) as exc:
            messages.error(request, str(exc))
            return redirect(next_url)

        messages.success(request, "Письмо в СК поставлено в очередь отправки")
        return redirect(next_url)


class BillingTaskSendAllianceEmailView(
    LoginRequiredMixin, EmailSendPermissionMixin, View
):
    def post(self, request, pk):
        task = self.get_task(pk)
        next_url = self.get_next_url(request, task)
        form = AllianceEmailForm(request.POST, request.FILES)
        if not form.is_valid():
            error_text = "Проверьте email получателя и файл счета"
            if form.errors:
                first_errors = next(iter(form.errors.values()))
                if first_errors:
                    error_text = first_errors[0]
            messages.warning(request, error_text)
            return redirect(next_url)

        try:
            payload = build_alliance_forward_email_payload(
                task, form.cleaned_data["recipient_email"]
            )
            if form.cleaned_data["cc_email"]:
                payload["cc"] = form.cleaned_data["cc_email"]
            self.create_and_queue_email(
                request,
                payload,
                attachments=form.cleaned_data["invoice_file"],
            )
        except (CommunicationsError, ValidationError) as exc:
            messages.error(request, str(exc))
            return redirect(next_url)

        messages.success(request, "Письмо в Альянс поставлено в очередь отправки")
        return redirect(next_url)


class BillingTaskRetryEmailView(LoginRequiredMixin, EmailSendPermissionMixin, View):
    def post(self, request, pk, email_id):
        task = self.get_task(pk)
        next_url = self.get_next_url(request, task)
        email = get_object_or_404(
            OutboundEmail.objects.for_object(task),
            pk=email_id,
        )

        try:
            from .contact_book import check_retry

            check_retry(task, email)
            retry_outbound_email(email, user=request.user)
        except (CommunicationsError, ValidationError) as exc:
            messages.error(request, str(exc))
            return redirect(next_url)

        messages.success(request, "Письмо снова поставлено в очередь отправки")
        return redirect(next_url)


class ProlongationSendEmailView(LoginRequiredMixin, EmailSendPermissionMixin, View):
    def post(self, request):
        next_url = request.POST.get("next") or reverse("policies:prolongation")
        parsed = parse_period_code(request.POST.get("period", ""))
        if not parsed:
            messages.warning(request, "Не указан корректный период пролонгации")
            return redirect(next_url)
        year, month = parsed

        form = ProlongationEmailForm(request.POST, request.FILES)
        if not form.is_valid():
            error_text = "Укажите корректный email получателя"
            if form.errors:
                first_errors = next(iter(form.errors.values()))
                if first_errors:
                    error_text = first_errors[0]
            messages.warning(request, error_text)
            return redirect(next_url)

        policies = prol.get_prolongation_policies(year, month)
        policies_count = policies.count()
        uploaded = form.cleaned_data.get("attachment_file") or []
        if not uploaded and policies_count == 0:
            messages.warning(
                request, "За выбранный месяц нет договоров для пролонгации"
            )
            return redirect(next_url)

        batch = prol.get_or_create_batch(year, month)
        if uploaded:
            attachments = uploaded
        else:
            attachments = [prol.build_prolongation_attachment(batch, policies)]

        try:
            payload = build_prolongation_forward_email_payload(
                batch, form.cleaned_data["recipient_email"], policies_count
            )
            self.create_and_queue_email(request, payload, attachments=attachments)
        except (CommunicationsError, ValidationError) as exc:
            messages.error(request, str(exc))
            return redirect(next_url)

        messages.success(request, "Письмо пролонгации поставлено в очередь отправки")
        return redirect(next_url)
