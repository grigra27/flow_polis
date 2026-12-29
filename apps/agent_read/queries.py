from datetime import date

from django.conf import settings
from django.db.models import Count, Sum
from django.db.models.functions import Coalesce

from apps.analytics.money import cancelled_q
from apps.core.services.portfolio_scope import dfa_in_force_q
from apps.policies.models import (
    FlowPolicyLink,
    FlowPolicySource,
    PaymentSchedule,
    Policy,
    billing_eligible_q,
    in_force_q,
    invoice_deadline_for_due_date,
    prolongation_due_q,
)
from flow_mcp.backend import first, money, page, wire_value
from flow_mcp.contract import metric, pk, ref, reply, require, today


def participation(qs, args):
    mode = args.get("participation", "all")
    return qs if mode == "all" else qs.filter(broker_participation=(mode == "broker"))


def policy_row(r, day, fixture):
    dates = ("start_date", "end_date", "termination_date", "dfa_deactivation_date")
    return dict(
        policy_ref=ref("polis:policy", r["pk"]),
        insurance_type=fixture["types"].get(str(r["insurance_type_id"]), "unknown"),
        **{k: wire_value(r[k]) for k in dates},
        policy_active_flag=r["policy_active"],
        dfa_active_flag=r["dfa_active"],
        policy_in_force=r["effective"],
        dfa_in_force=r["dfa"],
        broker_participation=r["broker_participation"],
        needs_prolongation=r["insurance_type__needs_prolongation"],
        franchise=money(r["franchise"]),
        currency=fixture.get("currency"),
        state_basis="current" if day == today() else "current_data_reconstruction",
    )


POLICY_FIELDS = (
    "pk",
    "insurance_type_id",
    "start_date",
    "end_date",
    "termination_date",
    "dfa_deactivation_date",
    "policy_active",
    "dfa_active",
    "effective",
    "dfa",
    "broker_participation",
    "insurance_type__needs_prolongation",
    "franchise",
)


def policies(qs, op, args, after, day, fixture):
    warnings = [] if day == today() else ["CURRENT_DATA_RECONSTRUCTION"]
    if op == "get_policy":
        r = first(qs.filter(pk=pk(args["policy_ref"], "polis:policy")), *POLICY_FIELDS)
        return reply(policy_row(r, day, fixture), warnings=warnings)
    qs = participation(qs, args)
    if op == "list_renewals":
        year, month = map(int, args["month"].split("-"))
        qs = qs.filter(prolongation_due_q(), end_date__year=year, end_date__month=month)
        order = ("end_date", "pk")
    else:
        qs = qs.filter(start_date__range=(args["from"], args["to"]))
        kind = args.get("insurance_type")
        if kind:
            ids = [int(k) for k, v in fixture["types"].items() if v == kind]
            qs = (
                qs.exclude(insurance_type_id__in=list(map(int, fixture["types"])))
                if kind == "unknown"
                else qs.filter(insurance_type_id__in=ids)
            )
        order = ("start_date", "pk")
    rows, key = page(qs, POLICY_FIELDS, order, args.get("limit", 20), after)
    return reply([policy_row(r, day, fixture) for r in rows], key, warnings)


def payments(qs, op, args, after, finance, fixture):
    qs = qs.filter(due_date__range=(args["from"], args["to"])).annotate(
        eligible=billing_eligible_q(), cancelled=cancelled_q()
    )
    if op == "list_upcoming_installments":
        qs = qs.filter(eligible=True)
    fields = [
        "policy_id",
        "year_number",
        "installment_number",
        "due_date",
        "insurance_sum",
        "amount",
        "paid_date",
        "insurer_date",
        "eligible",
        "cancelled",
        "policy__policy_active",
        "policy__termination_date",
    ]
    if finance:
        fields += ["kv_rub", "alliance_paid"]
    rows, key = page(qs, fields, ("due_date", "pk"), args.get("limit", 20), after)
    data = []
    for r in rows:
        due = r["due_date"]
        require(r["year_number"] > 0 and r["installment_number"] > 0, "unavailable")
        term = r["policy__termination_date"]
        if r["insurer_date"]:
            status = "approved"
        elif r["paid_date"]:
            status = "paid"
        elif not r["policy__policy_active"] and (term is None or due > term):
            status = "cancelled"
        elif r["policy__policy_active"] and due < date.fromisoformat(today()):
            status = "overdue"
        else:
            status = "unpaid"
        data.append(
            dict(
                policy_ref=ref("polis:policy", r["policy_id"]),
                year=r["year_number"],
                installment=r["installment_number"],
                **{
                    k: wire_value(r[k])
                    for k in ("due_date", "paid_date", "insurer_date")
                },
                amount=money(r["amount"]),
                insurance_sum=money(r["insurance_sum"]),
                kv_rub=money(r.get("kv_rub")),
                alliance_paid=r.get("alliance_paid"),
                currency=fixture.get("currency"),
                billing_eligible=r["eligible"],
                analytics_cancelled=r["cancelled"],
                payment_model_status=status,
                request_by_date=invoice_deadline_for_due_date(due).isoformat()
                if r["eligible"]
                else None,
            )
        )
    return reply(data, key)


def links(alias, pol, op, args, after, day, fixture, branches):
    table = FlowPolicyLink.objects.using(alias)
    visible = table.filter(policy__in=pol)
    if op == "read_policy_link_context":
        pid = pk(args["policy_ref"], "polis:policy")
        require(pol.filter(pk=pid).exists(), "not_found")
        ids = (
            visible.filter(policy_id=pid)
            .order_by("source_id")
            .values_list("source_id", flat=True)
            .distinct()[:2]
        )
        approved = (
            PaymentSchedule.objects.using(alias)
            .filter(policy_id=pid, policy__in=pol, insurer_date__isnull=False)
            .exists()
        )
        return reply(
            dict(
                summaries=[ref("zs:summary", i) for i in ids],
                approved_payment=approved,
                dfa_scope_gap=PaymentSchedule.objects.using(alias)
                .filter(
                    billing_eligible_q(), cancelled_q(), policy_id=pid, policy__in=pol
                )
                .exists(),
            )
        )
    sid = pk(args["summary_ref"], "zs:summary")
    lite = settings.AGENT_READ_MODE == "lite"
    # The signed Gateway call follows a fresh ZS lookup within the same single-branch grant.
    if lite:
        require(
            args.get("summary_scope_confirmed") is True and len(branches) == 1,
            "not_found",
        )
    else:
        require(fixture["summary_branches"].get(str(sid)) in branches, "not_found")
    group = table.filter(source_id=sid)
    data = dict(
        summary_ref=args["summary_ref"],
        registry_state="known",
        mode=None,
        total_units=None,
        covered_units=None,
        remaining_units=None,
        registration_state="unknown",
        links=[],
    )
    if group.exclude(policy__in=pol).exists():
        return reply(
            dict(data, registry_state="restricted"), warnings=["REGISTRY_RESTRICTED"]
        )
    source = (
        FlowPolicySource.objects.using(alias)
        .filter(pk=sid)
        .values("mode", "total")
        .first()
    )
    total = args["total"]
    if not source:
        return reply(
            dict(
                data,
                total_units=total,
                covered_units=0,
                remaining_units=total,
                registration_state="unlinked",
            )
        )
    mode = source["mode"]
    counts = group.aggregate(n=Count("pk"), distinct_slots=Count("slot", distinct=True))
    n = counts["n"]
    invalid = (
        not total
        or source["total"] != total
        or mode not in ("common", "separate")
        or n != counts["distinct_slots"]
    )
    if not invalid:
        invalid = (
            group.exclude(slot=0).exists()
            if mode == "common"
            else group.exclude(slot__range=(1, total)).exists()
        )
    if invalid:
        return reply(
            dict(data, registry_state="inconsistent"),
            warnings=["REGISTRY_INCONSISTENT"],
        )
    covered = total if mode == "common" and n else n
    qs = visible.filter(source_id=sid).annotate(effective=in_force_q(day, "policy__"))
    rows, key = page(
        qs,
        (
            "slot",
            "policy_id",
            "effective",
            "created_from_summary",
            "created_at",
            "revision",
        ),
        ("slot", "pk"),
        args["limit"],
        after,
    )
    matches = lambda v: (
        "unknown"
        if not v or not args["revision"]
        else ("match" if v == args["revision"] else "changed")
    )
    records = [
        dict(
            slot=r["slot"],
            policy_ref=ref("polis:policy", r["policy_id"]),
            in_force=r["effective"],
            created_from_summary=r["created_from_summary"],
            registered_at=wire_value(r["created_at"]),
            revision_match=matches(r["revision"]),
        )
        for r in rows
    ]
    warnings = []
    if not lite and any(
        f"{sid}:{r['policy_id']}" in fixture["reviewed_links"] for r in rows
    ):
        warnings.append("DFA_DIFFERENCE_REVIEWED")
    if any(r["revision_match"] == "unknown" for r in records):
        warnings.append("REVISION_UNVERIFIED")
    return reply(
        dict(
            data,
            mode=mode,
            total_units=total,
            covered_units=covered,
            remaining_units=total - covered,
            registration_state="complete"
            if covered == total
            else "partial"
            if covered
            else "unlinked",
            links=records,
        ),
        key,
        warnings,
    )


def query(alias, op, body, branches, grant, fixture):
    args, after, day = body["args"], body["after"], body["day"]
    pol = (
        Policy.objects.using(alias)
        .filter(branch_id__in=branches)
        .annotate(effective=in_force_q(day), dfa=Coalesce(dfa_in_force_q(day), False))
    )
    if op in ("get_policy", "find_policies", "list_renewals"):
        return policies(pol, op, args, after, day, fixture)
    if op.startswith("read_policy_"):
        return links(alias, pol, op, args, after, day, fixture, branches)
    if op == "get_payment_schedule":
        pol = pol.filter(pk=pk(args["policy_ref"], "polis:policy"))
        require(pol.exists(), "not_found")
    pol = participation(pol, args)
    pay = PaymentSchedule.objects.using(alias).filter(policy__in=pol)
    if op in ("get_payment_schedule", "list_upcoming_installments"):
        return payments(pay, op, args, after, grant["finance"], fixture)
    mid = args["metric_id"]
    if mid == "M-P01":
        result = metric(args, pol.filter(in_force_q(args["as_of"])).count())
        if args["as_of"] != today():
            result["warnings"].append("CURRENT_DATA_RECONSTRUCTION")
        return result
    bounds = (args["from"], args["to"])
    if mid == "M-P08":
        return metric(
            args, pol.filter(prolongation_due_q(), end_date__range=bounds).count()
        )
    pay = pay.filter(due_date__range=bounds)
    if mid == "M-P07":
        return metric(args, pay.filter(billing_eligible_q()).count())
    require(mid == "M-P04", "forbidden")
    result = pay.aggregate(n=Count("pk"), known=Count("amount"), amount=Sum("amount"))
    return metric(
        args,
        result["n"],
        money(result["amount"]),
        currency_known=fixture.get("currency") == "RUB"
        and result["known"] == result["n"],
    )
