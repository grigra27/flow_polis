"""Read-only proposal addressing. Billing suggestions never authorize a quote."""
from collections import defaultdict
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q

from apps.address_book import services
from apps.address_book.contact_profile import recipient_name, serves_all
from apps.address_book.models import Channel, Route
from apps.insurers.models import Branch, Insurer
from .common import Problem, number, require, sign, string


def address(value):
    value = string(value, 254).strip()
    try:
        validate_email(value)
    except ValidationError:
        raise Problem("invalid_recipient") from None
    require(value.isascii(), "invalid_recipient")
    return value


def clean_roles(to, cc):
    result = {}
    used = set()
    for role, values in (("to", to), ("cc", cc)):
        require(isinstance(values, list) and len(values) <= 10, "recipient_limit")
        result[role] = []
        for value in values:
            email = address(value)
            require(email.casefold() not in used, "duplicate_recipient")
            used.add(email.casefold())
            result[role].append(email)
    require(result["to"], "missing_to")
    return result


def profile():
    # Compare the exact configured list. The legacy helper removes duplicates.
    bcc = settings.COMMUNICATIONS_BCC_EMAILS.strip()
    expected = settings.FLOW_MAIL_ALLOWED_BCC.strip()
    require(
        bcc and bcc == expected and not any(ch in bcc for ch in ",;"),
        "profile_unavailable",
        503,
    )
    try:
        sender = address(settings.COMMUNICATIONS_FROM_EMAIL)
        name = string(settings.COMMUNICATIONS_FROM_NAME)
        address(bcc)
    except Problem:
        raise Problem("profile_unavailable", 503) from None
    require(sender.casefold() != bcc.casefold(), "profile_unavailable", 503)
    return {
        "sender": sender,
        "sender_name": name,
        "reply_to": sender,
        "revision": sign(
            "profile",
            [
                sender,
                name,
                bcc,
                settings.COMMUNICATIONS_SMTP_HOST,
                settings.COMMUNICATIONS_SMTP_PORT,
                settings.COMMUNICATIONS_SMTP_USERNAME,
                settings.COMMUNICATIONS_SMTP_USE_TLS,
                settings.COMMUNICATIONS_SMTP_USE_SSL,
            ],
        ),
    }


def hidden():
    return {
        x.strip().casefold()
        for x in [
            settings.FLOW_MAIL_ALLOWED_BCC,
            *settings.COMMUNICATIONS_BCC_EMAILS.replace(";", ",").split(","),
        ]
        if x.strip()
    }


def _recipient_names(channels, stamps, targets, addresses):
    """Decorate only permitted addresses, using the channels already loaded."""
    chosen_keys = {target["key"] for target in targets}
    selected = {}
    candidates = defaultdict(dict)
    for channel in channels:
        key = f"channel:{channel.pk}"
        stamp = stamps.get(key)
        email = channel.value.strip().casefold()
        if not stamp or stamp[0].casefold() != email or stamp[2] != channel.contact_id:
            continue
        contact = channel.contact
        label = recipient_name(contact.name, contact.department)
        candidates[email][contact.pk] = label
        if key in chosen_keys:
            selected[email] = label

    names = {}
    for address in addresses:
        email = address.casefold()
        label = selected.get(email)
        # For a shared mailbox only a rule targeting a specific card can
        # disambiguate it. An unnamed selected card must also stay unnamed.
        if label is None and len(candidates[email]) == 1:
            label = next(iter(candidates[email].values()))
        if label:
            names[address] = label
    return names


def resolve(data, *, include_names=False):
    insurer, branch = number(data["insurer_ref"]), number(data["branch_ref"])
    require(data["purpose"] == "quote", "invalid_purpose")
    mapping = string(data["mapping_version"])
    result = dict(
        routing_state="blocked",
        to=[],
        cc=[],
        contacts=[],
        route_revision="",
        reason_code="mapping_invalid",
    )
    name = (
        Insurer.objects.filter(pk=insurer)
        .values_list("insurer_name", flat=True)
        .first()
    )
    office = (
        Branch.objects.filter(pk=branch).values_list("branch_name", flat=True).first()
    )
    if not name or not office or name.strip().casefold() in {"другое", "прочее"}:
        return result
    # The directory decides the winning scope and version continuity. A failed
    # validation of a winning rule must never degrade to manual addressing.
    history = defaultdict(list)
    for row in (
        Route.objects.filter(purpose="quote", payment_id=None)
        .filter(
            Q(insurer_id=insurer) | Q(insurer_id=None),
            Q(branch_id=branch) | Q(branch_id=None),
        )
        .order_by("-version", "pk")
    ):
        history[row.scope].append(row)
    winners = services.route_winners(history, None)
    if winners:
        lookup = services.suggest(purpose="quote", insurer_id=insurer, branch_id=branch)
    if winners and (
        len(winners) != 1
        or winners[0].insurer_id != insurer
        or not lookup["ready"]
        or lookup["rule_id"] != winners[0].pk
    ):
        return {**result, "reason_code": "rule_unavailable"}
    options = services.options("quote", insurer, branch)
    channels = (
        Channel.objects.filter(contact__insurer_id=insurer, kind="email")
        .select_related("contact")
        .prefetch_related("contact__branches")
    )
    excluded = hidden()
    stamps = {}
    for channel in channels:
        c = channel.contact
        if (
            channel.private
            or channel.status != "active"
            or c.private
            or c.status != "active"
        ):
            excluded.add(channel.value.strip().casefold())
        branches = {b.pk for b in c.branches.all()}
        if not serves_all(c) and (
            (branches and branch not in branches)
            or (not branches and c.branch_id and c.branch_id != branch)
        ):
            options.pop(f"channel:{channel.pk}", None)
    for key, option in options.items():
        if option["value"].casefold() not in excluded:
            stamps[key] = option["stamp"]
    if winners and any(target["key"] not in stamps for target in winners[0].targets):
        return {**result, "reason_code": "contact_unavailable"}
    roles = {"to": [], "cc": []}
    if winners:
        try:
            roles = clean_roles(lookup["to"], lookup["cc"])
        except Problem:
            return {**result, "reason_code": "invalid_route"}
    revision = sign(
        "route",
        [
            insurer,
            branch,
            name,
            office,
            mapping,
            stamps,
            roles,
            [
                [
                    rows[0].pk,
                    rows[0].version,
                    rows[0].status,
                    rows[0].targets,
                    str(rows[0].until),
                ]
                for rows in history.values()
            ],
        ],
    )
    contacts = list(dict.fromkeys(stamp[0] for stamp in stamps.values()))
    resolved = dict(
        **roles,
        routing_state="ready" if winners else "no_rule",
        contacts=contacts,
        route_revision=revision,
        reason_code="" if winners else "no_rule",
    )
    if include_names:
        resolved["recipient_names"] = _recipient_names(
            channels,
            stamps,
            winners[0].targets if winners else (),
            [*roles["to"], *roles["cc"], *contacts],
        )
    return resolved


def check_route(op):
    route = resolve(
        dict(
            purpose="quote",
            **{
                name: op[name]
                for name in ("insurer_ref", "branch_ref", "mapping_version")
            },
        )
    )
    require(route["routing_state"] != "blocked", "route_blocked", 409)
    require(op["route_revision"] == route["route_revision"], "route_changed", 409)
    roles = clean_roles(op["to"], op["cc"])
    visible = {v.casefold() for values in roles.values() for v in values}
    require(not hidden().intersection(visible), "recipient_forbidden")
    restricted = (
        Channel.objects.filter(contact__insurer_id=op["insurer_ref"], kind="email")
        .exclude(
            status="active",
            private=False,
            contact__status="active",
            contact__private=False,
        )
        .values_list("value", flat=True)
    )
    require(
        not visible.intersection(v.strip().casefold() for v in restricted),
        "recipient_forbidden",
    )
    changed = any(roles[name] != route[name] for name in roles)
    if changed and op["kind"] != "retry":
        require(op["override_reason"].strip(), "override_reason_required")
    return roles
