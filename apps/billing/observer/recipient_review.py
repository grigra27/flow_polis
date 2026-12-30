"""Read-only deadline review. History explains gaps, never supplies recipients."""
from collections import Counter, defaultdict
from itertools import takewhile

from django.db.models import Exists, OuterRef, Q

from apps.address_book import directions
from apps.address_book.models import Route
from apps.policies.models import Policy
from apps.communications.models import (
    EmailDeliveryAttempt as Attempt,
    OutboundEmail as Email,
    OutboundEmailRecipient as Recipient,
)
from ..models import BillingPeriod, BillingTask
from ..services import add_months
from . import addresses, daily
from .service import REQUEST, observe_month


def _historical_directions(pairs, task_ids):
    """One policy for this branch, insurer, DFA and number. Check any surviving task."""
    if not pairs:
        return {}, {}
    tasks = dict(
        BillingTask.objects.filter(pk__in=task_ids).values_list(
            "pk", "payment_schedule__policy_id"
        )
    )
    policies = Policy.objects.filter(
        insurer_id__in={i for i, _ in pairs}, branch_id__in={b for _, b in pairs}
    ).values_list(
        "insurer_id",
        "branch_id",
        "dfa_number",
        "policy_number",
        "pk",
        "insurance_type_id",
        "insurance_type__name",
    )
    matching = {}
    for insurer, branch, dfa, number, pk, kind, name in policies:
        if (insurer, branch) not in pairs or not dfa or not number:
            continue
        key = (insurer, branch), dfa.strip().casefold(), number.strip().casefold()
        matching[key] = (
            None if key in matching else (pk, kind, directions.for_type(name))
        )
    return matching, tasks


def history_notes(groups, *, visible_rows=None):
    """One scoped read of acknowledged Flow requests. Never expose past addresses."""
    if not groups:
        return {}
    labels = defaultdict(dict)
    ambiguous = set()
    pairs = set()
    split_ids = directions.split_ids()
    condition = Q()
    for key, group in groups.items():
        branch, insurer = group["branch"], group["insurer"]
        code = group.get("direction", "")
        if key[0] in split_ids:
            if not directions.known(code):
                continue
            pairs.add(key[:2])
        label = branch.casefold(), insurer.casefold()
        if any(other[:2] != key[:2] for other in labels[label].values()):
            ambiguous.add(label)
        labels[label][code] = key
        condition |= Q(email__subject__iendswith=f" — {branch} — {insurer}")
    acknowledged = Attempt.objects.filter(
        email_id=OuterRef("email_id"),
        status=Attempt.STATUS_SENT,
        finished_at__isnull=False,
        provider_response="smtp sent count: 1",
    )
    rows = (
        (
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
            .values_list(
                "email_id",
                "email__subject",
                "recipient_type",
                "address",
                "email__object_id",
                "email__metadata__address_book",
            )
        )
        if labels
        else []
    )
    matching, tasks = _historical_directions(
        pairs, {r[4] for r in rows} if pairs else set()
    )
    series = defaultdict(dict)
    for pk, subject, role, address, task, saved in rows:
        parts = subject.casefold().rsplit(" — ", 4)
        if len(parts) != 5:
            continue
        _, dfa, policy, branch, insurer = parts
        if (branch, insurer) in ambiguous:
            continue
        options = labels.get((branch, insurer), {})
        key = options.get("")
        if not key and options:
            pair = next(iter(options.values()))[:2]
            match = matching.get((pair, dfa, policy))
            if not match:
                continue
            policy_id, kind, code = match
            if task in tasks and tasks[task] != policy_id:
                continue
            if isinstance(saved, dict) and any(
                field in saved and saved[field] != value
                for field, value in (
                    ("task", task),
                    ("purpose", "request"),
                    ("insurer_id", pair[0]),
                    ("branch_id", pair[1]),
                    ("policy_id", policy_id),
                    ("insurance_type_id", kind),
                    ("direction", code),
                )
            ):
                continue
            key = options.get(code)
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
            key = policy.insurer_id, policy.branch_id, row.direction
            group = groups.setdefault(
                key,
                dict(
                    insurer=policy.insurer.insurer_name,
                    branch=policy.branch.branch_name,
                    insurer_obj=policy.insurer,
                    direction=row.direction,
                    direction_label=row.direction_label,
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
                    cc=tuple(rule["cc"]) if valid else (),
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
    existing = {
        (insurer, branch, directions.from_scope(scope))
        for insurer, branch, scope in Route.objects.filter(
            ~Exists(newer),
            purpose="request",
            payment_id=None,
            insurer_id__in={k[0] for k in groups},
            branch_id__in={k[1] for k in groups},
        )
        .exclude(status="deleted")
        .values_list("insurer_id", "branch_id", "scope")
    }
    for key, group in groups.items():
        group["history"] = notes.get(key)
        group["edit"] = key in existing
        group["mixed"] = (
            len({(c["address"], c["cc"], c["reason"]) for c in group["cases"]}) > 1
        )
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
