"""Read-only invoice request gaps. A branch rule also applies outside this preview."""
from collections import Counter

from django.db.models import Exists, OuterRef
from django.http import Http404
from django.utils import timezone

from apps.billing.models import BillingPeriod, BillyAddressDecision
from apps.billing.observer import addresses, book_rules, daily, recipient_review
from apps.billing.observer.service import observe_month
from apps.billing.services import add_months, visible_period_months
from . import directions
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
    # A payment may have moved to a different department since its exception.
    # Manual decisions still require review, even after a policy change.
    excluded = {
        pk
        for pk, scope in live.filter(payment_id__in=pending).values_list(
            "payment_id", "scope"
        )
        if not pending[pk].direction
        or directions.from_scope(scope) == pending[pk].direction
    }
    payments = {pk: r.payment for pk, r in pending.items() if pk not in excluded}
    pairs = {}
    for pk, rule in book_rules.request_rules(payments):
        if rule["ready"]:
            continue
        policy = payments[pk].policy
        code = pending[pk].direction
        key = policy.insurer_id, policy.branch_id, code
        group = pairs.setdefault(
            key,
            dict(
                insurer=policy.insurer.insurer_name,
                branch=policy.branch.branch_name,
                direction=code,
                direction_label=directions.label(code) if code else "",
                members=[],
                deadlines=[],
            ),
        )
        group["members"].append((pk, policy.pk, policy.insurance_type_id))
        group["deadlines"].append(pending[pk].deadline)
    for group in pairs.values():
        group["deadlines"].sort()
        group["members"].sort()
    return pairs


def counts(pairs):
    return dict(
        groups=len(pairs),
        total=sum(len(group["deadlines"]) for group in pairs.values()),
    )


def listing(period):
    pairs = gaps(period["months"])
    scopes = {
        directions.scope(f"request:{i}:{b}:None", code): (i, b, code)
        for i, b, code in pairs
        if code != directions.UNKNOWN
    }
    statuses = {}
    for scope, status in (
        Route.objects.filter(scope__in=scopes)
        .order_by("-version")
        .values_list("scope", "status")
    ):
        statuses.setdefault(scopes[scope], status)
    for (i, b, code), group in pairs.items():
        if code == directions.UNKNOWN:
            continue
        mode = "new" if statuses.get((i, b, code)) in (None, "deleted") else "edit"
        group["query"] = _query(
            purpose="request",
            insurer=i,
            branch=b,
            direction=code or None,
            requests=period["selected"],
            **{mode: 1},
        )
    period.update(
        pairs=sorted(
            pairs.values(),
            key=lambda g: (
                g["deadlines"][0],
                g["insurer"],
                g["branch"],
                g["direction_label"],
            ),
        ),
        **counts(pairs),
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
        if not row or not isinstance(old, list) or len(old) not in (6, 7):
            continue
        new = row["stamp"]
        if old[0] != new[0] or old[2:5] != new[2:5] or old[6:] != new[6:]:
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


def current_group(ctx, period):
    pair = ctx["insurer_id"], ctx["branch_id"]
    return gaps(period["months"], pair).get((*pair, ctx["direction"]), {})


def preview(ctx, period, labels):
    pair = ctx["insurer_id"], ctx["branch_id"]
    code = ctx["direction"]
    if code:
        pair = (*pair, code)
    group = dict(
        insurer=ctx["insurer"].insurer_name,
        branch=ctx["branch"].branch_name,
        direction=code,
    )
    rows = ctx["route_rows"]
    for row in rows:
        row["coverage"] = labels.get(row["key"])
    note = recipient_review.history_notes({pair: group}, visible_rows=rows)[pair]
    gap = ctx.get("request_group")
    if gap is None:
        gap = current_group(ctx, period)
    period.update(
        deadlines=gap.get("deadlines", []),
        note=note,
        candidates=sum(bool(row["coverage"]) for row in rows),
    )
    return period
