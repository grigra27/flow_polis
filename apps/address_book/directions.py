"""Insurance lines used only when addressing invoice requests."""
from apps.insurers.models import Insurer

CHOICES = [
    ("kasko", "КАСКО"),
    ("equipment", "Спецтехника и имущество"),
]
UNKNOWN = "unknown"
_LABELS = dict(CHOICES)
_TYPES = {"каско": "kasko", "спецтехника": "equipment", "имущество": "equipment"}


def enabled(name, setting):
    # New installations can load insurers after the migration.
    return setting is not None or name.strip().casefold() == "ингосстрах"


def split_ids():
    """Take one snapshot for a batch. Never cache across requests or tenants."""
    return {
        pk
        for pk, name, setting in Insurer.objects.values_list(
            "pk", "insurer_name", "request_split"
        )
        if enabled(name, setting)
    }


def split(insurer):
    if not insurer:
        return False
    if isinstance(insurer, Insurer):
        if enabled(insurer.insurer_name, None):
            return True
        insurer = insurer.pk
    if not insurer:
        return False
    row = (
        Insurer.objects.filter(pk=insurer)
        .values_list("insurer_name", "request_split")
        .first()
    )
    return bool(row and enabled(*row))


def for_policy(policy, *, split_ids=None):
    if not policy:
        return ""
    directional = (
        policy.insurer_id in split_ids
        if split_ids is not None
        else split(policy.insurer_id)
    )
    if not directional:
        return ""
    return for_type(getattr(policy.insurance_type, "name", ""))


def for_type(name):
    return _TYPES.get((name or "").strip().casefold(), UNKNOWN)


def label(code):
    return _LABELS.get(code, "Неизвестный вид страхования" if code else "Не указано")


def known(code):
    return isinstance(code, str) and code in _LABELS


def scope(base, code):
    if not code:
        return base
    if not known(code):
        raise ValueError("Неизвестное направление запроса")
    return f"{base}:d:{code}"


def from_scope(key):
    _, marker, code = key.partition(":d:")
    return code if marker and known(code) else ""
