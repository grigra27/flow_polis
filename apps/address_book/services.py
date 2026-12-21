"""Side-effect free resolution. A route never authorizes dispatch."""
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.utils import timezone

from apps.billing.mail_builders import get_alliance_branch_extra_emails
from apps.insurers.models import Insurer, LeasingManager
from apps.policies.models import PaymentSchedule
from .models import Channel, Route

PURPOSES = {
    "request": "Запрос счёта",
    "forward": "Передача в лизинг",
    "quote": "Запрос предложения",
}


def branch_mail(branch_id):
    return get_alliance_branch_extra_emails(SimpleNamespace(branch_id=branch_id))


def matches_payment(pk, insurer_id, branch_id, manager_id):
    return PaymentSchedule.objects.filter(
        pk=pk,
        policy__insurer_id=insurer_id,
        policy__branch_id=branch_id,
        policy__leasing_manager_id=manager_id,
    ).exists()


def options(purpose, insurer_id, branch_id, manager_id=None):
    """Stable selectors, live addresses and evidence of the reviewed version."""
    result = {}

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
        insurer = Insurer.objects.filter(pk=insurer_id).first()
        if not insurer:
            return {}
        for field in ("email_primary", "email_secondary"):
            add(field, insurer.insurer_name, getattr(insurer, field))
        channels = channels.filter(contact__insurer_id=insurer_id)
    else:
        return {}
    for ch in channels.order_by("pk"):
        c = ch.contact
        add(
            f"channel:{ch.pk}",
            c.name or c.department or c.organization,
            ch.value,
            ch.version,
            c.pk,
            c.insurer_id,
            c.branch_id,
            c.version,
        )
    return result


def suggest(
    *, purpose, insurer_id=None, branch_id=None, manager_id=None, payment_id=None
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
    if payment_id and not matches_payment(
        payment_id, insurer_id, branch_id, manager_id
    ):
        return stop("Изменились данные сделки. Откройте взнос заново.")
    rules = (
        Route.objects.filter(purpose=purpose)
        .filter(Q(payment_id=None) | Q(payment_id=payment_id))
        .filter(Q(branch_id=None) | Q(branch_id=branch_id))
        .filter(Q(insurer_id=None) | Q(insurer_id=insurer_id))
    )
    latest = {}
    for rule in rules.order_by("-version"):
        latest.setdefault(rule.scope, rule)
    if not latest:
        return stop("Нет подтверждённого правила для этого назначения.")

    def priority(r):
        return (bool(r.payment_id), bool(r.branch_id), bool(r.insurer_id))

    top = max(map(priority, latest.values()))
    winners = [r for r in latest.values() if priority(r) == top]
    if len(winners) != 1:
        return stop("Несколько правил одинаковой точности. Уточните получателей.")
    rule = winners[0]
    result.update(rule_id=rule.pk, version=rule.version)
    if rule.status != "active":
        return stop("Правило отозвано или приостановлено.")
    if rule.until and rule.until < timezone.localdate():
        return stop("Срок правила истёк.")
    pool = options(purpose, insurer_id, branch_id, manager_id)
    used = set()
    output = {"to": [], "cc": []}
    for t in rule.targets:
        channel = pool.get(t["key"])
        if not channel or channel["stamp"] != t["stamp"]:
            if t["key"].startswith("channel:"):
                return stop(
                    "Контакт изменён или удалён. Проверьте получателей и сохраните правило заново."
                )
            return stop("Канал, контакт или менеджер изменился. Перепроверьте правило.")
        value = channel["value"]
        if value.casefold() in used:
            return stop("Адрес повторяется. Уточните роли получателей.")
        used.add(value.casefold())
        output[t["role"]].append(value)
    if not output["to"]:
        return stop("Не указан основной получатель.")
    if purpose == "forward" and not output["cc"]:
        return stop("Уточните копию куратору.")
    reason = (
        "Исключение для взноса"
        if rule.payment_id
        else ("Правило филиала" if rule.branch_id else "Общее правило страховщика")
    )
    return dict(
        result, **output, ready=True, reason=reason + f" · версия {rule.version}"
    )
