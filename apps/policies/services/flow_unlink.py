"""Удаление одной связи полиса со сводом ЗС без изменения самого полиса."""
import logging
from uuid import uuid4

from django.db import connection, transaction

from apps.policies.flow_permissions import can_unlink
from apps.policies.models import (
    FlowPolicyLink,
    FlowPolicySource,
    FlowPolicyUnlinkEvent,
    Policy,
)
from apps.policies.services.flow_client import FlowError
from apps.policies.services.flow_link_warnings import REASON_LIMIT

logger = logging.getLogger(__name__)

TEMPLATE_KEYS = ("template", "template_policy_id", "template_policy_number")
ALREADY_GONE = (
    "Связь уже удалена или изменилась. "
    "Новая связь, если она появилась после этого, не затронута."
)


class UnlinkValidationError(FlowError):
    status = 400


class UnlinkConflict(FlowError):
    status = 409


@transaction.atomic
def unlink_policy_from_summary(*, policy_id, link_id, user, reason):
    """Удалить конкретную FlowPolicyLink и записать аудит в той же транзакции.

    Блокировка начинается с FlowPolicySource, как при оформлении и правке
    групп. Полис не блокируется и не сохраняется.
    """
    if not can_unlink(user):
        from apps.policies.flow_permissions import FlowAccessDenied

        raise FlowAccessDenied(
            "У вашей учётной записи в «Полисах» нет права удалять связи полисов со сводами ЗС."
        )
    cleaned = _reason(reason)
    preview = (
        FlowPolicyLink.objects.filter(pk=link_id, policy_id=policy_id)
        .values_list("source_id", flat=True)
        .first()
    )
    if preview is None:
        raise UnlinkConflict(ALREADY_GONE)
    try:
        source = FlowPolicySource.objects.select_for_update().get(pk=preview)
    except FlowPolicySource.DoesNotExist:
        raise UnlinkConflict(ALREADY_GONE) from None
    # Тот же порядок, что у привязки: сначала источник, затем полис.
    # Строка связи блокируется отдельно, без nullable JOIN на created_by.
    try:
        Policy.objects.select_for_update().get(pk=policy_id)
    except Policy.DoesNotExist:
        raise UnlinkConflict(ALREADY_GONE) from None
    link = _locked_link(link_id, policy_id, source.pk)
    if link is None:
        raise UnlinkConflict(ALREADY_GONE)
    policy = link.policy
    reset_groups = _clear_templates(source, policy.pk)
    event = FlowPolicyUnlinkEvent.objects.create(
        link_id=link.pk,
        policy_id=policy.pk,
        policy_number=policy.policy_number,
        summary_id=source.pk,
        dfa_number=policy.dfa_number,
        slot=link.slot,
        mode=source.mode,
        revision=link.revision,
        created_from_summary=link.created_from_summary,
        linked_at=link.created_at,
        linked_by_id=link.created_by_id,
        linked_by_username=_username(link.created_by),
        unlinked_by_id=user.pk,
        unlinked_by_username=_username(user),
        reason=cleaned,
        reset_groups=reset_groups,
    )
    link.delete()
    if not source.links.exists() and not source.groups:
        source.delete()
    logger.info(
        "Удалена связь %s полиса %s со сводом %s пользователем %s",
        link_id,
        policy_id,
        preview,
        user.pk,
    )
    return event


def _locked_link(link_id, policy_id, source_id):
    """Заблокировать только строку связи.

    PostgreSQL запрещает FOR UPDATE по nullable-стороне OUTER JOIN.
    `created_by` необязателен, поэтому связанный пользователь читается
    отдельно, а блокировка ограничивается самой связью.
    """
    queryset = FlowPolicyLink.objects.filter(
        pk=link_id, policy_id=policy_id, source_id=source_id
    )
    if connection.features.has_select_for_update_of:
        queryset = queryset.select_for_update(of=("self",))
    else:
        queryset = queryset.select_for_update()
    link = queryset.first()
    if link is None:
        return None
    link.policy
    link.created_by
    return link


def _reason(value):
    if not isinstance(value, str):
        raise UnlinkValidationError("Укажите причину удаления связи.")
    cleaned = value.strip()
    if not cleaned:
        raise UnlinkValidationError("Укажите причину удаления связи.")
    if len(cleaned) > REASON_LIMIT:
        raise UnlinkValidationError(
            f"Причина удаления связи не длиннее {REASON_LIMIT} символов."
        )
    return cleaned


def _username(user):
    if user is None:
        return ""
    return user.get_username()[:150]


def _clear_templates(source, policy_id):
    """Сбросить образец только в группах этого свода, которые на него ссылаются."""
    reset = []
    groups = []
    changed = False
    for raw in source.groups:
        group = dict(raw)
        if _same_policy(group.get("template_policy_id"), policy_id):
            reset.append(
                {
                    "first_slot": group.get("first_slot"),
                    "last_slot": group.get("last_slot"),
                    "dfa": group.get("dfa", ""),
                    "template_policy_id": group.get("template_policy_id"),
                    "template_policy_number": group.get("template_policy_number", ""),
                }
            )
            for key in [key for key in group if key.startswith("template")]:
                group.pop(key, None)
            for key in TEMPLATE_KEYS:
                group.pop(key, None)
            group["version"] = uuid4().hex
            changed = True
        groups.append(group)
    if changed:
        source.groups = groups
        source.save(update_fields=["groups"])
    return reset


def _same_policy(value, policy_id):
    try:
        return int(value) == policy_id
    except (TypeError, ValueError):
        return False
