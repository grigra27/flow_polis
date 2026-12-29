"""Business conflicts independent of API command replay and SMTP task redelivery."""

from collections import defaultdict

from django.db.models import Q

from .common import exact, ident, number, require, string, Problem
from .models import Item, Operation, Pair

CODES = {
    "quote": ("",),
    "retry": ("rejected",),
    "reminder": ("overdue",),
    "update": ("terms_changed",),
    "resend": ("requested_by_insurer", "address_correction", "not_received", "other"),
}
SUCCESS = ("accepted", "partial")
LIVE = ("queued", "sending", "unknown")


def validate(op):
    exact(
        op,
        "operation_id kind insurer_ref branch_ref mapping_version route_revision to cc override_reason subject body items files previous_operation_id previous_event_id reason_code reason_text",
    )
    ident(op["operation_id"])
    kind = string(op["kind"])
    require(kind in CODES and op["reason_code"] in CODES[kind], "invalid_reason")
    string(op["reason_text"], 2000, blank=op["reason_code"] != "other", lines=True)
    string(op["override_reason"], 2000, blank=True, lines=True)
    string(op["subject"], 500)
    string(op["body"], 100000, lines=True)
    number(op["insurer_ref"])
    number(op["branch_ref"])
    string(op["mapping_version"])
    string(op["route_revision"])
    original = op["previous_operation_id"]
    if original is not None:
        ident(original)
    event = string(op["previous_event_id"], blank=True)
    if kind == "quote":
        require(original is None and not event, "unexpected_history")
    elif kind in ("resend", "retry"):
        require(original is not None, "history_required")
    else:
        require(original or event.strip(), "history_required")
    items = op["items"]
    require(isinstance(items, list) and 0 < len(items) <= 1000, "invalid_items")
    for item in items:
        exact(item, "request_id request_revision terms_revision position summary_id")
        number(item["request_id"])
        number(item["position"])
        string(item["request_revision"])
        string(item["terms_revision"])
        if item["summary_id"] is not None:
            number(item["summary_id"])
    for field in ("position", "request_id"):
        require(len({r[field] for r in items}) == len(items), "duplicate_item")


def pairs(operations):
    seen = set()
    for op in operations:
        for item in op["items"]:
            key = (item["request_id"], op["insurer_ref"])
            require(key not in seen, "duplicate_pair")
            seen.add(key)
    return sorted(seen)


def lock_pairs(keys):
    # Sorted inserts and locks serialize overlapping groups on the same unique
    # pairs. Never take the Cartesian product of two unrelated sets of IDs.
    keys = sorted(keys)
    Pair.objects.bulk_create(
        [Pair(request_id=request, insurer_ref=insurer) for request, insurer in keys],
        ignore_conflicts=True,
    )
    requests = defaultdict(list)
    for request, insurer in keys:
        requests[insurer].append(request)
    selected = Q()
    for insurer, ids in requests.items():
        selected |= Q(insurer_ref=insurer, request_id__in=ids)
    locked = {
        (pair.request_id, pair.insurer_ref): pair
        for pair in Pair.objects.select_for_update()
        .filter(selected)
        .order_by("request_id", "insurer_ref")
    }
    require(len(locked) == len(keys), "pair_conflict", 409)
    return locked


def previous(op):
    if not op["previous_operation_id"]:
        return None
    source = Operation.objects.filter(
        operation_id=op["previous_operation_id"],
        insurer_ref=op["insurer_ref"],
        draft__confirmed_at__isnull=False,
    ).first()
    require(
        source and source.inputs["branch_ref"] == op["branch_ref"],
        "invalid_history",
        409,
    )
    old = {i["request_id"]: i for i in source.inputs["items"]}
    current = {i["request_id"]: i for i in op["items"]}
    require(set(old).intersection(current), "invalid_history", 409)
    if op["kind"] != "retry":
        require(source.state in SUCCESS, "previous_not_accepted", 409)
        return source
    require(
        source.state in ("failed", "partial")
        and (source.smtp_started_at or source.reason_code == "reconciled"),
        "retry_forbidden",
        409,
    )
    require(
        current == old
        and all(
            op[name] in (source.inputs[name], source.preview[name])
            for name in ("subject", "body")
        ),
        "retry_changed",
        409,
    )
    for role in ("to", "cc"):
        refused = {
            row["address"].casefold()
            for row in source.recipients
            if row["role"] == role and row["state"] in ("rejected", "not_sent")
        }
        require(
            all(value.strip().casefold() in refused for value in op[role]),
            "retry_forbidden",
            409,
        )
    return source


def check_history(operations, locked):
    # Fetch the minimum historical data once, without prior subjects, addresses
    # or files. The pair locks above are held until all queued rows are durable.
    by_pair = defaultdict(list)
    revisions = {}
    rows = (
        Item.objects.filter(
            pair_id__in=[p.pk for p in locked.values()],
            operation__draft__confirmed_at__isnull=False,
        )
        .select_related("operation")
        .only(
            "pair_id",
            "terms_revision",
            "operation__operation_id",
            "operation__state",
            "operation__purpose",
            "operation__draft_id",
            "operation__changed_at",
        )
        .order_by("-operation__draft__confirmed_at", "-pk")
    )
    for row in rows:
        by_pair[row.pair_id].append(row.operation)
        revisions[(row.pair_id, row.operation_id)] = row.terms_revision
    for op in operations:
        previous = op.previous
        for item in op.inputs["items"]:
            pair_id = locked[(item["request_id"], op.insurer_ref)].pk
            history = by_pair[pair_id]
            conflict = next((o for o in history if o.state in LIVE), None)
            if conflict:
                raise Problem(
                    "operation_in_progress",
                    409,
                    operation_id=str(conflict.operation_id),
                )
            accepted = [
                o for o in history if o.state in SUCCESS and o.purpose != "reminder"
            ]
            if op.kind == "quote":
                require(not accepted, "already_requested", 409)
            elif op.kind == "retry":
                prior = next(
                    (o for o in history if o.state not in ("cancelled", "expired")),
                    None,
                )
                require(prior and prior.pk == previous.pk, "retry_superseded", 409)
            elif op.purpose in ("resend", "update"):
                if accepted:
                    last = accepted[0]
                    if previous and previous.pk != last.pk:
                        require(
                            op.kind == "update" and previous.draft_id == last.draft_id,
                            "history_changed",
                            409,
                        )
                    require(previous, "history_changed", 409)
                    require(
                        (revisions[(pair_id, last.pk)] == item["terms_revision"])
                        == (op.kind == "resend"),
                        "terms_changed",
                        409,
                    )
                else:
                    require(
                        op.kind == "update" and op.inputs["previous_event_id"],
                        "missing_history",
                        409,
                    )
            elif op.purpose == "reminder":
                if accepted:
                    require(
                        previous and previous.pk == accepted[0].pk,
                        "history_changed",
                        409,
                    )
                # A fresh staff review after a completed reminder is a new intent.
                # An older or overlapping draft must never follow it automatically.
                require(
                    not any(
                        o.purpose == "reminder"
                        and o.state in SUCCESS
                        and o.changed_at >= op.draft.created_at
                        for o in history
                    ),
                    "reminder_superseded",
                    409,
                )
