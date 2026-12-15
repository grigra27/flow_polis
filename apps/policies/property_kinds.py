"""Вид имущества, независимый от вида страхования."""
import re

from django.db import models
from django.db.models.functions import Trim

ALLIANCE_INN = "7825496985"
PROPERTY_INSURANCE = "Имущество"
DFA_MARKER = re.compile(r"(?:^|\s+)изъятое\s*$", re.IGNORECASE)


class PropertyKind(models.TextChoices):
    ORDINARY = "ordinary", "Обычное"
    SEIZED = "seized", "Изъятое"
    PLEDGED = "pledged", "Залоговое"
    UNKNOWN = "unknown", "Не определено"


def compatible(policy_kind, summary_kind):
    if summary_kind == PropertyKind.ORDINARY:
        return policy_kind in (PropertyKind.ORDINARY, PropertyKind.UNKNOWN)
    return policy_kind == summary_kind == PropertyKind.SEIZED


def summary_kind(snapshot):
    # Отсутствующее поле допустимо только в контракте v1, где ЗС не выдавал
    # изъятые и залоговые своды.
    if snapshot.get("schema_version") == 2:
        return snapshot.get("property_kind")
    return snapshot.get("property_kind", PropertyKind.ORDINARY)


def incompatible_message(kind):
    if kind == PropertyKind.SEIZED:
        return (
            "Для данного свода доступны только полисы с подтверждённым видом «Изъятое»."
        )
    return "Вид имущества полиса не совместим с выбранным сводом ЗС."


def seized_defaults():
    from apps.clients.models import Client
    from apps.insurers.models import InsuranceType

    clients = list(
        Client.objects.annotate(normal_inn=Trim("client_inn"))
        .filter(normal_inn=ALLIANCE_INN)
        .values_list("pk", flat=True)[:2]
    )
    insurance = InsuranceType.objects.filter(
        name=PROPERTY_INSURANCE, is_osago=False
    ).first()
    if len(clients) != 1 or insurance is None:
        return {}
    return {
        "client": clients[0],
        "policyholder": clients[0],
        "insurance_type": insurance.pk,
    }


def original_dfa(number):
    return DFA_MARKER.sub("", number or "").strip()
