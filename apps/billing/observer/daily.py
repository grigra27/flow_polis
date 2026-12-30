"""Deadline queue. No dispatch, mailbox calls or database writes."""
from datetime import date
from .decisions import delivery_blocked
from collections import Counter

from ..models import BillingPeriod, BillingTask, BillingTaskEvent
from ..services import add_months, visible_period_months
from .book_rules import MULTIPLE
from .one_contract import need

FIRST = date(2027, 1, 1)


def months(today):
    return tuple(
        m for m in visible_period_months(today) if FIRST <= m <= add_months(today, 1)
    )


def in_scope(month, today):
    return month in months(today)


def reply_open(row, cfg, today):
    """A passed deadline can continue only a previously signed waiting chain."""
    if row.payment.due_date >= today:
        return True
    from . import one_invoice as invoice
    from .one_reply import Book
    from .one_contract import sha

    rule = cfg["rule"]
    if not (
        cfg["ledger"] == invoice.LEDGER
        and in_scope(row.payment.due_date.replace(day=1), today)
        and len(row.letters) == 1
        and sha(row.letters[0].email.message_id or "") == rule["parent"]
        and not row.task.comment.strip()
        and not any(e.event_type == BillingTaskEvent.EVENT_SYNCED for e in row.events)
    ):
        return False
    audience = invoice.signature(
        [
            cfg["owner"],
            "polis.insflow.ru",
            cfg["payment"],
            cfg["period"],
            rule["parent"],
        ]
    )
    waiting, _ = invoice._batch_chain(Book(cfg), audience)
    return bool(
        waiting
        and waiting.get("status") == "absent"
        and waiting["source"] == rule["source"]
        and waiting["revision"] == rule.get("revision", waiting["revision"])
    )


def date_changes(row):
    return [e.pk for e in row.events if e.event_type == BillingTaskEvent.EVENT_SYNCED]


def request_plan(row, today, *, preview=False, reviewed=False):
    p, t = row.payment, row.task
    if (
        row.state != "pending"
        or row.letters
        or row.requests
        or row.forwards
        or (
            t
            and (
                t.requested_at
                or t.sent_to_leasing_at
                or t.status != BillingTask.STATUS_TO_REQUEST
            )
        )
    ):
        return "history"
    if not (
        t
        and row.source_available
        and row.proposal
        and t.is_actual
        and not t.comment.strip()
        and p.policy.dfa_active
        and p.amount > 0
        and not p.paid_date
        and not p.alliance_paid
        and p.due_date >= today
        and (preview or in_scope(p.due_date.replace(day=1), today))
        and not any(x != MULTIPLE for x in row.issues)
        and (preview or reviewed or not date_changes(row))
    ):
        return "blocked"
    return "later" if row.deadline > today else "ready"


def _receipt(row, item, user, today, *, save=False, collect=None):
    """Only a keyed commitment, never addresses, subjects, bodies or a send permit."""
    from . import one_invoice as invoice
    from .one_reply import Book
    from django.utils import timezone

    p, t = row.payment, row.task
    rule, draft = item["rule"], item["project"]
    changes = date_changes(row)
    if changes != item.get("date_changes", []):
        return None
    if changes:
        # No scheduling against a previous date. The employee must review the
        # current dates and correspondence before this project can even be saved.
        from .approval import accepted, request_digest

        if not accepted(p.pk, "request", request_digest(p, item), rescheduled=True):
            return None
    if not (
        request_plan(row, today, reviewed=bool(changes)) == "ready"
        and item["pk"] == p.pk
        and item.get("direction", "") == row.direction
        and (
            not row.direction
            or (
                item["policy_id"] == p.policy_id
                and item["insurance_type_id"] == p.policy.insurance_type_id
            )
        )
        and not item["excluded"]
        and not item["issues"]
        and rule["ready"]
        and len(rule["to"]) == 1
        and draft["to"] == rule["to"]
        and draft.get("cc", []) == rule["cc"]
        and not draft.get("bcc")
        and draft["subject"].strip()
        and draft["body_text"].strip()
    ):
        return None
    from .forward_projects import claim

    current = claim(p.pk)
    if delivery_blocked(current):
        return None
    key = invoice.signature(
        [
            "first-project-v2",
            user.pk,
            p.pk,
            t.pk,
            t.period_id,
            str(p.due_date),
            str(p.amount),
            str(p.updated_at),
            str(t.updated_at),
            str(p.policy.updated_at),
            *(
                [p.policy_id, p.policy.insurance_type_id, row.direction]
                if row.direction
                else []
            ),
            str(row.deadline),
            *([changes] if changes else []),
            rule,
            draft["subject"],
            draft["body_text"],
            draft["body_html"],
        ]
    )
    book = Book(dict(ledger=invoice.LEDGER, rule=dict(parent=key)))
    book.prefix = "first_project_"
    record = book.read("result")
    created = False
    if record is None:
        if not save:
            return None
        payload = dict(project=key, at=timezone.now().isoformat(timespec="seconds"))
        book.save("result", dict(payload, signature=invoice.signature(payload)))
        created = True
        record = book.read("result")
    need(
        set(record) == {"project", "at", "signature"}
        and record["project"] == key
        and record["signature"] == invoice.signature(dict(project=key, at=record["at"]))
    )
    if collect is not None:
        # Bind the entire rule above, pass only content to the pilot queue.
        content = {k: draft[k] for k in ("subject", "body_text", "body_html")}
        collect[p.pk] = (key, content)
    return created


def _duplicates(rows):
    return Counter((r.payment.policy_id, r.payment.due_date) for r in rows)


def projects(
    today,
    user,
    *,
    save=False,
    collect=None,
    forward_policy=None,
    source=None,
    owner_tag=None
):
    from . import addresses, one_case
    from .service import observe_month
    from django.conf import settings
    from django.utils import timezone

    need(settings.DIGITAL_EMPLOYEES_ENABLED)
    one_case.owner(user, dict(owner=user.pk))
    counts = dict(due=0, ready=0, exceptions=0, later=0, created=0)
    for month in months(today):
        period, rows = observe_month(month, snapshot_ids=addresses.all_ids(month))
        if not period or period.status != BillingPeriod.STATUS_ACTIVE:
            continue
        pending = [r for r in rows if r.state == "pending"]
        due = [r for r in pending if r.deadline <= today]
        counts["later"] += len(pending) - len(due)
        counts["due"] += len(due)
        duplicates = _duplicates(rows)
        # A transfer is a Flow preview only. Never expose one to DE-35 collection.
        if forward_policy is not None and collect is None:
            from . import forward_projects
            from .one_contract import Closed

            for row in rows:
                if (
                    row.state != "requested"
                    or row.requests != 1
                    or row.forwards
                    or len(row.letters) != 1
                ):
                    continue
                try:
                    if save:
                        need(today == timezone.localdate())
                    prepared = forward_projects.prepare(
                        row,
                        user,
                        forward_policy,
                        source,
                        owner_tag,
                        save=save,
                        duplicate=duplicates[
                            row.payment.policy_id, row.payment.due_date
                        ]
                        != 1,
                    )
                except (
                    Closed,
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                ):
                    counts["due"] += 1
                    continue
                if prepared is not None:
                    counts["due"] += 1
                    counts["ready"] += 1
                    counts["created"] += int(prepared)
        if not due:
            continue
        items = {}
        for group in addresses.groups(month, user):
            if group["purpose"] == "new":
                for item in group["items"]:
                    need(item["pk"] not in items)
                    items[item["pk"]] = item
        for row in due:
            p = row.payment
            item = items.get(p.pk)
            if not item or duplicates[p.policy_id, p.due_date] != 1:
                continue
            if save:
                need(today == timezone.localdate())
            prepared = _receipt(row, item, user, today, save=save, collect=collect)
            if prepared is not None:
                if collect is not None:
                    from .approval import request_digest

                    digest = request_digest(p, item)
                    need(digest == item["approval_digest"])
                    collect[p.pk] = (*collect[p.pk], digest)
                counts["ready"] += 1
                counts["created"] += int(prepared)
    counts["exceptions"] = counts["due"] - counts["ready"]
    return counts


def annotate(row, groups, user):
    """Fail closed on an unreadable or stale receipt. The existing preview stays usable."""
    from django.utils import timezone
    from . import addresses
    from .service import observe_month

    today = timezone.localdate()
    if row.state != "pending" or not user.is_active or not user.is_superuser:
        return
    for group in groups:
        if group["purpose"] != "new":
            continue
        for item in group["items"]:
            if item["pk"] != row.payment.pk or not item["rule"]["ready"]:
                continue
            try:
                month = row.payment.due_date.replace(day=1)
                if not in_scope(month, today):
                    return
                period, rows = observe_month(
                    month, snapshot_ids=addresses.all_ids(month)
                )
                if not period or period.status != BillingPeriod.STATUS_ACTIVE:
                    return
                (fresh,) = [r for r in rows if r.payment.pk == item["pk"]]
                if (
                    _duplicates(rows)[fresh.payment.policy_id, fresh.payment.due_date]
                    == 1
                ):
                    from .scheduled_drafts import label

                    current = {}
                    item["prepared"] = (
                        _receipt(fresh, item, user, today, collect=current) is not None
                    )
                    if item["prepared"]:
                        item["draft_label"] = label(
                            fresh.payment.pk, current[fresh.payment.pk][0]
                        )
            except Exception:
                item["prepared"] = False
