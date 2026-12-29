"""Presentation only. Keep original issues, proposals and signed fields intact."""
from .book_rules import MULTIPLE

LABELS = {
    "help": "Нужна помощь",
    "addresses": "Уточнить адреса",
    "info": "Для сведения",
    "waiting": "Ждём ответа",
}


def classify(row, today, *, invoice_tone=None):
    only_address = row.issues == [MULTIPLE]
    destinations = getattr(row, "destinations", None)
    # A request or a waiting period alone is not evidence of a received bill.
    row.forward_due = bool(
        row.state == "requested"
        and invoice_tone == "requested"
        and row.proposal
        and not row.forwards
        and not row.payment.alliance_paid
    )
    row.visible_issues = [
        issue
        for issue in row.issues
        if not (issue == MULTIPLE and destinations and destinations["request"])
    ]
    row.address_info_only = (
        only_address and row.state == "forwarded" and row.forwards == 1
    )
    waiting = row.waiting
    urgent = (
        waiting.get("urgent")
        if isinstance(waiting, dict)
        else getattr(waiting, "urgent", False)
    )
    overdue = row.state == "pending" and row.proposal and row.deadline < today
    # Preserve every non-address issue. A second issue always wins over an old address.
    other = [issue for issue in row.issues if issue != MULTIPLE]
    reason = ""
    priority = 3
    if any(issue.startswith("Риск дубля") for issue in other):
        group, priority = "help", 0
    elif other or row.state in {
        "unknown",
        "conflict",
        "preparation",
        "refused",
        "marked",
    }:
        group = "help"
        if row.state != "gap" or row.payment.alliance_paid:
            priority = 1
    elif row.state == "requested" and invoice_tone in {"conflict", "gap", "queued"}:
        group, priority = "help", 1
        reason = "Нужна ручная сверка ответа."
    elif urgent or overdue or getattr(waiting, "remind", False):
        group, priority = "help", 2
    elif row.proposal and (
        row.state in {"draft", "cancelled"}
        or (row.state == "requested" and not waiting and invoice_tone in {None, "none"})
    ):
        group, priority = "help", 2
    elif row.address_info_only:
        group, priority = "info", 4
    elif row.state == "pending" and destinations and not destinations["request"]:
        group = "addresses"
    elif row.forward_due and destinations and not destinations["forward"]:
        group = "addresses"
    elif waiting:
        group = "waiting"
    else:
        group = ""
    if overdue:
        reason = "Срок запроса прошёл. Сверьте задачу и переписку вне Flow."
    row.attention = group
    row.attention_label = LABELS.get(group, "")
    row.attention_reason = reason
    row.attention_priority = priority


def missing_routes(rows):
    """Summarize the whole filtered list before pagination, one line per pair."""
    pairs = {}
    for r in rows:
        p = r.payment.policy
        missing_request = r.destinations["request"] is False
        due = r.deadline if missing_request else r.transfer
        direction = r.direction if missing_request else ""
        pair = pairs.setdefault(
            (p.insurer_id, p.branch_id, direction),
            dict(
                insurer=p.insurer.insurer_name,
                direction=direction or None,
                direction_label=r.direction_label if direction else "",
                branch=p.branch.branch_name,
                insurer_id=p.insurer_id,
                branch_id=p.branch_id,
                cluster=r.cluster,
                deadline=due,
                request=0,
                forward=0,
            ),
        )
        pair["request"] += int(missing_request)
        pair["forward"] += int(r.forward_due and not r.destinations["forward"])
        pair["deadline"] = min(pair["deadline"], due)
    return sorted(
        pairs.values(), key=lambda p: (p["deadline"], p["branch"], p["insurer"])
    )


def groups(rows):
    """Urgent requests still belong to the waiting list."""
    return {
        key: (
            label,
            [r for r in rows if r.attention == key or (key == "waiting" and r.waiting)],
        )
        for key, label in LABELS.items()
    }
