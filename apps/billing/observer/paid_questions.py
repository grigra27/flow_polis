"""Закрытие вопросов Билли по дате оплаты, независимо от существования BillingTask."""

import logging

from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone

from apps.policies.models import PaymentSchedule
from ..models import BillyQuestionEvent as Event

logger = logging.getLogger(__name__)
_PREFIX = "Билли автоматически закрыл вопрос. Дата оплаты в графике"


def is_automatic(event):
    data = getattr(event, "decision_data", None)
    if data is not None:
        return isinstance(data, dict) and data.get("action") == "auto_paid"
    return bool(event and not event.open and event.outcome.startswith(_PREFIX))


def candidates(*, using="default"):
    events = Event.objects.using(using)
    newer = events.filter(
        payment_id=OuterRef("payment_id"), version__gt=OuterRef("version")
    )
    paid = PaymentSchedule.objects.using(using).filter(
        pk=OuterRef("payment_id"), paid_date__isnull=False
    )
    return (
        events.filter(~Exists(newer), Exists(paid), open=True)
        .order_by("payment_id")
        .values_list("payment_id", flat=True)
    )


def close_if_paid(payment_id, *, using="default"):
    """Дописываем версию. Взнос и рабочую задачу не блокируем и не изменяем."""
    events = Event.objects.using(using).filter(payment_id=payment_id)
    paid = (
        PaymentSchedule.objects.using(using)
        .filter(pk=OuterRef("payment_id"))
        .order_by()
    )
    # Дата и последняя версия читаются в одном снимке, в том числе после гонки
    # с возвратом вопроса сотрудником. У каждой версии один победитель.
    for _ in range(3):
        old = (
            events.annotate(paid_on=Subquery(paid.values("paid_date")[:1]))
            .order_by("-version")
            .first()
        )
        if not old or not old.open or old.paid_on is None:
            return False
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
            outcome=f"{_PREFIX} — {old.paid_on:%d.%m.%Y}.",
            next_step=(
                "Оплата не исключает повторную отправку. Не отправляйте письмо снова."
                if old.reason == "duplicate"
                else "Запрашивать счёт по этому взносу больше не нужно."
            ),
        )
        if (old.decision_data or {}).get("block_delivery"):
            details["decision_data"] = {"action": "auto_paid", "block_delivery": True}
        else:
            details["decision_data"] = {"action": "auto_paid"}
        current, created = events.get_or_create(
            payment_id=payment_id, version=old.version + 1, defaults=details
        )
        if created or not current.open:
            return created
    return False


def reconcile(*, using="default"):
    # Не меняем таблицу во время обхода курсора. Каждый кандидат проверяется заново.
    pending = list(candidates(using=using))
    return sum(close_if_paid(pk, using=using) for pk in pending)


def schedule_check(payment_id, *, using="default"):
    """После commit. Для массовой правки проверяются открытые вопросы с датой."""

    def check():
        try:
            if payment_id is None:
                reconcile(using=using)
            else:
                close_if_paid(payment_id, using=using)
        except Exception:
            # Не передаём в журнал текст исключения с данными вопроса.
            logger.warning(
                "Пропущено автозакрытие Билли. Проверьте close_paid_billy_questions."
            )

    try:
        transaction.on_commit(check, using=using)
    except transaction.TransactionManagementError:
        logger.warning(
            "Автозакрытие Билли недоступно при ручном управлении транзакцией."
        )
