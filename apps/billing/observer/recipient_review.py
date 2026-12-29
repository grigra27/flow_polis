"""Read-only deadline review. History explains gaps, never supplies recipients."""
from collections import Counter, defaultdict
from itertools import takewhile

from django.db.models import Exists, OuterRef, Q

from apps.address_book.models import Route
from apps.communications.models import (
    EmailDeliveryAttempt as Attempt,
    OutboundEmail as Email,
    OutboundEmailRecipient as Recipient,
)
from ..models import BillingPeriod
from ..services import add_months
from . import addresses, daily
from .service import REQUEST, observe_month


def history_notes(groups, *, visible_rows=None):
    """One scoped read of acknowledged Flow requests. Never expose past addresses."""
    if not groups:
        return {}
    labels = {}
    condition = Q()
    for key, group in groups.items():
        branch, insurer = group["branch"], group["insurer"]
        labels[branch.casefold(), insurer.casefold()] = key
        condition |= Q(email__subject__iendswith=f" — {branch} — {insurer}")
    acknowledged = Attempt.objects.filter(
        email_id=OuterRef("email_id"),
        status=Attempt.STATUS_SENT,
        finished_at__isnull=False,
        provider_response="smtp sent count: 1",
    )
    rows = (
        Recipient.objects.filter(
            condition,
            Exists(acknowledged),
            email__kind=REQUEST,
            email__status=Email.STATUS_SENT,
            email__sent_at__isnull=False,
            email__content_type__app_label="billing",
            email__content_type__model="billingtask",
            recipient_type__in=["to", "cc"],
        )
        .order_by("-email__sent_at", "-email_id")
        .values_list("email_id", "email__subject", "recipient_type", "address")
    )
    series = defaultdict(dict)
    for pk, subject, role, address in rows:
        parts = subject.casefold().rsplit(" — ", 4)
        if len(parts) != 5:
            continue
        _, dfa, policy, branch, insurer = parts
        key = labels.get((branch, insurer))
        if (
            key
            and dfa
            and policy
            and dfa != "без дфа"
            and policy != "без номера полиса"
        ):
            series[key].setdefault((pk, policy), set()).add(
                (role, address.strip().casefold())
            )
    if visible_rows is not None:
        # Annotate only already-visible choices in one exact editor. No historical
        # addresses, message identifiers or policy numbers leave this function.
        (key,) = groups
        matches = Counter(
            address
            for recipients in series[key].values()
            for role, address in recipients
            if role == "to"
        )
        for row in visible_rows:
            row["sent_count"] = matches[row["value"].casefold()]
        if series[key]:
            variants = len({frozenset(v) for v in series[key].values()})
            count = len(series[key])
            note = (
                "Состав получателей менялся."
                if variants > 1
                else "Получатели не менялись."
            )
            return {key: f"Запросов в Flow — {count}. {note}"}
    return {key: describe(series[key]) for key in groups}


def describe(messages):
    if not messages:
        return "Нет подтверждённых запросов этой пары в истории Flow."
    last = next(iter(messages.values()))
    count = len(messages)
    variants = len({frozenset(v) for v in messages.values()})
    start = f"Запросов в Flow — {count}. "
    if variants > 1:
        start += f"Состав получателей менялся. Вариантов — {variants}. "
    if len(last) != 1 or not all(role == "to" for role, _ in last):
        return start + "В последнем запросе несколько адресатов или копия."
    tail = takewhile(lambda entry: entry[1] == last, messages.items())
    size = len({policy for (_, policy), _ in tail})
    if size < 5:
        return start + f"Подряд с одним адресатом — {size} из 5 разных полисов."
    return (
        start
        + "Нужно сверить серию с полисами и контактами. История не заменяет правило."
    )


def review(month, today, user):
    following = add_months(month, 1)
    groups = {}
    counts = Counter()
    period = None
    for due_month in (month, following):
        current, rows = observe_month(
            due_month, snapshot_ids=addresses.all_ids(due_month)
        )
        if due_month == month:
            period = current
        if not current or current.status != BillingPeriod.STATUS_ACTIVE:
            continue
        pending = [
            r for r in rows if r.state == "pending" and month <= r.deadline < following
        ]
        if not pending:
            continue
        plans = {r.payment.pk: daily.request_plan(r, today) for r in pending}
        duplicates = Counter((r.payment.policy_id, r.payment.due_date) for r in rows)
        # Keep the full payment month for the signed manual group, even if
        # only some of its members have a deadline in the requested month.
        items = {
            i["pk"]: i
            for group in addresses.groups(due_month, user)
            if group["purpose"] == "new"
            for i in group["items"]
        }
        for row in pending:
            payment = row.payment
            policy = payment.policy
            key = policy.insurer_id, policy.branch_id
            group = groups.setdefault(
                key,
                dict(
                    insurer=policy.insurer.insurer_name,
                    branch=policy.branch.branch_name,
                    insurer_obj=policy.insurer,
                    branch_obj=policy.branch,
                    cluster=row.cluster,
                    insurer_id=key[0],
                    branch_id=key[1],
                    cases=[],
                    ready=0,
                ),
            )
            item = items.get(payment.pk)
            rule = item["rule"] if item else None
            valid = bool(rule and rule["ready"])
            plan = plans[payment.pk]
            if duplicates[policy.pk, payment.due_date] > 1:
                timing = "Несколько взносов по полису на одну дату. Сверьте вручную."
            elif plan == "history":
                timing = "Проверьте предыдущие действия."
            elif not daily.in_scope(due_month, today):
                timing = "Месяц платежа пока вне очереди."
            elif plan == "blocked":
                timing = "Нужна проверка дела."
            elif plan == "later":
                timing = "Срок впереди"
            else:
                timing = "Срок наступил"
            group["cases"].append(
                dict(
                    pk=payment.pk,
                    due=payment.due_date,
                    number=policy.policy_number,
                    deadline=row.deadline,
                    timing=timing,
                    address=rule["to"][0] if valid else "",
                    reason=rule["reason"]
                    if rule
                    else "Сверьте задачу и состав группы вручную.",
                )
            )
            group["ready"] += int(valid)
            counts[due_month] += 1
    notes = history_notes(
        {k: g for k, g in groups.items() if g["ready"] < len(g["cases"])}
    )
    newer = Route.objects.filter(
        scope=OuterRef("scope"), version__gt=OuterRef("version")
    )
    existing = set(
        Route.objects.filter(
            ~Exists(newer),
            purpose="request",
            payment_id=None,
            insurer_id__in={k[0] for k in groups},
            branch_id__in={k[1] for k in groups},
        )
        .exclude(status="deleted")
        .values_list("insurer_id", "branch_id")
    )
    for key, group in groups.items():
        group["history"] = notes.get(key)
        group["edit"] = key in existing
        group["mixed"] = len({(c["address"], c["reason"]) for c in group["cases"]}) > 1
        group["cases"].sort(key=lambda c: (c["deadline"], c["pk"]))
    return dict(
        period=period,
        archived=False,
        pairs=sorted(
            groups.values(),
            key=lambda g: (g["cases"][0]["deadline"], g["insurer"], g["branch"]),
        ),
        total=sum(counts.values()),
        confirmed=sum(g["ready"] for g in groups.values()),
        breakdown=counts.items(),
        previous=add_months(month, -1) if month.year > 2 else None,
        following=following if following.year <= 9998 else None,
    )
