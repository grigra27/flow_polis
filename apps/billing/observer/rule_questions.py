"""После сохранения правила Билли перепроверяет только вопрос о его получателях."""

import logging
from collections import defaultdict

from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.address_book import directions
from apps.address_book.models import Route
from apps.policies.models import PaymentSchedule
from ..models import BillyQuestionEvent as Event
from . import addresses, book_rules
from .service import observe_month

logger = logging.getLogger(__name__)
_PREFIX = "Билли автоматически закрыл вопрос. Проверено правило"
_ACTIONS = {"request": "запроса счёта в СК", "forward": "передачи счёта в Альянс"}


def is_automatic(event):
    data = getattr(event, "decision_data", None)
    if data is not None:
        return isinstance(data, dict) and data.get("action") == "auto_rule"
    return bool(event and not event.open and event.outcome.startswith(_PREFIX))


def _eligible(month, purpose):
    if purpose == "request":
        # Тот же предварительный расчёт, что у сотрудника. Учитывает исключения
        # и конфликты с ручным решением, не читает содержимое писем.
        return {
            item["pk"]
            for group in addresses.groups(month, None)
            for item in group["items"]
            if item["rule"]["ready"]
        }
    # Обычная выборка списка. Без деталей письма и личной сверки.
    _, rows = observe_month(month)
    return {
        row.payment.pk
        for row in rows
        if row.proposal
        and row.source_available
        and row.state in {"pending", "requested"}
        and not row.forwards
    }


def _record(old, purpose):
    details = dict(
        period_code=old.period_code,
        reason=old.reason,
        title=old.title,
        owner_id=old.owner_id,
        owner_name=old.owner_name,
        since=old.since,
        private=old.private,
        result="",
        checked_at=timezone.now(),
        open=False,
        outcome=f"{_PREFIX} {_ACTIONS[purpose]}.",
        next_step="Получатели определены. Остальные проверки взноса сохраняются.",
    )
    if hasattr(Event, "decision_data"):
        from .decisions import carry

        details["decision_data"] = dict(carry(old), action="auto_rule")
    # Не перезаписываем результат пользователя или параллельное закрытие.
    _, created = Event.objects.get_or_create(
        payment_id=old.payment_id, version=old.version + 1, defaults=details
    )
    return created


def close_for_route(route_id):
    rule = Route.objects.filter(
        pk=route_id, status__in=("active", "blocked", "deleted"), purpose__in=_ACTIONS
    ).first()
    if not rule:
        return 0
    newer = Event.objects.filter(
        payment_id=OuterRef("payment_id"), version__gt=OuterRef("version")
    )
    current = Event.objects.filter(
        ~Exists(newer), open=True, reason=f"{rule.purpose}_rule"
    ).defer("result", "outcome", "next_step")
    payments = PaymentSchedule.objects.filter(
        pk__in=current.values("payment_id"),
        paid_date__isnull=True,
        alliance_paid=False,
        policy__policy_active=True,
        policy__dfa_active=True,
    )
    if rule.payment_id:
        payments = payments.filter(pk=rule.payment_id)
    if rule.branch_id:
        payments = payments.filter(policy__branch_id=rule.branch_id)
    if rule.insurer_id:
        payments = payments.filter(policy__insurer_id=rule.insurer_id)
    direction = directions.from_scope(rule.scope) if rule.purpose == "request" else ""
    months = defaultdict(set)
    for pk, due, kind in payments.order_by().values_list(
        "pk", "due_date", "policy__insurance_type__name"
    ):
        if not direction or directions.for_type(kind) == direction:
            months[due.replace(day=1)].add(pk)
    closed = 0
    for month, ids in months.items():
        ready = ids & _eligible(month, rule.purpose)
        for old in current.filter(payment_id__in=ready):
            payment = (
                payments.select_related("policy")
                .only(
                    "due_date",
                    "policy__branch_id",
                    "policy__insurance_type_id",
                    "policy__insurer_id",
                    "policy__leasing_manager_id",
                )
                .filter(pk=old.payment_id)
                .order_by("pk")
                .first()
            )
            if not payment or payment.due_date.replace(day=1) != month:
                continue
            # Иное правило может быть точнее — для одного взноса или менеджера.
            if rule.status == "active":
                match = book_rules.resolve(payment, rule.purpose)
                if match["rule_id"] != route_id:
                    continue
            else:
                match = book_rules.resolve(payment, rule.purpose, changed=rule)
            expected = {}
            if direction:
                expected.update(
                    policy_id=payment.policy_id,
                    policy__insurance_type_id=payment.policy.insurance_type_id,
                )
            if (
                match["ready"]
                and payments.filter(
                    pk=old.payment_id, due_date=payment.due_date, **expected
                ).exists()
            ):
                closed += _record(old, rule.purpose)
    return closed


def schedule_check(route_id, *, using):
    # Резолвер адресной книги работает только в основной базе.
    if using != DEFAULT_DB_ALIAS:
        return

    def check():
        try:
            close_for_route(route_id)
        except Exception:
            logger.warning(
                "Не удалось перепроверить вопрос Билли после изменения правила."
            )

    try:
        transaction.on_commit(check, using=using)
    except transaction.TransactionManagementError:
        logger.warning(
            "Проверка правила Билли отложена при ручном управлении транзакцией."
        )
