"""Read-only directory of current rules, separate from the exact lookup form."""
from collections import Counter, defaultdict
from urllib.parse import urlencode

from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.utils import timezone

from apps.policies.models import PaymentSchedule
from . import directions
from .contact_profile import recipient_name
from .directory import directory
from .models import Channel, Route
from .services import (
    PURPOSES,
    forward_manager_scope,
    matches_payment,
    suggest,
    route_winners,
)
from .route_state import legacy_manager, saved_revision


def _query(**params):
    return urlencode(
        {"tab": "route", **{k: v for k, v in params.items() if v is not None}}
    )


def _current(disabled=False):
    # A revoked, suspended or expired revision also supersedes its predecessor.
    newer = Route.objects.filter(
        scope=OuterRef("scope"), version__gt=OuterRef("version")
    )
    latest = Route.objects.filter(~Exists(newer), purpose__in=PURPOSES).order_by(
        "scope"
    )
    if disabled:
        return latest.filter(status__in=("blocked", "revoked"))
    return latest.filter(
        Q(until=None) | Q(until__gte=timezone.localdate()), status="active"
    )


def _channel_ids(target):
    key = target["key"]
    if key.startswith("channel:"):
        return (int(key.split(":")[1]),)
    if key.startswith("history:"):
        # A validated history rule can reference several cards for one mailbox.
        return tuple(item[0] for item in target["stamp"][4])
    return ()


def _label_recipients(ctx, entries):
    """Decorate only the catalog, using identities already validated by suggest."""
    ids = {pk for _, targets in entries for t in targets for pk in _channel_ids(t)}
    channels = Channel.objects.filter(
        pk__in=ids,
        kind="email",
        status="active",
        private=False,
        contact__status="active",
        contact__private=False,
    ).values_list("pk", "value", "contact__name", "contact__department")
    names = {
        (pk, value.strip().casefold()): recipient_name(name, department)
        for pk, value, name, department in channels
    }
    managers = {m.pk: m for m in ctx["managers"]}

    def label(target, email, branch):
        key = target["key"]
        if key in ("manager", "backup") or key.startswith("fixed:"):
            manager = managers.get(target["stamp"][1])
            if manager and manager.email.strip().casefold() == email.casefold():
                return manager.full_name or manager.name
            return ""
        if key.startswith("branch:") and branch:
            return branch.branch_name
        labels = (names.get((pk, email.casefold())) for pk in _channel_ids(target))
        return " · ".join(dict.fromkeys(name for name in labels if name))

    for row, targets in entries:
        # Within each role, suggest keeps target order, including mixed To/Cc.
        columns = {"to": [], "cc": []}
        live = {role: iter(row[role]) for role in columns}
        for target in targets:
            role = target["role"]
            email = next(live[role])
            columns[role].append((label(target, email, row["branch"]), email))
        row["recipient_columns"] = (("Кому", columns["to"]), ("Копия", columns["cc"]))


def _rows(ctx, back, disabled=False):
    entries = list(_entries(ctx, back, disabled))
    if entries and not disabled:
        _label_recipients(ctx, entries)
    return [row for row, _ in entries]


def _coverage_key(rule):
    # A quote and an invoice may use different offices even for the same insurer.
    return rule.purpose, rule.insurer_id, directions.from_scope(rule.scope)


def _insurer_exceptions(rules):
    """Apply the live precedence for each task without resolving every branch."""
    common = {
        _coverage_key(r): r
        for r in rules
        if r.purpose in ("request", "quote") and not r.payment_id and not r.branch_id
    }
    histories = defaultdict(lambda: defaultdict(list))
    for r in Route.objects.filter(
        purpose__in={purpose for purpose, _, _ in common},
        insurer_id__in={i for _, i, _ in common},
        payment_id=None,
        branch_id__isnull=False,
    ).order_by("-version"):
        key = _coverage_key(r)
        if key in common:
            histories[key, r.branch_id][r.scope].append(r)
    excluded = defaultdict(set)
    for (key, branch), scopes in histories.items():
        rule = common[key]
        scopes[rule.scope] = [rule]
        if route_winners(scopes, exact=None) != [rule]:
            excluded[key].add(branch)
    return excluded


def insurer_coverage(rule, offices, exclusions=None):
    """Shared by the rule list, a contact's roles and the recipient lookup."""
    if exclusions is None:
        exclusions = _insurer_exceptions([rule])
    excluded = exclusions[_coverage_key(rule)]
    covered = tuple(b for pk, b in offices.items() if pk not in excluded)
    exceptions = sorted(str(offices[pk]) for pk in excluded if pk in offices)
    label = "Все филиалы"
    if exceptions:
        label = (
            "Все филиалы, кроме " + ", ".join(exceptions)
            if covered
            else "Общее правило сейчас не применяется"
        )
    return dict(covered=covered, exceptions=exceptions, coverage_label=label)


def _entries(ctx, back, disabled=False, *, addresses=None):
    rules = list(_current(disabled))
    if addresses is not None:
        # A valid target always retains its original email. Use the stamp only
        # to prune candidates; only live, revalidated recipients are displayed.
        rules = [
            r
            for r in rules
            if isinstance(r.targets, list)
            and any(
                isinstance(t, dict)
                and isinstance(t.get("stamp"), list)
                and t["stamp"]
                and isinstance(t["stamp"][0], str)
                and t["stamp"][0].strip().casefold() in addresses
                for t in r.targets
            )
        ]
        if not rules:
            return
    exclusions = _insurer_exceptions(rules) if not disabled else {}
    payments = dict(
        PaymentSchedule.objects.filter(
            pk__in=[r.payment_id for r in rules if r.payment_id]
        ).values_list("pk", "policy__leasing_manager_id")
    )
    managers = {m.pk: m for m in ctx["managers"]}
    split_ids = directions.split_ids()
    for rule in rules:
        purpose, insurer, branch, payment = (
            rule.purpose,
            rule.insurer_id,
            rule.branch_id,
            rule.payment_id,
        )
        specific = None
        code = directions.from_scope(rule.scope)
        if bool(code) != (purpose == "request" and insurer in split_ids):
            continue
        if rule.scope != directions.scope(
            f"{purpose}:{insurer}:{branch}:{payment}", code
        ):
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
        if disabled:
            if payment and not matches_payment(
                payment,
                insurer,
                branch,
                manager,
                direction=code if purpose == "request" else None,
            ):
                continue
            if purpose == "forward" and not payment and not specific:
                saved = saved_revision(
                    Route.objects.filter(scope=rule.scope).order_by("-version")
                )
                saved_manager = legacy_manager(saved)
                if saved_manager in managers:
                    manager, legacy = saved_manager, True
            answer = {"to": [], "cc": []}
        else:
            answer = suggest(
                purpose=purpose,
                insurer_id=insurer,
                branch_id=branch,
                manager_id=manager,
                payment_id=payment,
                direction=code,
            )
            if not answer["ready"] or (answer["rule_id"], answer["version"]) != (
                rule.pk,
                rule.version,
            ):
                continue
        row = dict(
            purpose=purpose,
            title=PURPOSES[purpose] + (" · " + directions.label(code) if code else ""),
            direction=code,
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
                direction=code or None,
                legacy_branch=1 if legacy else None,
                **back,
            ),
        )
        if (
            not disabled
            and purpose in ("request", "quote")
            and not branch
            and not payment
        ):
            row.update(insurer_coverage(rule, ctx["offices"], exclusions))
        yield row, targets


def catalog(ctx, insurer, branch, purpose=None, direction=None):
    split = purpose in (None, "request") and directions.split(
        ctx["companies"].get(insurer)
    )
    if direction and not split:
        raise Http404
    back = dict(
        back_insurer=insurer,
        back_branch=branch,
        back_purpose=purpose,
        back_direction=direction,
    )
    rows = _rows(ctx, back)
    selected = {
        "purpose": purpose,
        "direction": direction,
        "insurer": ctx["companies"].get(insurer),
        "branch": ctx["offices"].get(branch),
    }
    filters = dict(
        filter_purpose=purpose,
        filter_insurer=insurer,
        filter_branch=branch,
        filter_direction=direction,
    )

    def matching(except_key=None, source=rows):
        # Counts show the result of changing just this filter.
        return [
            row
            for row in source
            if all(
                value is None
                or key == except_key
                or (key == "direction" and except_key in ("insurer", "purpose"))
                or row[key] == value
                or (key == "branch" and value in row.get("covered", ()))
                for key, value in selected.items()
            )
        ]

    def facets(key, choices):
        eligible = matching(key)
        counts = Counter(r[key] for r in eligible)
        if key == "branch":
            for row in eligible:
                counts.update(row.get("covered", ()))

        def order(item):
            return (item != selected[key], -counts[item], str(item).casefold(), item.pk)

        if key not in ("purpose", "direction"):
            choices = sorted(choices, key=order)
        for item in [None, *choices]:
            value = item if key in ("purpose", "direction") or item is None else item.pk
            query = {**filters, f"filter_{key}": value}
            if key in ("insurer", "purpose"):
                query.pop("filter_direction")
            yield dict(
                item=item,
                selected=item == selected[key],
                count=counts[item] if item is not None else len(eligible),
                query=_query(**query),
            )

    visible = matching()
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
        selected_branch=selected["branch"],
        common_request=_query(
            purpose=purpose or "request", insurer=insurer, direction=direction, **back
        )
        if insurer and purpose in (None, "request", "quote")
        else None,
        disabled=matching(source=_rows(ctx, back, disabled=True))
        if ctx["confirm"]
        else [],
        total=len(rows),
        filtered=any(selected.values()),
        purposes=[
            dict(option, title=PURPOSES.get(option["item"], "Все задачи"))
            for option in facets("purpose", PURPOSES)
        ],
        directions=[
            dict(
                option,
                title=directions.label(option["item"])
                if option["item"]
                else "Все направления",
            )
            for option in facets("direction", dict(directions.CHOICES))
        ]
        if split
        else [],
        insurers=list(facets("insurer", ctx["companies"].values())),
        branches=list(facets("branch", ctx["offices"].values())),
        lookup=_query(
            purpose=purpose or "request",
            insurer=insurer if purpose != "forward" else None,
            direction=direction,
            branch=branch,
            **back,
        ),
    )


def _create_query(card, emails):
    from .contact_profile import valid_channel

    if not any(ch.status in ("active", "flow") and valid_channel(ch) for ch in emails):
        return None
    record = card["record"]
    if record:
        if record.status != "active":
            return None
        if record.insurer_id:
            return _query(
                new=1, purpose="request", contact=record.pk, insurer=record.insurer_id
            )
        if record.branch_id or card["branches"]:
            return _query(
                new=1, purpose="forward", contact=record.pk, branch=record.branch_id
            )
    elif card["manager"]:
        # The branch of the deal is not necessarily the manager's home branch.
        return _query(new=1, purpose="forward", manager=card["manager"].pk)
    elif card["branch"]:
        return _query(new=1, purpose="forward", branch=card["branch"].pk)


def _assigned(card, channel_keys, branch, target):
    key, stamp = target["key"], target["stamp"]
    if card is None:
        return key in channel_keys
    manager = card["manager"]
    if manager:
        return (
            key in ("manager", "backup", f"fixed:{manager.pk}")
            and len(stamp) == 3
            and type(stamp[1]) is int
            and stamp[1] == manager.pk
        )
    # suggest has already validated the branch mailbox index and live address.
    return branch == card["branch"] and key.startswith("branch:")


def contact_rules(ctx, key):
    # Resolve the exact visible key, never the directory's default selection.
    cards = directory(reviewer=ctx["reviewer"])
    card = next((c for c in cards if c["key"] == key), None)
    if not card:
        raise Http404
    record = card["record"]
    if not (record and ctx["reviewer"]) and not any(
        ch.kind in ("phone", "email") and ch.value.strip() for ch in card["channels"]
    ):
        raise Http404
    return card_roles(ctx, card)


def card_roles(ctx, card):
    """Use the visible card from the list or the exact lookup, never a name match."""
    record = card["record"]
    # Access to a card does not make its private or archived channels eligible.
    private = bool(record and record.private)
    emails = [
        ch
        for ch in card["channels"]
        if not private
        and ch.kind == "email"
        and ch.value.strip()
        and not ch.private
        and ch.status in ("active", "flow")
    ]
    addresses = {ch.value.strip().casefold() for ch in emails}
    channel_keys = {f"channel:{ch.pk}" for ch in emails if ch.pk}
    direct, matches, _ = _assignments(
        ctx, addresses, channel_keys, flow_card=None if record else card
    )
    return dict(
        key=card["key"],
        email_count=len(addresses),
        direct=direct,
        matches=[row for row in direct if row["coincident"]] + matches,
        name=card["name"],
        private=private,
        has_email=bool(emails),
        organization=card["organization"],
        create_query=_create_query(card, emails) if ctx["confirm"] and emails else None,
        groups=[("Действующие правила", direct), ("Совпадение по адресу", matches)],
    )


def editor_uses(ctx, snapshot):
    # Even after a validation error, use the saved channel IDs and addresses.
    emails = [
        c
        for c in snapshot["channels"]
        if c["kind"] == "email" and c["status"] == "active" and not c["private"]
    ]
    _, _, uses = _assignments(
        ctx,
        {c["value"].strip().casefold() for c in emails},
        {f'channel:{c["pk"]}' for c in emails},
    )
    return uses


def _assignments(ctx, addresses, channel_keys, *, flow_card=None):
    # Directory-only managers and branch mailboxes have no book channel IDs.
    direct, matches = [], []
    channel_rules = defaultdict(list)
    if addresses:
        for row, targets in _entries(ctx, {}, addresses=addresses):
            # suggest returns live values in target order within each role.
            live = {role: iter(row[role]) for role in ("to", "cc")}
            assigned, coincident = [], []
            for target in targets:
                role = target["role"]
                address = next(live[role])
                if address.casefold() not in addresses:
                    continue
                label = "Кому" if role == "to" else "Копия"
                if _assigned(flow_card, channel_keys, row["branch"], target):
                    assigned.append((label, address))
                    if flow_card is None:
                        pk = int(target["key"].removeprefix("channel:"))
                        channel_rules[pk].append((label, row))
                else:
                    coincident.append((label, address))
            if assigned or coincident:
                # One row per rule, even for two roles or mixed evidence.
                row.pop("to")
                row.pop("cc")
                row.update(assigned=assigned, coincident=coincident)
                (direct if assigned else matches).append(row)
    return direct, matches, channel_rules
