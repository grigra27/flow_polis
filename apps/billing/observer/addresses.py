"""Monthly address review. A decision is never an instruction to send."""
import os
from collections import defaultdict
from datetime import date

from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from apps.accounts.context_processors import can_manage_digital_employees
from apps.address_book import services
from apps.communications.services import _normalize_recipient_list
from ..mail_builders import build_insurer_request_email_payload
from ..models import BillyAddressDecision as Decision, BillingPeriod, BillingTask
from .book_rules import MULTIPLE, forward_ready, hold, request_rule, request_rules
from .one_contract import fingerprint
from .one_case import valid_book_route
from .service import observe_month

SALT = "billing.billy.address.v1"


def allowed(request):
    user = request.user
    return (
        os.environ.get("BILLY_ADDRESS_REVIEW", "1") == "1"
        and request.is_secure()
        and can_manage_digital_employees(user)
        and user.is_active
        and user.is_superuser
    )


def valid(address):
    try:
        validate_email(address)
    except ValidationError:
        return False
    return True


def _request_project(task):
    """Canonicalize only CRLF inside Billy's request body, before both signatures."""
    project = build_insurer_request_email_payload(task, [])
    raw = project["body_text"]
    if "\r\n" not in raw:
        return project
    policy = task.policy
    # A trailing bare CR in a field can meet a separator LF added by the
    # template. Leave that unsafe input intact for staff_letter to reject.
    fields = (
        policy.policy_number,
        policy.dfa_number,
        policy.insurer.insurer_name,
        policy.policyholder.client_name if policy.policyholder else "",
        policy.client.client_name,
        policy.property_description,
    )
    if any((value or "").endswith("\r") for value in fields):
        return project
    text = raw.replace("\r\n", "\n")
    if "\r" not in text and project["body_html"] == task._wrap_letter_html(raw):
        project.update(body_text=text, body_html=task._wrap_letter_html(text))
    return project


def groups(month, user, payment_id=None):
    # Rebuild the entire period, including on POST. Search and pagination must
    # never silently change the set being approved.
    return _groups(month, user, payment_id)


def _groups(month, user, payment_id, *, pending_only=False):
    preview = user is None
    period, rows = observe_month(
        month,
        snapshot_ids=all_ids(month),
        show_cc=not preview,
        pending_only=preview or pending_only,
    )
    if not period or period.status != BillingPeriod.STATUS_ACTIVE:
        return []
    history = defaultdict(list)
    for record in Decision.objects.filter(period_code=period.code).order_by("-version"):
        history[record.scope].append(record)
    previous = {}
    for records in history.values():
        for record in records:
            if record.purpose == "new":
                for pk in record.members:
                    if pk not in previous or previous[pk].pk < record.pk:
                        previous[pk] = record
    from . import daily, approval
    from django.utils import timezone

    duplicates = daily._duplicates(rows)
    today = timezone.localdate()
    choices_by_group = {}
    payments = {}
    result = {}
    for row in rows:
        task, p = row.task, row.payment
        if (
            not task
            or task.period_id != period.pk
            or not task.is_actual
            or not row.source_available
        ):
            continue
        policy = p.policy
        if row.direction:
            # Only public, approved contacts for this department. Never use the
            # insurer profile or a previous delivery as a candidate for new mail.
            key = policy.insurer_id, policy.branch_id, row.direction
            if key not in choices_by_group:
                pool = services.options(
                    "request",
                    policy.insurer_id,
                    policy.branch_id,
                    direction=row.direction,
                )
                choices_by_group[key] = _normalize_recipient_list(
                    [v["value"] for k, v in pool.items() if k.startswith("channel:")]
                )
            choices = choices_by_group[key]
        else:
            choices = _normalize_recipient_list(policy.insurer.emails)
        used = ""
        sent = None
        project = None
        if (
            row.state == "pending"
            and not row.letters
            and task.status == BillingTask.STATUS_TO_REQUEST
        ):
            purpose = "new"
            payments[p.pk] = p
            project = _request_project(task)
        elif (
            not preview
            and row.state == "requested"
            and len(row.letters) == row.requests == 1
            and task.status == BillingTask.STATUS_REQUESTED
        ):
            sent = row.letters[0].email
            recipients = [
                r.address.strip()
                for r in sent.recipients.all()
                if r.recipient_type == "to"
            ]
            if len(recipients) != 1 or not valid(recipients[0]):
                continue
            used = recipients[0]
            if used.casefold() in {a.casefold() for a in choices}:
                continue
            purpose = "used"
        else:
            continue
        scope = fingerprint(
            [
                period.pk,
                period.code,
                policy.insurer_id,
                policy.branch_id,
                purpose,
                choices,
                used.casefold(),
                *([row.direction] if row.direction else []),
            ]
        )
        group = result.setdefault(
            scope,
            dict(
                scope=scope,
                direction=row.direction,
                direction_label=row.direction_label,
                insurer=policy.insurer.insurer_name,
                branch=policy.branch.branch_name,
                purpose=purpose,
                choices=choices,
                options=[used] if used else [a for a in choices if valid(a)],
                items=[],
                history=history[scope],
                versions=[],
            ),
        )
        issues = [i for i in row.issues if i != MULTIPLE]
        if not used and task.comment.strip():
            issues.append("В задаче есть комментарий. Уточните, был ли внешний запрос.")
        group["items"].append(
            dict(
                pk=p.pk,
                insurer_id=policy.insurer_id,
                branch_id=policy.branch_id,
                manager_id=policy.leasing_manager_id,
                direction=row.direction,
                date_changes=daily.date_changes(row),
                eligible=bool(
                    not preview
                    and purpose == "new"
                    and duplicates[p.policy_id, p.due_date] == 1
                    and daily.request_plan(row, today, preview=True)
                    in ("ready", "later")
                ),
                policy_id=policy.pk,
                insurance_type_id=policy.insurance_type_id,
                number=policy.policy_number,
                due=p.due_date,
                used=used,
                sent_at=sent.sent_at if sent else None,
                issues=issues,
                project=project,
            )
        )
        group["versions"].append(
            [
                p.pk,
                str(p.updated_at),
                policy.pk,
                *([policy.insurance_type_id] if row.direction else []),
                str(policy.updated_at),
                task.pk,
                str(task.updated_at),
                str(task.requested_at),
                str(task.sent_to_leasing_at),
                issues,
                [e.pk for e in row.events],
                [sent.pk, str(sent.updated_at), used] if sent else None,
                [project["subject"], project["body_text"]] if project else None,
            ]
        )
    selected = [
        g
        for g in result.values()
        if not payment_id or any(i["pk"] == payment_id for i in g["items"])
    ]
    rules = dict(
        request_rules(
            {
                i["pk"]: payments[i["pk"]]
                for g in selected
                if g["purpose"] == "new"
                for i in g["items"]
            }
        )
    )
    output = []
    for g in selected:
        g["revision"] = fingerprint([g["scope"], g.pop("versions")])
        latest = g["history"][0] if g["history"] else None
        g["version"] = latest.version if latest else 0
        if latest and latest.address and latest.revision == g["revision"]:
            g["decision"] = latest
        for item in g["items"]:
            item["excluded"] = bool(g.get("decision") and item["pk"] in latest.excluded)
            if g.get("decision") and not item["excluded"]:
                item["address"] = latest.address
            if g["purpose"] == "new":
                pk = item["pk"]
                recipient = request_rule(
                    payments[pk], item, previous.get(pk), g.get("decision"), rules[pk]
                )
                # A payment marked as paid without a date still needs attention.
                # Keep its draft blocked without asking for a valid address again.
                item["address_ready"] = recipient["ready"] and (
                    not item["issues"] or payments[pk].alliance_paid
                )
                rule = (
                    hold(recipient, item["issues"][0]) if item["issues"] else recipient
                )
                item["rule"] = rule
                # The business preview keeps both roles. The owner-only transport
                # builds a separate envelope and never uses these addresses.
                item["project"]["to"] = list(rule["to"])
                item["project"]["cc"] = list(rule["cc"])
                if not preview:
                    item["approval_digest"] = approval.request_digest(
                        payments[pk], item
                    )
                item["manual_reply"] = rule["ready"] and not valid_book_route(rule)
        if preview:
            # Never issue review credentials, drafts or addresses to a reader.
            output.append(
                {
                    "items": [
                        {
                            "pk": i["pk"],
                            "rule": {"ready": i["rule"]["ready"]},
                            "address_ready": i["address_ready"],
                            "manual_reply": i["manual_reply"],
                        }
                        for i in g["items"]
                    ],
                    "purpose": "new",
                }
            )
            continue
        # Preserve the revision stored with manual decisions. Bind the open
        # form separately to the exact rules (including per-payment overrides).
        g["form_revision"] = (
            fingerprint(
                [
                    g["revision"],
                    [[i.get("book"), i.get("rule")] for i in g["items"]],
                ]
            )
            if g["purpose"] == "new"
            else g["revision"]
        )
        g["token"] = signing.dumps(
            [user.pk, period.code, g["scope"], g["form_revision"], g["version"]],
            salt=SALT,
        )
        if payment_id:
            # Present the selected deal first after signing the canonical order.
            g["items"].sort(key=lambda i: i["pk"] != payment_id)
        output.append(g)
    return output


def all_ids(month):
    from apps.policies.models import PaymentSchedule

    return PaymentSchedule.objects.filter(
        due_date__year=month.year, due_date__month=month.month
    ).values("pk")


def attach(request, context, rows, *, pending_only=False):
    if not context["period"] or context["archived"]:
        return
    card = context.get("row")
    pk = card.payment.pk if card else None
    active = [
        r
        for r in rows
        if r.proposal and not r.forwards and (r.state == "pending" or r.requests)
    ]
    if allowed(request):
        # The adjacent month's plan needs no past recipients or message contents.
        current = (
            _groups(context["month"], request.user, pk, pending_only=True)
            if pending_only
            else groups(context["month"], request.user, pk)
        )
        context["address_groups"] = current
        if card:
            from .daily import annotate

            annotate(card, current, request.user)
    elif any(r.state == "pending" for r in active):
        from . import reviewers

        if context.get("installments") and reviewers.allowed(request):
            current = groups(context["month"], request.user, pk)
            # Only the matching project is available for approval. No address
            # decisions, group tokens, unrelated drafts or past recipients.
            mine = {
                r.payment.pk for r in active if r.cluster == reviewers.assigned(request)
            }
            context["address_groups"] = [
                {"purpose": "new", "items": [i for i in g["items"] if i["pk"] in mine]}
                for g in current
                if g["purpose"] == "new"
            ]
        else:
            current = _groups(context["month"], None, pk)
    else:
        current = []
    requested = {
        item["pk"]: item
        for group in current
        if group["purpose"] == "new"
        for item in group["items"]
    }
    forwards = forward_ready({r.payment.pk: r.payment for r in active})
    for r in active:
        if r.state not in ("pending", "requested"):
            continue
        item = requested.get(r.payment.pk) if r.state == "pending" else None
        r.manual_reply = bool(item and item["manual_reply"])
        r.destinations = dict(
            request=bool(item and item["address_ready"])
            if r.state == "pending"
            else None,
            forward=forwards[r.payment.pk],
        )


@never_cache
@require_POST
@csrf_protect
def decide(request):
    if not allowed(request):
        return HttpResponseForbidden()
    try:
        actor, code, scope, revision, version = signing.loads(
            request.POST.get("token", ""), salt=SALT, max_age=1800
        )
    except signing.BadSignature:
        return HttpResponse("Откройте группу заново.", status=400)
    if actor != request.user.pk:
        return HttpResponseForbidden()
    month = date.fromisoformat(code + "-01")
    try:
        with transaction.atomic():
            BillingPeriod.objects.select_for_update().get(
                year=month.year, month=month.month
            )
            group = next(
                (g for g in groups(month, request.user) if g["scope"] == scope), None
            )
            if (
                not group
                or group["form_revision"] != revision
                or group["version"] != version
            ):
                return stale()
            members = [i["pk"] for i in group["items"]]
            blocked = {i["pk"] for i in group["items"] if i["issues"]}
            action = request.POST.get("action")
            if action == "revoke" and group.get("decision"):
                address, excluded, source = "", [], "Отзыв"
            elif action == "confirm":
                selected = request.POST.getlist("members")
                selected_ids = {pk for pk in members if str(pk) in selected}
                addresses = request.POST.getlist("address")
                if (
                    not selected_ids
                    or len(selected_ids) != len(selected)
                    or selected_ids & blocked
                    or len(addresses) != 1
                    or addresses[0] not in group["options"]
                ):
                    return HttpResponse(
                        "Выберите адрес и точный состав дел.", status=400
                    )
                address = addresses[0]
                excluded = sorted(set(members) - selected_ids)
                source = (
                    "Фактический To в Flow"
                    if group["purpose"] == "used"
                    else "Контакты направления"
                    if group["direction"]
                    else "Справочник страховщика"
                )
            else:
                return HttpResponse(status=400)
            Decision.objects.create(
                period_code=code,
                scope=scope,
                revision=group["revision"],
                version=version + 1,
                purpose=group["purpose"],
                members=members,
                excluded=excluded,
                address=address,
                source=source,
                author_id=actor,
                author_name=request.user.get_username(),
            )
    except (BillingPeriod.DoesNotExist, IntegrityError):
        return stale()
    selected = request.POST.get("payment")
    payment_id = next((pk for pk in members if str(pk) == selected), members[0])
    return redirect(
        reverse(
            "digital_employees:payment",
            args=[payment_id],
            query={"period": code},
            fragment="addresses",
        )
    )


def stale():
    return HttpResponse(
        "Состав группы или решение изменились. Обновите список.", status=409
    )
