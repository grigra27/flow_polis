"""Read-only invoice request gaps. A branch rule also applies outside this preview."""
from collections import Counter

from django.db.models import Exists, OuterRef
from django.http import Http404
from django.utils import timezone

from apps.billing.models import BillingPeriod, BillyAddressDecision
from apps.billing.observer import addresses, book_rules, daily, recipient_review
from apps.billing.observer.service import observe_month
from apps.billing.services import add_months, visible_period_months
from .contact_profile import serves_all
from .models import Contact, Route
from .route_catalog import _query


def window(params):
    today = timezone.localdate()
    months = [m for m in visible_period_months(today) if m >= daily.FIRST]
    first = max(today.replace(day=1), daily.FIRST)
    default = [first, add_months(first, 1)]
    choices = {m.strftime("%Y-%m"): m for m in months}
    selected = params.get("requests", "next")
    if len(params.getlist("requests")) > 1 or selected not in {"next", *choices}:
        raise Http404
    return dict(
        selected=selected,
        choices=choices,
        months=default if selected == "next" else [choices[selected]],
    )


def gaps(months, pair=None):
    """Use the observer's live tasks, unpaid schedule and request-only resolver.
    Omit manual reviews: a branch rule alone cannot safely settle those.
    """
    pending = {}
    for month in months:
        period, rows = observe_month(
            month, snapshot_ids=addresses.all_ids(month), pending_only=True
        )
        if not period or period.status != BillingPeriod.STATUS_ACTIVE:
            continue
        manual = {
            pk
            for members in BillyAddressDecision.objects.filter(
                period_code=period.code, purpose="new"
            ).values_list("members", flat=True)
            for pk in members
        }
        counts = Counter((r.payment.policy_id, r.payment.due_date) for r in rows)
        for row in rows:
            p = row.payment
            if (
                (pair and pair != (p.policy.insurer_id, p.policy.branch_id))
                or row.state != "pending"
                or row.letters
                or not row.task
                or not row.task.is_actual
                or row.task.comment.strip()
                or not p.policy.dfa_active
                or p.pk in manual
                or counts[p.policy_id, p.due_date] != 1
                or any(issue != book_rules.MULTIPLE for issue in row.issues)
            ):
                continue
            pending[p.pk] = row

    newer = Route.objects.filter(
        scope=OuterRef("scope"), version__gt=OuterRef("version")
    )
    live = Route.objects.filter(~Exists(newer), purpose="request").exclude(
        status="deleted"
    )
    excluded = set(
        live.filter(payment_id__in=pending).values_list("payment_id", flat=True)
    )
    payments = {pk: r.payment for pk, r in pending.items() if pk not in excluded}
    pairs = {}
    for pk, rule in book_rules.request_rules(payments):
        if rule["ready"]:
            continue
        policy = payments[pk].policy
        key = policy.insurer_id, policy.branch_id
        group = pairs.setdefault(
            key,
            dict(
                insurer=policy.insurer.insurer_name,
                branch=policy.branch.branch_name,
                deadlines=[],
            ),
        )
        group["deadlines"].append(pending[pk].deadline)
    for group in pairs.values():
        group["deadlines"].sort()
    return pairs


def listing(period):
    pairs = gaps(period["months"])
    scopes = {f"request:{i}:{b}:None": (i, b) for i, b in pairs}
    statuses = {}
    for scope, status in (
        Route.objects.filter(scope__in=scopes)
        .order_by("-version")
        .values_list("scope", "status")
    ):
        statuses.setdefault(scopes[scope], status)
    for (i, b), group in pairs.items():
        mode = "new" if statuses.get((i, b)) in (None, "deleted") else "edit"
        group["query"] = _query(
            purpose="request",
            insurer=i,
            branch=b,
            requests=period["selected"],
            **{mode: 1},
        )
    period.update(
        pairs=sorted(
            pairs.values(), key=lambda g: (g["deadlines"][0], g["insurer"], g["branch"])
        ),
        total=sum(len(g["deadlines"]) for g in pairs.values()),
    )
    return period


def matching(pool, insurer, branch):
    """Only mark channels already authorized by services.options()."""
    contacts = Contact.objects.filter(
        insurer_id=insurer, private=False, status="active"
    ).prefetch_related("branches")
    labels = {}
    for contact in contacts:
        if serves_all(contact):
            labels[contact.pk] = "Все филиалы"
        elif any(b.pk == branch for b in contact.branches.all()):
            labels[contact.pk] = "Филиал"
    return {
        key: labels[c["stamp"][2]]
        for key, c in pool.items()
        if key.startswith("channel:") and c["stamp"][2] in labels
    }


def mark_changes(rows, latest):
    """Explain version drift only for a still-visible, unchanged mailbox."""
    if not latest or latest.status != "active" or not isinstance(latest.targets, list):
        return
    visible = {row["key"]: row for row in rows if row["key"].startswith("channel:")}
    for target in latest.targets:
        if not isinstance(target, dict) or not isinstance(target.get("key"), str):
            continue
        row = visible.get(target["key"])
        old = target.get("stamp")
        if not row or not isinstance(old, list) or len(old) != 6:
            continue
        new = row["stamp"]
        if old[0] != new[0] or old[2:5] != new[2:5]:
            continue
        changed = []
        if old[5] != new[5]:
            changed.append("карточки")
        if old[1] != new[1]:
            changed.append("почты")
        if changed:
            row["changed"] = (
                "Прежний адрес. Обновлена версия " + " и ".join(changed) + "."
            )


def preview(ctx, period, labels):
    pair = ctx["insurer_id"], ctx["branch_id"]
    group = dict(insurer=ctx["insurer"].insurer_name, branch=ctx["branch"].branch_name)
    rows = ctx["route_rows"]
    for row in rows:
        row["coverage"] = labels.get(row["key"])
    note = recipient_review.history_notes({pair: group}, visible_rows=rows)[pair]
    period.update(
        deadlines=gaps(period["months"], pair).get(pair, {}).get("deadlines", []),
        note=note,
        candidates=sum(bool(row["coverage"]) for row in rows),
    )
    return period
