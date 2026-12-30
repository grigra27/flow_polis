"""The live request horizon, independent of the month currently open on the desk."""

from collections import Counter

from ..models import BillingPeriod, BillingTaskEvent
from ..services import add_months
from . import addresses, attention, book_rules, daily, questions
from .service import observe_month
from .waiting import annotate_waiting


def _request_status(row, today, duplicate):
    if not row or row.state != "pending":
        return "Данные изменились. Откройте взнос заново."
    if duplicate:
        return "На одну дату несколько взносов по полису."
    plan = daily.request_plan(row, today)
    if plan == "history":
        return "Сверьте прежние действия и письма."
    if plan == "blocked":
        if row.payment.alliance_paid:
            return "Есть отметка Альянса без даты оплаты. Проверьте платёж."
        if any(e.event_type == BillingTaskEvent.EVENT_SYNCED for e in row.events):
            return "Срок менялся. Сверьте дату с графиком и проверьте переписку. Если запроса не было, отправьте его из задачи вручную."
        if row.payment.due_date < today:
            return "Срок платежа прошёл. Проверьте оплату."
        if row.task and row.task.comment.strip():
            return "Проверьте комментарий в задаче."
        return "Сверьте задачу и график."
    return ""


def _month(request, today, month):
    # The ordinary list reads delivery outcomes, not mail addresses or contents.
    period, rows = observe_month(month)
    if not period or period.status != BillingPeriod.STATUS_ACTIVE:
        return None
    pending = {r.payment.pk for r in rows if r.state == "pending"}
    current, rules = {}, {}
    if pending:
        # Use the scheduler's inputs, including comments and sync events. Only the
        # pending projection is needed. No mail, review tickets or ledger access.
        _, snapshot = observe_month(month, snapshot_ids=pending, pending_only=True)
        current = {r.payment.pk: r for r in snapshot}
        rules = {
            i["pk"]: i
            for group in addresses._groups(month, None, None)
            for i in group["items"]
        }
    forwards = book_rules.forward_ready(
        {
            r.payment.pk: r.payment
            for r in rows
            if r.proposal and not r.forwards and r.state in {"pending", "requested"}
        }
    )
    duplicates = daily._duplicates(rows)
    annotate_waiting(rows, today)
    for r in rows:
        if r.payment.pk in forwards:
            candidate = rules.get(r.payment.pk)
            r.destinations = {
                "request": bool(candidate and candidate["address_ready"])
                if r.state == "pending"
                else None,
                "forward": forwards[r.payment.pk],
            }
        attention.classify(r, today)
    # Only show the public/current owner, never a decision, title or private history.
    questions.filter_rows(request, month, rows, rows)
    counts = Counter(total=len(rows))
    cases = []
    for row in rows:
        p = row.payment
        requested = bool(row.requests)
        pending_request = p.pk in pending
        if row.forwards:
            counts["forwarded"] += 1
            continue
        if requested:
            counts["requested"] += 1
        elif pending_request:
            counts["later" if row.deadline > today else "due"] += 1
        else:
            counts["other"] += 1
        reason = ""
        if pending_request:
            reason = _request_status(
                current.get(p.pk), today, duplicates[p.policy_id, p.due_date] > 1
            )
            if not reason and p.pk not in rules:
                reason = "Сверьте состав группы запросов."
        elif not requested or row.state != "requested":
            reason = "Сверьте задачу и историю отправок."
        rule = rules.get(p.pk)
        missing = bool(rule and not rule["rule"]["ready"] and not reason)
        manual = bool(rule and rule["manual_reply"] and not reason)
        future = not p.alliance_paid and forwards.get(p.pk) is False
        counts["missing"] += int(missing)
        counts["blocked"] += int(bool(reason))
        counts["future"] += int(future)
        q = row.question
        active = q and q.state in ("mine", "other")
        # Count future routing needs without promoting a waiting request.
        if requested and not (reason or active or row.attention == "help"):
            continue
        policy = p.policy
        cases.append(
            dict(
                pk=p.pk,
                number=policy.policy_number,
                due=p.due_date,
                code=period.code,
                date=row.transfer if requested else row.deadline,
                requested=requested,
                paid_mark=p.alliance_paid,
                missing=missing,
                manual=manual,
                future=future,
                reason=reason,
                insurer=policy.insurer,
                direction=row.direction if pending_request else "",
                direction_label=row.direction_label if pending_request else "",
                branch=policy.branch,
                manager=policy.leasing_manager_id,
                owner=q.holder if active else "",
                status=q.state if q else "",
            )
        )
    return dict(code=period.code, month=month, counts=counts, cases=cases)


def _next_month(months):
    if not months:
        return None
    last = months[-1]
    following = add_months(last, 1)
    period, rows = observe_month(following)
    if not period or period.status != BillingPeriod.STATUS_ACTIVE:
        return None
    early = sum(r.state == "pending" and last <= r.deadline < following for r in rows)
    return (
        dict(month=following, code=period.code, earlier=last, count=early)
        if early
        else None
    )


def dashboard(request, today):
    periods = []
    pairs = {}
    totals = Counter()
    months = daily.months(today)
    for month in months:
        period = _month(request, today, month)
        if period is None:
            continue
        periods.append(period)
        totals.update(period["counts"])
        for case in period.pop("cases"):
            pair = pairs.setdefault(
                (case["insurer"].pk, case["branch"].pk, case["direction"]),
                dict(
                    insurer=case["insurer"],
                    direction=case["direction"],
                    direction_label=case["direction_label"],
                    branch=case["branch"],
                    cases=[],
                    missing=0,
                    future=0,
                    blocked=0,
                ),
            )
            pair["cases"].append(case)
            pair["missing"] += int(case["missing"])
            pair["future"] += int(case["future"])
            pair["blocked"] += int(bool(case["reason"]))

    # Earlier deadlines win, including handovers awaiting action. At an equal
    # deadline, prefer fixing a shared blocker over simply waiting for a request.
    def priority(c):
        return (
            c["date"],
            not bool(c["reason"] or c["missing"] or c["requested"]),
            c["status"] == "other",
            c["status"] != "mine",
            c["pk"],
        )

    for pair in pairs.values():
        pair["cases"].sort(key=priority)
        pair["first"] = pair["cases"][0]
        pair["months"] = sorted({c["code"] for c in pair["cases"]})
    groups = sorted(
        pairs.values(),
        key=lambda g: (
            priority(g["first"])[:2],
            -g["missing"],
            priority(g["first"])[2:],
        ),
    )
    return {
        "readiness_page": True,
        "periods": periods,
        "upcoming": _next_month(months),
        "totals": totals,
        "pairs": groups,
        "first": groups[0]["first"] if groups else None,
        "missing_pairs": sum(1 for g in groups if g["missing"]),
    }
