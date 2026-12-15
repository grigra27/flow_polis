"""Согласование записи связи с блокировкой вида заявки в ЗС."""
import logging
from uuid import uuid4

from django.db import transaction

from apps.policies.models import FlowLinkOperation
from . import flow_client

logger = logging.getLogger(__name__)


def reserve(snapshot):
    if snapshot.get("schema_version") != 2:
        return None
    # Вставка до HTTP-запроса. Запрос сверки в реестре ждёт завершения
    # транзакции по уникальному UUID, а при откате фиксирует отказ.
    operation = FlowLinkOperation.objects.create(pk=uuid4())
    flow_client.reserve_link(snapshot, operation.pk)
    return operation


def commit(operation):
    if operation is None:
        return
    operation.committed = True
    operation.save(update_fields=["committed"])

    def finish():
        try:
            flow_client.finish_link(operation.pk)
        except flow_client.FlowError:
            logger.warning("ЗС ожидает сверки операции привязки %s", operation.pk)

    transaction.on_commit(finish)
