"""Согласование в платежах. Группы дают только право проверить свой кластер."""
import os
from collections import Counter

from django.contrib.auth import get_user_model
from django.conf import settings

from apps.accounts.context_processors import can_view_digital_employees
from apps.policies.models import PaymentSchedule
from ..services import BRANCH_GROUP_1, get_branch_ids_for_group

GROUPS = {f"Взносы Билли · Кластер {n}": n for n in (1, 2)}


def assignments():
    """Never pick an arbitrary reviewer when a group is ambiguous."""
    pairs = list(
        get_user_model()
        .objects.filter(is_active=True, groups__name__in=GROUPS)
        .values_list("pk", "groups__name")
    )
    groups = Counter(n for _, n in pairs)
    users = Counter(u for u, _ in pairs)
    return {pk: GROUPS[name] for pk, name in pairs if groups[name] == users[pk] == 1}


def assigned(request):
    user = request.user
    if not can_view_digital_employees(user) or user.is_superuser:
        return None
    if not hasattr(request, "_installment_cluster"):
        request._installment_cluster = assignments().get(user.pk)
    return request._installment_cluster


def first_month(today, cluster):
    """Не открывать пустой текущий месяц, если у сотрудника уже есть работа."""
    from apps.insurers.models import Branch
    from ..models import BillingPeriod, BillingTask
    from ..services import BRANCH_GROUP_2, add_months

    start = today.replace(day=1)
    branches = get_branch_ids_for_group(
        Branch.objects.only("branch_name"),
        BRANCH_GROUP_1 if cluster == 1 else BRANCH_GROUP_2,
    )
    due = (
        BillingTask.objects.filter(
            period__status=BillingPeriod.STATUS_ACTIVE,
            status__in=(BillingTask.STATUS_TO_REQUEST, BillingTask.STATUS_REQUESTED),
            payment_schedule__policy__branch_id__in=branches,
            payment_schedule__policy__policy_active=True,
            payment_schedule__policy__broker_participation=True,
            payment_schedule__paid_date__isnull=True,
            payment_schedule__due_date__gte=start,
            payment_schedule__due_date__lt=add_months(start, 7),
        )
        .order_by("payment_schedule__due_date")
        .values_list("payment_schedule__due_date", flat=True)
        .first()
    )
    return (due or start).strftime("%Y-%m")


def allowed(request, cluster=None):
    from ..views import user_can_send_outbound_email
    from . import handover

    if not (
        request.is_secure()
        and can_view_digital_employees(request.user)
        and os.environ.get("BILLY_ADDRESS_REVIEW", "1") == "1"
        and user_can_send_outbound_email(request.user)
        and handover.enabled()
    ):
        return False
    if request.user.is_superuser:
        return True
    mine = assigned(request)
    return mine is not None and (cluster is None or cluster == mine)


def valid_decisions(events):
    """Recheck the author for each payment, including before a scheduled action."""
    events = list(events)
    if not events:
        return set()
    admins = set(
        get_user_model()
        .objects.filter(
            pk__in={e.author_id for e in events}, is_active=True, is_superuser=True
        )
        .values_list("pk", flat=True)
    )
    valid = {e.pk for e in events if e.author_id in admins}
    if len(valid) == len(events) or settings.COMMUNICATIONS_RESTRICT_TO_SUPERUSER:
        return valid
    owners = assignments()
    checks = {e.payment_id: e for e in events if e.author_id in owners}
    payments = list(
        PaymentSchedule.objects.filter(pk__in=checks)
        .select_related("policy__branch")
        .only("policy__branch__branch_name")
    )
    first = set(
        get_branch_ids_for_group((p.policy.branch for p in payments), BRANCH_GROUP_1)
    )
    for payment in payments:
        event = checks[payment.pk]
        cluster = 1 if payment.policy.branch_id in first else 2
        if owners[event.author_id] == cluster:
            valid.add(event.pk)
    return valid
