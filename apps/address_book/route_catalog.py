"""Read-only directory of current rules, separate from the exact lookup form."""
from collections import Counter
from urllib.parse import urlencode

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.policies.models import PaymentSchedule
from .models import Route
from .services import PURPOSES, forward_manager_scope, suggest


def _query(**params):
    return urlencode(
        {"tab": "route", **{k: v for k, v in params.items() if v is not None}}
    )


def _current():
    # A revoked, suspended or expired revision also supersedes its predecessor.
    newer = Route.objects.filter(
        scope=OuterRef("scope"), version__gt=OuterRef("version")
    )
    return Route.objects.filter(
        ~Exists(newer),
        Q(until=None) | Q(until__gte=timezone.localdate()),
        status="active",
        purpose__in=PURPOSES,
    ).order_by("scope")


def _rows(ctx, back):
    rules = list(_current())
    payments = dict(
        PaymentSchedule.objects.filter(
            pk__in=[r.payment_id for r in rules if r.payment_id]
        ).values_list("pk", "policy__leasing_manager_id")
    )
    managers = {m.pk: m for m in ctx["managers"]}
    for rule in rules:
        purpose, insurer, branch, payment = (
            rule.purpose,
            rule.insurer_id,
            rule.branch_id,
            rule.payment_id,
        )
        specific = None
        if rule.scope != f"{purpose}:{insurer}:{branch}:{payment}":
            if purpose != "forward" or insurer or payment or not branch:
                continue
            suffix = rule.scope.rsplit(":m:", 1)[-1]
            if not suffix.isascii() or not suffix.isdigit() or len(suffix) > 18:
                continue
            specific = int(suffix)
            if specific not in managers or rule.scope != forward_manager_scope(
                branch, specific
            ):
                continue
        if payment is not None and (not payment or payment not in payments):
            continue
        if purpose == "forward" and not payment and insurer:
            continue  # The editor only supports branch-wide forwarding here.
        targets = rule.targets
        if not isinstance(targets, list) or not all(
            isinstance(t, dict)
            and isinstance(t.get("key"), str)
            and t.get("role") in ("to", "cc")
            and isinstance(t.get("stamp"), list)
            for t in targets
        ):
            continue
        manager = specific or payments.get(payment)
        legacy = False
        if not specific and not payment and purpose == "forward":
            # A manager can work in a different branch. Use only their ID as
            # lookup input. Never display a saved target or a historical address.
            stamp = next((t["stamp"] for t in targets if t["key"] == "manager"), None)
            if stamp is not None:
                if (
                    len(stamp) != 3
                    or type(stamp[1]) is not int
                    or stamp[1] not in managers
                ):
                    continue
                manager = stamp[1]
                legacy = True
        answer = suggest(
            purpose=purpose,
            insurer_id=insurer,
            branch_id=branch,
            manager_id=manager,
            payment_id=payment,
        )
        if not answer["ready"] or (answer["rule_id"], answer["version"]) != (
            rule.pk,
            rule.version,
        ):
            continue
        yield dict(
            title=PURPOSES[purpose],
            insurer=ctx["companies"].get(insurer),
            branch=ctx["offices"].get(branch),
            manager=managers.get(manager) if purpose == "forward" else None,
            manager_scope=bool(specific),
            payment=payment,
            until=rule.until,
            version=rule.version,
            to=answer["to"],
            cc=answer["cc"],
            query=_query(
                purpose=purpose,
                insurer=insurer,
                branch=branch,
                payment=payment,
                manager=manager,
                legacy_branch=1 if legacy else None,
                **back,
            ),
        )


def catalog(ctx, insurer, branch):
    rows = list(_rows(ctx, dict(back_insurer=insurer, back_branch=branch)))

    def facets(key, selection, opposite, other):
        eligible = [r for r in rows if not other or r[opposite] == other]
        counts = Counter(r[key] for r in eligible)
        choices = ctx["companies" if key == "insurer" else "offices"].values()

        def order(item):
            return (item != selection, -counts[item], str(item).casefold(), item.pk)

        for item in [None, *sorted(choices, key=order)]:
            yield dict(
                item=item,
                selected=item == selection,
                count=counts[item] if item else len(eligible),
                query=_query(
                    **{
                        f"filter_{key}": item.pk if item else None,
                        f"filter_{opposite}": other.pk if other else None,
                    }
                ),
            )

    company = ctx["companies"].get(insurer)
    office = ctx["offices"].get(branch)
    visible = [
        r
        for r in rows
        if (not company or r["insurer"] == company)
        and (not office or r["branch"] == office)
    ]
    visible.sort(
        key=lambda r: (
            str(r["branch"] or "").casefold(),
            str(r["insurer"] or "").casefold(),
            r["title"],
            r["payment"] or 0,
        )
    )
    return dict(
        rows=visible,
        total=len(rows),
        filtered=bool(company or office),
        insurers=list(facets("insurer", company, "branch", office)),
        branches=list(facets("branch", office, "insurer", company)),
        lookup=_query(purpose="request", back_insurer=insurer, back_branch=branch),
    )
