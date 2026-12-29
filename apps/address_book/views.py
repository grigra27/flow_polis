import json
from collections import defaultdict
from urllib.parse import urlencode
from uuid import uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.forms.models import model_to_dict
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts.context_processors import can_view_digital_employees
from apps.insurers.models import Branch, Insurer, LeasingManager
from apps.policies.services.policy_template import can_create_from_policy
from .directory import KINDS, directory, normalize
from .forms import ContactForm, Channels
from .models import Contact, Channel, SourceRecord, Route
from .services import PURPOSES, options, suggest, matches_payment


def number(value):
    if value in (None, ""):
        return None
    if not value.isdecimal() or len(value) > 18 or not int(value):
        raise Http404
    return int(value)


def token(payload):
    return salted_hmac(
        "address-book-v1",
        json.dumps(payload, sort_keys=True, default=str),
        algorithm="sha256",
    ).hexdigest()


def stale():
    return HttpResponse(
        "Данные изменились. Обновите страницу перед сохранением.", status=409
    )


def permissions(user):
    manage = can_create_from_policy(user)
    return dict(reviewer=manage, confirm=manage, edit=manage, create=manage)


def page(request, **context):
    return render(
        request, "address_book/index.html", {**permissions(request.user), **context}
    )


def home(**params):
    return redirect(reverse("address_book:index") + "?" + urlencode(params))


def audit(user, action, data, contact=None):
    SourceRecord.objects.create(
        source="audit",
        key="audit:" + uuid4().hex,
        contact=contact,
        data={"action": action, "actor": user.pk, "author": user.get_username()},
        raw=json.loads(json.dumps(data, default=str)),
        status="accepted",
    )


def search(request):
    from time import time

    term = request.POST.get("q", "").strip()[:200]
    params = {}
    for name in ("insurer", "branch", "manager", "contact"):
        if name == "insurer" and request.POST.get(name) in ("alliance", "unassigned"):
            params[request.POST[name]] = 1
            continue
        value = number(request.POST.get(name))
        if value:
            params[name] = value
    if "insurer" in params and request.POST.get("direction") in contact_filters():
        params["direction"] = request.POST["direction"]
    kind = request.POST.get("kind")
    if kind in KINDS:
        params["kind"] = kind
    if term:
        now = int(time())
        entries = {
            k: v
            for k, v in request.session.get("book_queries", {}).items()
            if v[0] == request.user.pk and v[1] > now
        }
        key = uuid4().hex
        entries[key] = [request.user.pk, now + 1200, term]
        request.session["book_queries"] = dict(list(entries.items())[-6:])
        params["search"] = key
    return home(**params)


def contact_filters():
    from .directions import CHOICES

    return {**dict(CHOICES), "unset": "Не указано"}


def listing(request, ctx):
    from time import time
    from .contact_profile import is_alliance

    term = ""
    if "search" in request.GET:
        item = request.session.get("book_queries", {}).get(request.GET["search"])
        if not item or item[0] != request.user.pk or item[1] <= time():
            raise Http404("Поиск истёк. Откройте адресную книгу заново.")
        term = item[2]
    ctx["search_text"] = term
    params = request.GET
    chosen = params.get("contact")
    if chosen and chosen.startswith("i") and chosen[1:].isdecimal():
        # A legacy insurer link must not silently select a different contact.
        raise Http404
    # Keep old branch mailbox bookmarks in the leasing manager filter.
    ctx["contact_kind"] = (
        "manager" if params.get("kind") == "branch" else params.get("kind")
    )
    # Count the same visible, filtered records that can be opened by this user.
    rows = directory(
        reviewer=ctx["reviewer"],
        query=term,
        kind=ctx["contact_kind"],
        branch=ctx["branch_id"],
        manager=ctx["manager_id"],
    )
    groups = defaultdict(list)
    visible = []
    for row in rows:
        channels = [
            ch
            for ch in row["channels"]
            if ch.kind in ("phone", "email") and ch.value.strip()
        ]
        row["channels"] = channels
        company = row["insurer"]
        row["group"] = company.pk if company else None
        if row["alliance"]:
            row["group"] = "alliance"
        if channels:
            groups[row["group"]].append(row)
            visible.append(row)
    companies = sorted(
        ctx["companies"].values(), key=lambda company: company.insurer_name.casefold()
    )
    ctx["company_counts"] = [
        (company, len(groups.get(company.pk, ()))) for company in companies
    ]
    ctx["other_count"] = len(groups.get(None, ()))
    ctx["alliance_count"] = len(groups["alliance"])
    scope = ctx["insurer_id"]
    if not scope and params.get("alliance") == "1":
        scope = "alliance"
    constrained = scope is not None or params.get("unassigned") == "1"
    selected = next((r for r in rows if r["key"] == chosen), None)
    if constrained:
        # Keep old links to a contact that moved between organization groups.
        if selected and selected["group"] != scope:
            if not (
                (selected["group"] == "alliance" and scope is None)
                or (
                    scope == "alliance"
                    and selected["insurer"]
                    and is_alliance(None, selected["channels"])
                )
            ):
                selected = None
        rows = groups.get(scope, [])
    if not selected and chosen and chosen.isdecimal() and len(chosen) <= 18:
        if Contact.objects.filter(pk=chosen, status="archived").exists():
            raise Http404
    if constrained:
        visible = rows
    if not selected and visible and "page" in params:
        # Old bookmarks may identify only a page.
        selected = Paginator(visible, 18).get_page(params["page"])[0]
    if not selected and visible:
        selected = visible[0]
        if not (
            constrained
            or term
            or ctx["branch_id"]
            or ctx["manager_id"]
            or params.get("kind")
        ):
            selected = next(
                (
                    r
                    for company in companies
                    for r in groups.get(company.pk, ())
                    if r["channels"]
                ),
                selected,
            )
    active = selected["group"] if selected else scope
    from .directions import split_ids

    company_id = active
    if company_id and company_id in split_ids():
        filters = contact_filters()
        members = groups[company_id]

        def codes(row):
            return (
                (row["record"].directions or ["unset"]) if row["record"] else ["unset"]
            )

        for member in members:
            member["direction_label"] = " · ".join(
                name for key, name in filters.items() if key in codes(member)
            )
        current = params.get("direction", "") if constrained else ""
        if current not in filters:
            current = ""
        ctx["direction_filters"] = [
            (key, title, sum(key in codes(row) for row in members))
            for key, title in filters.items()
        ]
        ctx["direction_total"] = len(members)
        ctx["contact_direction"] = current
        if current:
            groups[company_id] = [r for r in members if current in codes(r)]
            if selected and current not in codes(selected):
                selected = next(iter(groups[company_id]), None)
    ctx.update(
        results=groups.get(active, []) if selected else [],
        selected=selected,
        kinds=KINDS,
        active_company=active,
        alliance_active=active == "alliance",
        other_active=active is None and (selected is not None or constrained),
    )
    if selected:
        record = selected["record"]
        if selected["manager"]:
            from apps.policies.models import Policy

            ctx["deal_branches"] = Branch.objects.filter(
                pk__in=Policy.objects.filter(
                    leasing_manager=selected["manager"]
                ).values("branch_id")
            )
        if record and ctx["reviewer"]:
            from .review_contacts import prepare, visibility_note

            ctx["sources"] = record.sources.order_by("-pk").defer("raw")
            ctx["visibility_note"] = visibility_note(
                record, ctx["sources"], selected["channels"]
            )
            prepare(request, ctx, record)
        if (
            record
            and ctx["edit"]
            and not ctx["reviewer"]
            and record.channels.filter(private=True).exists()
        ):
            ctx["edit"] = False


def _route_choices(ctx):
    for purpose, title in PURPOSES.items():
        if purpose == "quote" and ctx["payment_id"] and ctx["purpose"] != "quote":
            continue
        params = {"tab": "route", "purpose": purpose, **ctx["catalog_back"]}
        if ctx["creating"]:
            params["new"] = 1
        if purpose == "request" and ctx.get("direction"):
            params["direction"] = ctx["direction"]
        for field in ("insurer", "branch", "manager", "payment", "contact"):
            value = ctx.get(field + "_id")
            if value and (field != "contact" or ctx["confirm"]):
                params[field] = value
        yield purpose, title, urlencode(params)


def _recipient_choices(
    pool,
    selected,
    current,
    existing,
    manager_scope=False,
    labels=None,
    *,
    explicit=False,
):
    """Mark candidates separately from the complete, currently valid selection."""
    roles = {t["key"]: t["role"] for t in current.targets} if current else {}
    preferred = set()
    if selected:
        keys = {
            f"channel:{pk}" for pk in selected.channels.values_list("pk", flat=True)
        }
        preferred = keys.intersection(pool)

    # One row per mailbox. Keep the approved key and stamp even when an
    # insurer mailbox and an address from the contact card coincide.
    def priority(key):
        return (
            key not in roles,
            manager_scope and key != "manager",
            key != "backup",
            not key.startswith("fixed:"),
            key not in preferred,
            bool(labels) and key not in labels,
        )

    by_address = {}
    marked_addresses = {pool[k]["value"].casefold() for k in preferred}
    for key in sorted(pool, key=priority):
        # Filter before deduplication. Keep the full pool for signatures and POST.
        if key in ("email_primary", "email_secondary") and key not in roles:
            continue
        channel = pool[key]
        address = channel["value"].casefold()
        if address not in by_address:
            by_address[address] = dict(
                channel, role=roles.get(key), preferred=address in marked_addresses
            )

    rows = list(by_address.values())
    marked = [row for row in rows if row["preferred"]]
    if len(marked) == 1 and not existing and not explicit:
        marked[0]["role"] = "to"
    # Preserve the stored order, including the first general recipient.
    order = {key: n for n, key in enumerate(roles)}
    rows.sort(key=lambda row: (order.get(row["key"], len(order)), not row["preferred"]))
    return rows, len(marked)


def route_context(ctx, params, user_id):
    from . import directions, request_pairs
    from .route_catalog import catalog, contact_rules, _query
    from .route_state import (
        checked_saved,
        legacy_manager,
        saved_revision,
        visible_history,
    )
    from .services import forward_manager_scope

    if "for_contact" in params:
        ctx["contact_rules"] = contact_rules(ctx, params["for_contact"])
        return

    for field in ("new", "edit", "legacy_branch", "delete"):
        if field in params and params.getlist(field) != ["1"]:
            raise Http404
    creating, editing = "new" in params, "edit" in params
    deleting = "delete" in params
    if deleting and not editing:
        raise Http404
    if creating and (editing or "legacy_branch" in params):
        raise Http404
    if (editing or creating) and not ctx["confirm"]:
        raise PermissionDenied
    for field in (
        "tab",
        "purpose",
        "insurer",
        "branch",
        "payment",
        "contact",
        "manager",
        "direction",
    ):
        if len(params.getlist(field)) > 1:
            raise Http404
    ctx.update(creating=creating, editing=editing)
    exact = (
        creating
        or editing
        or any(
            k in params
            for k in (
                "purpose",
                "insurer",
                "branch",
                "manager",
                "payment",
                "contact",
                "direction",
            )
        )
    )
    selection = {}
    for key, mapping in (
        ("purpose", PURPOSES),
        ("direction", dict(directions.CHOICES)),
        ("insurer", ctx["companies"]),
        ("branch", ctx["offices"]),
    ):
        browse, back = "filter_" + key, "back_" + key
        if (browse if exact else back) in params:
            raise Http404
        field = back if exact else browse
        if len(params.getlist(field)) > 1:
            raise Http404
        value = (
            params.get(field)
            if key in ("purpose", "direction")
            else number(params.get(field))
        )
        if value is not None:
            if value not in mapping:
                raise Http404
            selection[browse] = value
    if not exact:
        ctx["catalog"] = catalog(
            ctx,
            selection.get("filter_insurer"),
            selection.get("filter_branch"),
            selection.get("filter_purpose"),
            selection.get("filter_direction"),
        )
        return
    ctx["catalog_query"] = urlencode({"tab": "route", **selection})
    ctx["catalog_back"] = {
        name.replace("filter_", "back_", 1): value for name, value in selection.items()
    }
    purpose = ctx["purpose"]
    insurer, branch, manager, payment = (
        ctx[k + "_id"] for k in ("insurer", "branch", "manager", "payment")
    )
    if purpose not in PURPOSES:
        raise Http404
    split_ids = directions.split_ids() if purpose == "request" else set()
    split = insurer in split_ids
    direction = params.get("direction", "")
    if direction and (not split or not directions.known(direction)):
        raise Http404
    policy_snapshot = None
    if split and payment:
        from apps.policies.models import PaymentSchedule

        item = (
            PaymentSchedule.objects.select_related("policy__insurance_type")
            .filter(pk=payment)
            .first()
        )
        if item:
            policy_snapshot = (item.policy_id, item.policy.insurance_type_id)
            actual = directions.for_policy(item.policy, split_ids=split_ids)
            if actual == directions.UNKNOWN:
                ctx["unknown_direction"] = True
            # Old payment links did not carry a direction. Always check an explicit one.
            if not direction and directions.known(actual):
                direction = actual
    ctx.update(
        direction=direction,
        direction_label=directions.label(direction) if direction else "",
        split_ids=split_ids,
        direction_choices=directions.CHOICES if split_ids else [],
        requires_direction=split,
    )
    ctx["task_title"] = PURPOSES[purpose]
    ctx["reset_query"] = _query(
        purpose=purpose, new=1 if creating else None, **ctx["catalog_back"]
    )
    args = dict(
        purpose=purpose,
        insurer_id=insurer,
        branch_id=branch,
        manager_id=manager,
        payment_id=payment,
        direction=direction,
    )
    selected = None
    if ctx.get("contact_id"):
        selected = get_object_or_404(
            Contact.objects.filter(private=False).exclude(status="archived"),
            pk=ctx["contact_id"],
        )
    answer = suggest(**args)
    ctx.update(answer=answer, route_choices=list(_route_choices(ctx)))
    if payment and not matches_payment(
        payment,
        insurer,
        branch,
        manager,
        direction=direction if purpose == "request" else None,
    ):
        ctx["invalid_payment"] = True
        return
    if split and not direction:
        # Legacy branch links can still lead to the picker, never a writable scope.
        ctx["editing"] = False
        if ctx["confirm"]:
            ctx["route_contact"] = selected
        return
    current = None
    if answer["ready"]:
        current = Route.objects.get(pk=answer["rule_id"])
        ctx.update(
            current_until=current.until,
            current_scope="payment"
            if current.payment_id
            else "manager"
            if ":m:" in current.scope
            else "branch"
            if current.branch_id
            else "company",
        )
    if not ctx["confirm"]:
        return
    ctx["route_contact"] = selected
    if purpose == "forward":
        if not branch:
            if editing:
                raise Http404
            return
        if not payment:
            insurer = None
    elif not insurer:
        if editing:
            raise Http404
        return
    key = directions.scope(f"{purpose}:{insurer}:{branch}:{payment}", direction)
    legacy = "legacy_branch" in params
    if legacy:
        previous = saved_revision(Route.objects.filter(scope=key).order_by("-version"))
        if (
            purpose != "forward"
            or payment
            or not manager
            or legacy_manager(previous) != manager
        ):
            raise Http404
    manager_scope = bool(
        purpose == "forward" and manager and not payment and not legacy
    )
    if manager_scope:
        key = forward_manager_scope(branch, manager)
    history = list(Route.objects.filter(scope=key).order_by("-version"))
    latest = history[0] if history else None
    # Deleted scopes are free for reuse, but revision numbers never restart.
    version = latest.version if latest else 0
    deleted = bool(latest and latest.status == "deleted" and latest.targets == [])
    if deleted:
        latest = None
    if editing and not latest:
        raise Http404
    saved = saved_revision(history)
    disabled = bool(latest and latest.status in ("blocked", "revoked"))
    if deleting and not disabled:
        raise Http404
    until = (latest.until if latest else None) or (saved.until if saved else None)
    expired = bool(until and until < timezone.localdate())
    edit_manager = manager
    if purpose == "forward" and not payment and not manager_scope:
        edit_manager = legacy_manager(saved)
        if edit_manager and not any(m.pk == edit_manager for m in ctx["managers"]):
            edit_manager = None
    ctx.update(
        scope=key,
        manager_scope=manager_scope,
        version=version,
        rule_insurer=insurer,
        disabled=disabled,
        deleting=deleting,
        can_disable=bool(latest and latest.status == "active"),
        expired=expired,
        saved_until=until,
        duplicate=bool(creating and latest),
        edit_query=_query(
            purpose=purpose,
            insurer=insurer,
            branch=branch,
            payment=payment,
            manager=edit_manager,
            direction=direction or None,
            edit=1,
            legacy_branch=1
            if edit_manager
            and not payment
            and not manager_scope
            and purpose == "forward"
            else None,
            **ctx["catalog_back"],
        ),
    )
    if ctx["duplicate"]:
        return
    if deleting:
        # Confirmation is bound to this editor and this exact stopped revision.
        ctx.update(
            delete_id=latest.pk,
            signature=token(
                [
                    "route-delete",
                    policy_snapshot,
                    params.get("direction"),
                    user_id,
                    key,
                    args,
                    legacy,
                    latest.pk,
                    version,
                    latest.status,
                ]
            ),
        )
        return
    pool = options(purpose, insurer, branch, manager, direction=direction)
    existing = bool(latest or answer["rule_id"])
    can_enable = bool(disabled and not expired and checked_saved(saved, pool))
    if can_enable and saved.targets[0]["key"].startswith("history:"):
        # Historical channels remain unavailable to ordinary pickers while stopped.
        target = saved.targets[0]
        pool[target["key"]] = dict(
            key=target["key"],
            value=target["stamp"][0],
            title="По истории запросов счетов",
            stamp=target["stamp"],
        )
    # The effective company rule may differ from the branch rule being edited.
    selected_rule = None if disabled or deleted else current
    if can_enable:
        selected_rule = saved
    labels = None
    if ctx.get("request_window") and purpose == "request" and branch and not payment:
        labels = request_pairs.matching(pool, insurer, branch)
    if direction and (
        creating
        or "requests" in params
        or (current and current.scope != key and not disabled)
    ):
        selected_rule = None
    rows, preferred = _recipient_choices(
        pool,
        selected,
        selected_rule,
        existing,
        manager_scope,
        labels,
        explicit=bool(direction),
    )
    if labels is not None:
        request_pairs.mark_changes(rows, latest)
    if "requests" in params:
        if direction and ctx.get("request_window") and branch and not payment:
            # Bind the simplified form to the exact payments and types shown.
            ctx["request_group"] = request_pairs.current_group(
                ctx, ctx["request_window"]
            )
        # Preserve even stale or inherited multi-recipient rules for manual review.
        previous = saved or current
        if not previous and answer.get("rule_id"):
            previous = Route.objects.filter(pk=answer["rule_id"]).first()
        if previous and not (
            isinstance(previous.targets, list)
            and len(previous.targets) == 1
            and isinstance(previous.targets[0], dict)
            and previous.targets[0].get("role") == "to"
        ):
            ctx["manual_request"] = _query(
                purpose="request",
                insurer=insurer,
                branch=branch,
                direction=direction or None,
                **({"edit": 1} if latest else {"new": 1}),
            )
        else:
            ctx["single_request"] = True
    mode = "new" if creating else "edit" if editing else "lookup"
    ctx.update(
        history=visible_history(history, pool) if latest else [],
        enable_targets=saved.targets if can_enable else None,
        pool=pool,
        route_rows=rows,
        preferred_count=preferred,
        branch_labels=labels,
        replace_needed=existing,
        inherited=bool(not latest and current and current.scope != key),
        can_enable=can_enable,
        signature=token(
            [
                "route-single" if "requests" in params else "route-v2",
                policy_snapshot,
                params.get("direction"),
                ctx.get("request_group", {}).get("members"),
                user_id,
                mode,
                key,
                args,
                legacy,
                pool,
                version,
                latest.status if latest else None,
                until,
                expired,
                can_enable,
                saved.targets if saved else None,
                ctx.get("contact_id"),
                answer,
            ]
        ),
    )


def _route_recipients(post, rows):
    """Also support native radio submission when JS is unavailable."""
    fields = {name for name in post if name.startswith("role:")}
    if not fields:
        return {role: post.getlist(role) for role in ("to", "cc")}
    if "to" in post or "cc" in post or fields != {"role:" + row["key"] for row in rows}:
        return None
    recipients = {"to": [], "cc": []}
    for row in rows:
        values = post.getlist("role:" + row["key"])
        if len(values) != 1 or values[0] not in ("to", "cc", "none"):
            return None
        if values[0] != "none":
            recipients[values[0]].append(row["key"])
    return recipients


def _duplicate_response(request, ctx):
    response = page(request, **dict(ctx, duplicate=True))
    response.status_code = 409
    return response


def decide_route(request, ctx):
    if not ctx["confirm"]:
        raise PermissionDenied
    if ctx.get("duplicate"):
        return _duplicate_response(request, ctx)
    post = request.POST
    if (
        not ctx.get("signature")
        or len(post.getlist("signature")) != 1
        or not constant_time_compare(post["signature"], ctx["signature"])
        or len(post.getlist("action")) != 1
        or any(
            k in post
            for k in (
                "mode",
                "new",
                "edit",
                "scope",
                "version",
                "purpose",
                "branch",
                "manager",
                "payment",
                "insurer",
                "legacy_branch",
                "direction",
            )
        )
    ):
        return stale()
    action = post["action"]
    if ctx.get("manual_request"):
        return HttpResponse("Проверьте состав в обычном редакторе.", status=409)
    if ctx.get("single_request") and (
        action != "active"
        or set(post) - {"action", "signature", "csrfmiddlewaretoken", "to", "replace"}
        or len(post.getlist("to")) != 1
        or post["to"] not in {row["key"] for row in ctx["route_rows"]}
    ):
        return HttpResponse("Выберите один адрес без копии.", status=400)
    if "until" in post:
        return HttpResponse("Срок действия нельзя изменить в этой форме.", status=400)
    targets = []
    if ctx["deleting"]:
        if action != "delete" or set(post) - {
            "csrfmiddlewaretoken",
            "action",
            "signature",
        }:
            return HttpResponse(status=400)
        action = "deleted"
    elif ctx["expired"] and action not in ("blocked", "revoked"):
        return HttpResponse("Срок правила истёк. Включение недоступно.", status=409)
    elif action == "enable":
        if not ctx["can_enable"]:
            return stale()
        targets = ctx["enable_targets"]
        if any(k in ("to", "cc") or k.startswith("role:") for k in post):
            submitted = _route_recipients(post, ctx["route_rows"])
            expected = {
                role: [t["key"] for t in targets if t["role"] == role]
                for role in ("to", "cc")
            }
            if submitted != expected:
                return HttpResponse(
                    "Состав изменён. Нажмите «Сохранить и включить».", status=409
                )
        action = "active"
    elif action == "active":
        if ctx["inherited"] and not ctx["creating"] and post.get("replace") != "yes":
            return HttpResponse("Подтвердите создание отдельного правила.", status=400)
        recipients = _route_recipients(request.POST, ctx["route_rows"])
        if recipients is None:
            return HttpResponse("Проверьте роли получателей.", status=400)
        used = set()
        for role in ("to", "cc"):
            keys = recipients[role]
            if not keys and (role == "to" or ctx["purpose"] == "forward"):
                return HttpResponse(
                    "Заполните «Кому». Для передачи счёта в Альянс укажите куратора в поле «Копия».",
                    status=400,
                )
            for key in keys:
                channel = ctx["pool"].get(key)
                if not channel or channel["value"].casefold() in used:
                    return HttpResponse("Адрес недоступен или повторяется.", status=400)
                used.add(channel["value"].casefold())
                targets.append(dict(key=key, role=role, stamp=channel["stamp"]))
    elif (
        action not in ("revoked", "blocked")
        or ctx["creating"]
        or ctx["disabled"]
        or not ctx["replace_needed"]
    ):
        return HttpResponse(status=400)
    try:
        with transaction.atomic():
            if action == "deleted":
                latest = (
                    Route.objects.select_for_update()
                    .filter(scope=ctx["scope"])
                    .order_by("-version")
                    .first()
                )
                if (
                    not latest
                    or latest.pk != ctx["delete_id"]
                    or latest.version != ctx["version"]
                    or latest.status not in ("blocked", "revoked")
                    or latest.purpose != ctx["purpose"]
                    or latest.insurer_id != ctx["rule_insurer"]
                    or latest.branch_id != ctx["branch_id"]
                    or latest.payment_id != ctx["payment_id"]
                ):
                    return stale()
            written = Route.objects.create(
                scope=ctx["scope"],
                version=ctx["version"] + 1,
                purpose=ctx["purpose"],
                insurer_id=ctx["rule_insurer"],
                branch_id=ctx["branch_id"],
                payment_id=ctx["payment_id"],
                until=None if action == "deleted" else ctx["saved_until"],
                author_id=request.user.pk,
                targets=targets,
                status=action,
            )
            if action == "active":
                check = suggest(
                    purpose=ctx["purpose"],
                    insurer_id=ctx["rule_insurer"],
                    branch_id=ctx["branch_id"],
                    manager_id=ctx["manager_id"],
                    payment_id=ctx["payment_id"],
                    direction=ctx["direction"],
                )
                if not check["ready"] or check["rule_id"] != written.pk:
                    transaction.set_rollback(True)
                    return stale()
    except IntegrityError:
        # Two creators may both have seen version zero before one won the insert.
        if ctx["creating"] and Route.objects.filter(scope=ctx["scope"]).exists():
            return _duplicate_response(request, ctx)
        return stale()
    message = {
        "active": "Правило сохранено.",
        "deleted": "Правило удалено. История изменений сохранена.",
    }.get(action, "Правило отключено.")
    messages.success(request, message)
    if ctx["editing"] or ctx["creating"]:
        return redirect(reverse("address_book:index") + "?" + ctx["catalog_query"])
    return redirect(request.get_full_path())


TRANSFER_GROUPS = {
    "invoices": ("Счета и взносы", "Проверить работу со счетами или взносами"),
    "all": ("Все территории", "Все территории без уточнения"),
    "mixed": ("Все и отдельные", "Все и отдельные территории"),
    "phones": ("Телефоны", "Разобрать телефон или добавочный"),
    "current": ("Актуальность", "Проверить актуальность или замену"),
}


def working_sources():
    # A subquery leaves nullable contact rows lockable on PostgreSQL.
    return SourceRecord.objects.exclude(
        contact_id__in=Contact.objects.filter(status="archived").values("pk")
    )


def transfer_page(user, group, page_number, *, lock=False):
    from .yonote import digest
    from .yonote_import import mark

    if group not in TRANSFER_GROUPS:
        raise Http404
    flag = TRANSFER_GROUPS[group][1]
    pending = (
        working_sources()
        .filter(source="yonote", status__in=["review", "clarify"])
        .order_by("pk")
    )
    ids = [pk for pk, flags in pending.values_list("pk", "flags") if flag in flags]
    pager = Paginator(ids, 30).get_page(page_number)
    rows = pending.filter(pk__in=pager.object_list)
    if lock:
        rows = rows.select_for_update()
    rows = list(rows)
    contacts = (
        Contact.objects.filter(pk__in=[r.contact_id for r in rows])
        .order_by("pk")
        .prefetch_related("channels", "branches")
    )
    if lock:
        contacts = contacts.select_for_update()
    contacts = {c.pk: c for c in contacts}
    state = []
    for row in rows:
        row.contact = contacts.get(row.contact_id)
        revision = mark(row.contact) if row.contact else None
        raw_digest = digest(row.raw)
        row.selectable = (
            row.status == "review"
            and flag in row.flags
            and row.contact is not None
            and row.contact.status != "archived"
            and row.data.get("outcome") in (None, "new", "matched")
            and row.data.get("created_contact", revision) == revision
            and row.data.get("raw_digest", raw_digest) == raw_digest
        )
        state.append([model_to_dict(row), row.pk, revision])
    pager.object_list = rows
    return pager, token(["transfer", user.pk, group, pager.number, state])


@never_cache
@login_required
@require_POST
@transaction.atomic
def resolve_group(request):
    if not can_create_from_policy(request.user):
        raise PermissionDenied
    group = request.POST.get("group")
    status = request.POST.get("status")
    ids = request.POST.getlist("rows")
    if (
        group not in TRANSFER_GROUPS
        or status not in ("accepted", "clarify")
        or not 1 <= len(ids) <= 30
        or len(set(ids)) != len(ids)
    ):
        return HttpResponse("Проверьте выбор строк и действие.", status=400)
    page_number = number(request.POST.get("page"))
    pager, signature = transfer_page(request.user, group, page_number, lock=True)
    eligible = {str(r.pk): r for r in pager if r.selectable}
    if (
        page_number != pager.number
        or request.POST.get("signature") != signature
        or not set(ids) <= eligible.keys()
    ):
        return stale()
    batch_id = uuid4().hex
    for pk in ids:
        row = eligible[pk]
        row.status = status
        row.save(update_fields=["status"])
        audit(
            request.user,
            "Групповой разбор переноса",
            dict(
                pk=row.pk,
                group=group,
                batch_id=batch_id,
                previous="review",
                status=status,
            ),
            row.contact,
        )
    messages.success(
        request,
        f"Обработано записей переноса — {len(ids)}. Контакты и правила переписки не менялись.",
    )
    return home(tab="review", queue="yonote", group=group, page=pager.number)


def review(request, ctx):
    from .review_contacts import queue_context

    if not ctx["reviewer"]:
        raise PermissionDenied
    if not request.GET.get("source") and not request.GET.get("queue"):
        return queue_context(request, ctx)
    if request.GET.get("source"):
        source = get_object_or_404(
            working_sources().select_related("contact"),
            pk=number(request.GET["source"]),
        )
        ctx.update(
            source=source,
            original=json.dumps(
                dict(raw=source.raw, data=source.data, flags=source.flags),
                indent=2,
                ensure_ascii=False,
            ),
        )
        if source.source == "history":
            ctx["related"] = (
                Contact.objects.exclude(status="archived")
                .filter(
                    channels__kind="email",
                    channels__value__iexact=source.data.get("email", ""),
                )
                .distinct()
            )
            if request.user.has_perm("billing.view_billingtask"):
                from apps.billing.models import BillingTask

                ctx["tasks"] = BillingTask.objects.filter(
                    pk__in=source.data.get("task_ids", [])
                )
        return
    candidates = (
        working_sources()
        .filter(status__in=["review", "clarify"])
        .exclude(source="audit")
        .select_related("contact")
        .defer("raw")
    )
    lookup = defaultdict(list)
    for address, cid in (
        Channel.objects.filter(kind="email")
        .exclude(contact__status="archived")
        .values_list("value", "contact_id")
    ):
        lookup[address.strip().casefold()].append(cid)
    queue = []
    selected = request.GET.get("queue", "")
    if selected == "all":
        selected = ""
    group = request.GET.get("group") if selected == "yonote" else None
    if selected == "yonote":
        ctx["transfer_groups"] = TRANSFER_GROUPS
    if group:
        pager, signature = transfer_page(request.user, group, request.GET.get("page"))
        ctx.update(
            group=group,
            queue=pager,
            transfer_signature=signature,
            available=sum(row.selectable for row in pager),
        )
    rows = pager if group else candidates.order_by("pk")
    for s in rows:
        email = s.data.get("email", "") or ""
        s.linked = lookup[email.strip().casefold()]
        if selected and s.source != selected:
            continue
        s.title = (
            email
            or (s.contact.name if s.contact else s.data.get("name", ""))
            or "Уточнить контакт"
        )
        s.company = ctx["companies"].get(s.data.get("insurer_id")) or (
            ctx["companies"].get(s.contact.insurer_id) if s.contact_id else None
        )
        s.office = ctx["offices"].get(s.data.get("branch_id"))
        if group:
            continue
        hints = normalize(" ".join(map(str, s.flags)))
        s.rank = (
            0
            if any(t in hints for t in ("счет", "счёт", "взнос", "invoice", "billing"))
            else 1
            if email
            else 2
            if s.flags
            else 3
        )
        queue.append(s)
    if group:
        return
    queue.sort(key=lambda s: s.rank)
    ctx["queue"] = Paginator(queue, 30).get_page(request.GET.get("page"))
    ctx["history_count"] = len(
        {
            s.data.get("email", "").casefold()
            for s in queue
            if s.source == "history" and s.data.get("email")
        }
    )


@never_cache
@login_required
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def index(request):
    params = request.GET
    ctx = permissions(request.user)
    tab = params.get("tab", "contacts")
    if not ctx["reviewer"] and (tab == "review" or "source" in params):
        raise PermissionDenied
    if not ctx["confirm"] and tab == "route" and request.method == "POST":
        raise PermissionDenied
    if "for_contact" in params:
        if request.method != "GET":
            return HttpResponse(status=405)
        if (
            params.getlist("tab") != ["route"]
            or set(params) != {"tab", "for_contact"}
            or len(params.getlist("for_contact")) != 1
        ):
            raise Http404
    if "q" in params:
        return HttpResponse("Повторите поиск из формы адресной книги.", status=400)
    if tab == "help":
        if request.method != "GET":
            return HttpResponse(status=405)
        return page(request, tab=tab, can_review=ctx["reviewer"])
    if request.method == "POST" and tab == "contacts" and "q" in request.POST:
        return search(request)
    ctx.update(
        tab=tab,
        purpose=params.get("purpose", "request"),
        purposes=PURPOSES,
        companies=Insurer.objects.in_bulk(),
        offices=Branch.objects.in_bulk(),
        managers=LeasingManager.objects.select_related("branch").order_by("name"),
    )
    for key, mapping in (
        ("insurer", ctx["companies"]),
        ("branch", ctx["offices"]),
        ("manager", {m.pk: m for m in ctx["managers"]}),
    ):
        pk = number(params.get(key))
        if pk and pk not in mapping:
            raise Http404
        ctx[key] = mapping.get(pk)
        ctx[key + "_id"] = pk
    ctx["payment_id"] = number(params.get("payment"))
    ctx["can_review"] = ctx["reviewer"]
    if ctx["tab"] == "route":
        ctx["contact_id"] = number(params.get("contact"))
        from . import request_pairs

        ctx["can_see_requests"] = ctx["confirm"] and can_view_digital_employees(
            request.user
        )
        if "requests" in params and not ctx["can_see_requests"]:
            raise PermissionDenied
        if ctx["can_see_requests"]:
            ctx["request_window"] = request_pairs.window(params)
            if "requests" in params and set(params) == {"tab", "requests"}:
                if request.method != "GET":
                    return HttpResponse(status=405)
                ctx["request_list"] = request_pairs.listing(ctx["request_window"])
                return page(request, **ctx)
        route_context(ctx, params, request.user.pk)
        if "requests" in params:
            if ctx.get("request_group") == {} or (
                ctx.get("requires_direction")
                and not ctx.get("direction")
                and ctx["branch_id"]
                and not ctx["payment_id"]
            ):
                if request.method == "POST":
                    return stale()
                return home(tab="route", requests=ctx["request_window"]["selected"])
            if not (
                ctx.get("scope")
                and ctx["purpose"] == "request"
                and ctx["branch_id"]
                and not ctx["payment_id"]
            ):
                raise Http404
            ctx["catalog_query"] = urlencode(
                {"tab": "route", "requests": ctx["request_window"]["selected"]}
            )
        if request.method == "POST":
            return decide_route(request, ctx)
        if ctx.get("branch_labels") is not None:
            ctx["request_preview"] = request_pairs.preview(
                ctx, ctx["request_window"], ctx["branch_labels"]
            )
    elif request.method != "GET":
        return HttpResponse(status=405)
    elif ctx["tab"] == "review":
        review(request, ctx)
    elif ctx["tab"] == "contacts":
        listing(request, ctx)
        chosen = params.get("contact")
        if chosen and "search" not in params and not ctx["reviewer"]:
            if not ctx["selected"] or ctx["selected"]["key"] != chosen:
                raise Http404
    else:
        raise Http404
    return page(request, **ctx)


@never_cache
@login_required
@require_POST
@transaction.atomic
def resolve(request, pk):
    if not can_create_from_policy(request.user):
        raise PermissionDenied
    source = get_object_or_404(working_sources().select_for_update(), pk=pk)
    status = request.POST.get("status")
    if source.status not in ("review", "clarify") or status not in (
        "accepted",
        "once",
        "archived",
        "clarify",
    ):
        return stale()
    source.status = status
    source.save(update_fields=["status"])
    audit(request.user, "Разбор источника", dict(pk=pk, status=status), source.contact)
    return home(tab="review", source=pk)


def snapshot(c):
    if not c.pk:
        return {}
    return dict(
        # An empty direction list is the original profile. Keep existing editor
        # signatures and audit comparisons valid across the additive migration.
        contact=model_to_dict(
            c, exclude=["branches"] + ([] if c.directions else ["directions"])
        ),
        branches=sorted(c.branches.values_list("pk", flat=True)),
        channels=list(
            c.channels.order_by("pk").values(
                "pk",
                "label",
                "kind",
                "value",
                "extension",
                "version",
                "status",
                "private",
            )
        ),
    )


@sensitive_post_parameters()
@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def editor(request, pk=None):
    rights = permissions(request.user)
    if not rights["edit" if pk else "create"]:
        raise PermissionDenied
    contact = (
        get_object_or_404(Contact.objects.select_for_update(), pk=pk)
        if pk
        else Contact()
    )
    if contact.status == "archived":
        if request.method == "POST":
            return stale()
        raise Http404
    if (
        pk
        and not rights["reviewer"]
        and (contact.private or contact.channels.filter(private=True).exists())
    ):
        raise PermissionDenied
    review_url = None
    if pk and rights["reviewer"] and request.GET.get("review") == "1":
        from .review_contacts import return_url

        review_url = return_url(request.GET, pk)
    before = snapshot(contact)
    signature = token(["contact-editor-v3", request.user.pk, before])
    data = request.POST if request.method == "POST" else None
    initial = {}
    src = None
    if not pk and request.GET.get("source") and rights["reviewer"]:
        src = get_object_or_404(
            working_sources(), pk=number(request.GET["source"]), source="history"
        )
        initial = {
            "insurer": src.data.get("insurer_id"),
            "kind": "mailbox",
            "branch": src.data.get("branch_id")
            if src.data.get("purpose") == "forward"
            else None,
        }
    form = ContactForm(data, instance=contact, initial=initial)
    channels = Channels(
        data,
        instance=contact,
        initial=[{"kind": "email", "value": src.data["email"]}]
        if src and data is None
        else None,
    )
    if data is not None:
        if data.get("signature") != signature:
            return stale()
        if form.is_valid() and channels.is_valid():
            existing = [f.instance.pk for f in channels.initial_forms]
            if (
                sorted(x for x in existing if x)
                != sorted(i["pk"] for i in before.get("channels", []))
                or None in existing
            ):
                return stale()
            if not rights["reviewer"] and (
                contact.private or any(f.instance.private for f in channels.forms)
            ):
                raise PermissionDenied
            if not any(
                f.cleaned_data and f.instance.status != "archived"
                for f in channels.forms
            ):
                form.add_error(None, "Нужен хотя бы один действующий способ связи.")
            else:
                now = timezone.now()
                if form.has_changed() or not pk:
                    contact.version += int(bool(pk))
                    contact.verified_at = now if contact.status == "active" else None
                    form.save()
                for ch in channels.save(commit=False):
                    ch.contact = contact
                    ch.version += int(bool(ch.pk))
                    ch.verified_at = now if ch.status == "active" else None
                    ch.save()
                if src and not src.contact_id:
                    SourceRecord.objects.filter(pk=src.pk, contact=None).update(
                        contact=contact
                    )
                audit(
                    request.user,
                    "Изменение" if pk else "Создание",
                    dict(before=before, after=snapshot(contact)),
                    contact,
                )
                messages.success(
                    request,
                    "Карточка сохранена. Получателей указывают отдельно в «Правилах переписки».",
                )
                if review_url:
                    return redirect(review_url)
                return home(
                    contact=contact.pk,
                    **{
                        k: request.GET[k]
                        for k in (
                            "page",
                            "search",
                            "branch",
                            "insurer",
                            "manager",
                            "kind",
                        )
                        if k in request.GET
                    },
                )
    return page(
        request,
        tab="editor",
        review_url=review_url,
        form=form,
        channels=channels,
        signature=signature,
    )
