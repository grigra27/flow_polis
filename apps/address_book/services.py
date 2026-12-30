"""Side-effect free resolution. A route never authorizes dispatch."""
from collections import defaultdict
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.utils import timezone

from apps.billing.mail_builders import (
    get_alliance_backup_manager,
    get_alliance_branch_extra_emails,
)
from apps.insurers.models import Insurer, LeasingManager
from apps.policies.models import PaymentSchedule
from . import directions
from .contact_profile import serves_all
from .models import Channel, Route, SourceRecord
from .route_continuity import history_matches, matches_target

PURPOSES = {
    "request": "Запрос счёта в СК",
    "forward": "Передача счёта в Альянс",
    "quote": "Запрос предложения в СК",
}


def branch_mail(branch_id):
    return get_alliance_branch_extra_emails(SimpleNamespace(branch_id=branch_id))


def _payment(pk, insurer_id, branch_id, manager_id):
    return PaymentSchedule.objects.filter(
        pk=pk,
        policy__insurer_id=insurer_id,
        policy__branch_id=branch_id,
        policy__leasing_manager_id=manager_id,
    )


def _payment_direction(payment):
    row = payment.values_list(
        "policy__insurer__insurer_name",
        "policy__insurer__request_split",
        "policy__insurance_type__name",
    ).first()
    if not row:
        return None
    return directions.for_type(row[2]) if directions.enabled(*row[:2]) else ""


def matches_payment(pk, insurer_id, branch_id, manager_id, *, direction=None):
    payment = _payment(pk, insurer_id, branch_id, manager_id)
    if direction is None:
        return payment.exists()
    return _payment_direction(payment) == direction


def _history_request(insurer_id, branch_id, *, saved=None):
    """Revalidate one approved branch target without approving a contact."""
    from apps.billing.contact_history import fingerprint

    if saved is not None and directions.split(insurer_id):
        return

    rule = saved or (
        Route.objects.filter(
            scope=f"request:{insurer_id}:{branch_id}:None",
        )
        .order_by("-version")
        .first()
    )
    if (
        not rule
        or rule.scope != f"request:{insurer_id}:{branch_id}:None"
        or rule.status != "active"
        or rule.purpose != "request"
        or rule.payment_id is not None
        or rule.insurer_id != insurer_id
        or rule.branch_id != branch_id
        or (rule.until and rule.until < timezone.localdate())
        or not isinstance(rule.targets, list)
        or len(rule.targets) != 1
    ):
        return
    target = rule.targets[0]
    if not isinstance(target, dict) or target.get("role") != "to":
        return
    key = target.get("key")
    if not isinstance(key, str) or not key.startswith("history:"):
        return
    pk = key.removeprefix("history:")
    if not pk.isascii() or not pk.isdigit() or len(pk) > 19 or int(pk) > 2**63 - 1:
        return
    source = SourceRecord.objects.filter(
        pk=pk, source="history", status="accepted"
    ).first()
    if not source or key != f"history:{source.pk}" or not isinstance(source.data, dict):
        return
    data = source.data
    email = data.get("email")
    branches = data.get("approved_branch_ids")
    if (
        not isinstance(email, str)
        or data.get("purpose") != "request"
        or data.get("role") != "to"
        or type(data.get("insurer_id")) is not int
        or data["insurer_id"] != insurer_id
        or not isinstance(branches, list)
        or not all(type(b) is int for b in branches)
        or branch_id not in branches
    ):
        return
    email = email.strip().casefold()
    if source.key != "history:" + fingerprint(["request", "to", email]):
        return
    available = ("review", "active")
    channels = (
        Channel.objects.select_related("contact")
        .filter(
            Q(contact__branch_id=branch_id) | Q(contact__branches__id=branch_id),
            kind="email",
            status__in=available,
            private=False,
            contact__private=False,
            contact__status__in=available,
            contact__insurer_id=insurer_id,
        )
        .distinct()
        .order_by("pk")
    )
    flags = {"Проверить актуальность или замену", "Уточнить замещение"}
    matches = [
        ch
        for ch in channels
        if ch.value.strip().casefold() == email
        and not flags.intersection(ch.contact.flags)
    ]
    evidence = [
        [ch.pk, ch.version, ch.contact_id, ch.contact.version] for ch in matches
    ]
    stamp = [email, source.pk, insurer_id, branch_id, evidence]
    approved = target.get("stamp")
    # Stopped rules keep the previous exact-version requirement for re-enabling.
    if evidence and (
        approved == stamp
        or (saved is None and history_matches(approved, stamp, matches))
    ):
        return key, stamp, approved


def options(purpose, insurer_id, branch_id, manager_id=None, *, direction=""):
    """Stable selectors, live addresses and evidence of the reviewed version."""
    result = {}
    directional = False

    def add(key, title, value, *version):
        value = value.strip()
        try:
            validate_email(value)
        except ValidationError:
            return
        result[key] = {
            "key": key,
            "title": title,
            "value": value,
            "stamp": [value, *version],
        }

    channels = Channel.objects.select_related("contact").filter(
        kind="email",
        status="active",
        private=False,
        contact__private=False,
        contact__status="active",
    )
    if purpose == "forward":
        if not branch_id:
            return {}
        for i, value in enumerate(branch_mail(branch_id)):
            add(f"branch:{i}", "Ящик филиала", value)
        # Fixed contacts are independent of the manager in an individual policy.
        for employee in LeasingManager.objects.filter(branch_id=branch_id).order_by(
            "name", "pk"
        ):
            add(
                f"fixed:{employee.pk}",
                "Сотрудник филиала · " + employee.name,
                employee.email or "",
                employee.pk,
                employee.branch_id,
            )
        backup = get_alliance_backup_manager()
        if backup:
            add(
                "backup",
                "Куратор · " + backup.name,
                backup.email or "",
                backup.pk,
                backup.branch_id,
            )
        manager = (
            LeasingManager.objects.filter(pk=manager_id).first() if manager_id else None
        )
        if manager:
            add(
                "manager",
                "Менеджер сделки · " + manager.name,
                manager.email,
                manager.pk,
                manager.branch_id,
            )
        channels = (
            channels.filter(contact__insurer=None)
            .filter(
                Q(contact__branch_id=branch_id) | Q(contact__branches__id=branch_id)
            )
            .distinct()
        )
    elif purpose in ("request", "quote") and insurer_id:
        insurer = (
            Insurer.objects.select_related("request_split")
            .filter(pk=insurer_id)
            .first()
        )
        if not insurer:
            return {}
        channels = channels.filter(contact__insurer_id=insurer_id)
        directional = purpose == "request" and directions.enabled(
            insurer.insurer_name, getattr(insurer, "request_split", None)
        )
        if directional:
            if not directions.known(direction):
                return {}
            channels = channels.prefetch_related("contact__branches")
        else:
            for field in ("email_primary", "email_secondary"):
                add(field, insurer.insurer_name, getattr(insurer, field))
        if purpose == "request" and branch_id and not directional:
            approved = _history_request(insurer_id, branch_id)
            if approved:
                key, stamp, reviewed = approved
                add(key, "По истории запросов счетов", *stamp)
                if key in result and reviewed != stamp:
                    result[key]["approved_stamp"] = reviewed
    else:
        return {}
    for ch in channels.order_by("pk"):
        c = ch.contact
        # The home office is not a declaration of service coverage.
        if directional and (
            not isinstance(c.directions, list)
            or direction not in c.directions
            or not (serves_all(c) or any(b.pk == branch_id for b in c.branches.all()))
        ):
            continue
        add(
            f"channel:{ch.pk}",
            c.name or c.department or c.organization,
            ch.value,
            ch.version,
            c.pk,
            c.insurer_id,
            c.branch_id,
            c.version,
            # A six-field client cannot silently apply a new rule on rollback.
            *([direction] if directional else []),
        )
    return result


def forward_manager_scope(branch_id, manager_id):
    return f"forward:None:{branch_id}:None:m:{manager_id}"


def backup_manager_scope(scope, branch_id, pool):
    """Only a personal rule can rely on the manager alone covering both roles."""
    manager = pool.get("manager")
    backup = pool.get("backup")
    return bool(
        manager
        and backup
        and manager["stamp"] == backup["stamp"]
        and scope == forward_manager_scope(branch_id, manager["stamp"][1])
    )


def request_inherits(rule, previous):
    """Only disabling an actual branch exception can restore insurer coverage."""
    return (
        rule.purpose == "request"
        and rule.status == "blocked"
        and rule.branch_id is not None
        and rule.insurer_id is not None
        and rule.payment_id is None
        and rule.scope
        == directions.scope(
            f"request:{rule.insurer_id}:{rule.branch_id}:None",
            directions.from_scope(rule.scope),
        )
        and previous is not None
        and previous.scope == rule.scope
        and previous.status == "active"
        and previous.insurer_id == rule.insurer_id
        and previous.branch_id == rule.branch_id
        and previous.payment_id is None
        and previous.version + 1 == rule.version
        and not (rule.until and rule.until < timezone.localdate())
        and not (previous.until and previous.until < timezone.localdate())
    )


def route_winners(history, exact):
    """Rank matching scopes. Each history[scope] is ordered by version descending.

    exact is the eligible manager scope for forwarding, otherwise None.
    """
    # Discard the whole scope, never just its deletion marker.
    latest = {
        scope: chain[0]
        for scope, chain in history.items()
        if chain and not (chain[0].status == "deleted" and chain[0].targets == [])
    }
    if not latest:
        return []

    def priority(r):
        return (
            bool(r.payment_id),
            r.scope == exact,
            bool(r.branch_id),
            bool(r.insurer_id),
        )

    top = max(map(priority, latest.values()))
    winners = [r for r in latest.values() if priority(r) == top]
    if len(winners) == 1:
        rule = winners[0]
        chain = history[rule.scope]
        if len(chain) > 1 and request_inherits(rule, chain[1]):
            common = latest.get(
                directions.scope(
                    f"request:{rule.insurer_id}:None:None",
                    directions.from_scope(rule.scope),
                )
            )
            if (
                common
                and common.insurer_id == rule.insurer_id
                and not common.branch_id
                and not common.payment_id
            ):
                return [r for r in latest.values() if priority(r) == priority(common)]
    return winners


def suggest(
    *,
    purpose,
    insurer_id=None,
    branch_id=None,
    manager_id=None,
    payment_id=None,
    changed=None,
    direction="",
):
    result = dict(to=[], cc=[], ready=False, rule_id=None, version=None)

    def stop(reason):
        return dict(result, reason=reason)

    if purpose not in PURPOSES:
        return stop("Неизвестное назначение.")
    if purpose == "forward" and not branch_id:
        return stop("Выберите филиал сделки.")
    if purpose != "forward" and not insurer_id:
        return stop("Выберите страховщика.")
    if payment_id:
        payment = _payment(payment_id, insurer_id, branch_id, manager_id)
        if purpose == "request":
            actual = _payment_direction(payment)
            if actual is None or (direction and actual != direction):
                return stop("Изменились данные сделки. Откройте взнос заново.")
            direction = actual
        elif not payment.exists():
            return stop("Изменились данные сделки. Откройте взнос заново.")
    rules = (
        Route.objects.filter(purpose=purpose)
        .filter(Q(payment_id=None) | Q(payment_id=payment_id))
        .filter(Q(branch_id=None) | Q(branch_id=branch_id))
        .filter(Q(insurer_id=None) | Q(insurer_id=insurer_id))
    )
    exact = None
    if purpose == "forward":
        # Scope is part of the lookup, before selecting the latest revision.
        eligible = ~Q(scope__contains=":m:")
        if manager_id:
            exact = forward_manager_scope(branch_id, manager_id)
            eligible |= Q(
                scope=exact, payment_id=None, branch_id=branch_id, insurer_id=None
            )
        rules = rules.filter(eligible)
    rules = list(rules.order_by("-version"))
    directional = False
    if purpose == "request":
        # Avoid an insurer query for every empty branch in a batch preview.
        directional = (
            bool(direction)
            if payment_id
            else bool((rules or direction) and directions.split(insurer_id))
        )
        if directional and not directions.known(direction):
            return stop("Уточните направление запроса по виду страхования.")
        if direction and not directional:
            return stop("Изменились данные страховщика. Проверьте правило.")
    history = defaultdict(list)
    for rule in rules:
        if directional:
            base = f"request:{insurer_id}:{rule.branch_id}:{rule.payment_id}"
            if rule.insurer_id != insurer_id or rule.scope != directions.scope(
                base, direction
            ):
                continue
        elif ":d:" in rule.scope:
            continue
        history[rule.scope].append(rule)
    if changed is not None:
        # A delayed callback must not close questions for newer revisions or
        # payments already covered by another (e.g. more specific) rule.
        chain = history.get(changed.scope)
        if not chain or chain[0].pk != changed.pk:
            return stop("Правило не применяется к этому взносу.")
        before = route_winners({**history, changed.scope: chain[1:]}, exact)
        if len(before) != 1 or before[0].scope != changed.scope:
            return stop("Изменение не затрагивает этот взнос.")
    winners = route_winners(history, exact)
    if not winners:
        return stop("Нет подтверждённого правила для этого назначения.")
    if len(winners) != 1:
        return stop("Несколько правил одинаковой точности. Уточните получателей.")
    rule = winners[0]
    result.update(rule_id=rule.pk, version=rule.version)
    if rule.status != "active":
        return stop("Правило отозвано или приостановлено.")
    if rule.until and rule.until < timezone.localdate():
        return stop("Срок правила истёк.")
    if not isinstance(rule.targets, list) or any(
        not isinstance(t, dict)
        or not isinstance(t.get("key"), str)
        or t.get("role") not in ("to", "cc")
        or not isinstance(t.get("stamp"), list)
        for t in rule.targets
    ):
        return stop("Проверьте состав получателей правила.")
    # A common rule needs a contact authorized for all branches, even when
    # resolving one specific payment. Branch permission alone cannot cover it.
    pool = options(
        purpose,
        insurer_id,
        rule.branch_id if directional else branch_id,
        manager_id,
        direction=direction,
    )
    used = {"to": {}, "cc": {}}
    output = {"to": [], "cc": []}
    for t in rule.targets:
        if t["key"].startswith("history:") and (
            rule.purpose != "request"
            or rule.insurer_id != insurer_id
            or rule.branch_id != branch_id
            or rule.payment_id is not None
            or rule.scope != f"request:{insurer_id}:{branch_id}:None"
        ):
            return stop("Адрес по истории разрешён только в правиле филиала.")
        channel = pool.get(t["key"])
        if not channel or not matches_target(t, channel):
            if t["key"].startswith("history:"):
                return stop(
                    "Адрес по истории больше не подтверждён для этого филиала. Сверьте правило."
                )
            if t["key"].startswith("channel:"):
                return stop(
                    "Контакт изменён или удалён. Проверьте получателей и сохраните правило заново."
                )
            return stop("Канал, контакт или менеджер изменился. Перепроверьте правило.")
        value = channel["value"]
        role = t["role"]
        if value.casefold() in used[role]:
            return stop("Адрес повторяется. Уточните роли получателей.")
        used[role][value.casefold()] = t["key"]
        output[role].append(value)

    # Check both saved targets before suppressing a copy, regardless of their order.
    duplicates = used["to"].keys() & used["cc"].keys()
    if duplicates:
        backup = pool.get("backup")
        address = backup["value"].casefold() if backup else None
        if not (
            purpose == "forward"
            and payment_id
            and not rule.payment_id
            and rule.scope != exact
            and backup
            and backup["stamp"][1] == manager_id
            and duplicates == {address}
            and used["cc"][address] == "backup"
            and used["to"][address] != "backup"
        ):
            return stop("Адрес повторяется. Уточните роли получателей.")
        output["cc"].remove(backup["value"])
        result["backup_in_to"] = True
    if not output["to"]:
        return stop("Не указан основной получатель.")
    if purpose == "forward" and not output["cc"] and not duplicates:
        if (
            len(rule.targets) != 1
            or rule.targets[0]["key"] != "manager"
            or not backup_manager_scope(rule.scope, branch_id, pool)
        ):
            return stop("Уточните копию куратору.")
        result["backup_in_to"] = True
    reason = (
        "Исключение для взноса"
        if rule.payment_id
        else ("Правило филиала" if rule.branch_id else "Общее правило страховщика")
    )
    if rule.scope == exact:
        reason = "Правило филиала и менеджера"
    if result.get("backup_in_to"):
        reason += " · Куратор уже в «Кому»"
    if rule.targets[0]["key"].startswith("history:"):
        reason += " · По истории запросов счетов"
    return dict(
        result, **output, ready=True, reason=reason + f" · версия {rule.version}"
    )
