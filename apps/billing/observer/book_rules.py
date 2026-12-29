"""Read-only addressing of previews. No envelope, dispatch or mailbox permission."""

from apps.address_book import directions, services
from apps.address_book.models import Route

MULTIPLE = "У страховщика несколько адресов. Адресат не подтверждён."


def hold(rule, reason):
    return dict(rule, ready=False, to=[], cc=[], reason=reason)


def resolve(payment, purpose, *, changed=None, direction=""):
    policy = payment.policy
    # lookup() also calls addresses.groups() for the manual task form. Use the
    # shared resolver directly to avoid recursion and creating a dispatch ticket.
    rule = services.suggest(
        purpose=purpose,
        insurer_id=policy.insurer_id,
        branch_id=policy.branch_id,
        manager_id=policy.leasing_manager_id,
        payment_id=payment.pk,
        changed=changed,
        direction=direction,
    )
    return _preview(rule, purpose)


def _preview(rule, purpose):
    if not rule["ready"]:
        return rule
    if purpose == "request":
        if len(rule["to"]) != 1:
            return hold(
                rule, "В правиле несколько получателей. Уточните один адрес запроса."
            )
        if rule["cc"]:
            return hold(
                rule,
                "В правиле есть копия. Сверьте состав вручную, копию исключать нельзя.",
            )
    return rule


def request_rules(payments):
    """Share the branch lookup within this read only, never a payment exception."""
    exceptions = set(
        Route.objects.filter(
            purpose="request", payment_id__in=payments.keys()
        ).values_list("payment_id", flat=True)
    )
    common = {}
    split_ids = directions.split_ids() if payments else set()
    for pk, payment in payments.items():
        policy = payment.policy
        direction = directions.for_policy(policy, split_ids=split_ids)
        key = (policy.insurer_id, policy.branch_id, direction)
        if pk in exceptions:
            yield pk, resolve(payment, "request", direction=direction)
        else:
            if key not in common:
                # No payment_id here. An exception added concurrently must
                # never supply another payment's recipient.
                common[key] = _preview(
                    services.suggest(
                        purpose="request",
                        insurer_id=policy.insurer_id,
                        branch_id=policy.branch_id,
                        direction=direction,
                    ),
                    "request",
                )
            yield pk, common[key]


def forward_ready(payments):
    """Use the live resolver, including manager, backup and single-payment overrides."""
    if not payments:
        return {}
    from django.db.models import Q

    rules = (
        Route.objects.filter(purpose="forward")
        .filter(Q(payment_id=None) | Q(payment_id__in=payments))
        .values_list("pk", "payment_id", "branch_id")
    )
    common, exceptions, branches = set(), set(), set()
    for pk, payment_id, branch_id in rules:
        if payment_id is None:
            common.add(pk)
            branches.add(branch_id)
        else:
            exceptions.add(payment_id)
    result, cache = {}, {}
    for pk, payment in payments.items():
        p = payment.policy
        key = (p.insurer_id, p.branch_id, p.leasing_manager_id)
        if pk in exceptions:
            result[pk] = resolve(payment, "forward")["ready"]
        elif None not in branches and p.branch_id not in branches:
            result[pk] = False
        elif key in cache:
            result[pk] = cache[key]
        else:
            rule = resolve(payment, "forward")
            result[pk] = rule["ready"]
            # Never reuse an exception added between the two queries.
            if rule["rule_id"] in common:
                cache[key] = result[pk]
    return result


def request_rule(payment, item, previous, decision, rule):
    item["book"] = rule
    if item["issues"]:
        return hold(rule, item["issues"][0])
    if not payment.policy.dfa_active:
        return hold(rule, "Договор закрыт. Сверьте актуальность взноса.")
    if previous and previous != decision:
        return hold(
            rule,
            "Ручное решение отозвано. Проверьте группу заново."
            if not previous.address
            else "Состав или данные группы изменились. Перепроверьте ручное решение.",
        )
    if item["excluded"]:
        return hold(rule, "Взнос исключён из ручного решения. Нужна сверка группы.")
    if (
        decision
        and rule["ready"]
        and decision.address.casefold() != rule["to"][0].casefold()
    ):
        return hold(
            rule, "Адрес по правилу отличается от ручного выбора. Сверьте оба адреса."
        )
    return rule
