"""Shared, query-free interpretation of address book fields."""
import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_email


ALLIANCE = "Альянс Лизинг"
NO_INSURER = "Без страховщика"


def recipient_name(name: str, department: str) -> str:
    """Use the contact or team name, never the insurer as a person's name."""
    return name.strip() or department.strip()


def job_text(contact) -> str:
    """Present imported fields together without changing their original values."""
    if contact is None:
        return ""
    parts = {}
    for raw in (contact.position, contact.department, *contact.roles):
        value = " ".join(raw.split())
        key = value.casefold()
        if not value or key in parts:
            continue
        parts[key] = value
    # The same department or function can already be part of a longer title.
    return " · ".join(
        parts[value]
        for value in parts
        if not any(
            value != other
            and re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", other)
            for other in parts
        )
    )


def serves_all(contact) -> bool:
    return bool(
        contact and any(t.strip().casefold() == "all" for t in contact.territories)
    )


def is_alliance(contact, channels) -> bool:
    """Never infer an organization from a restricted or retired address."""
    if contact:
        if contact.insurer_id:
            return False
        organization = " ".join(contact.organization.split()).casefold()
        if organization in (ALLIANCE.casefold(), "alliance leasing"):
            return True
        if organization == NO_INSURER.casefold():
            return False
    return any(
        not ch.private
        and ch.status in ("active", "flow")
        and ch.kind == "email"
        and re.fullmatch(
            r"[^@\s,;<>]+@alliance-leasing\.ru", ch.value.strip().casefold()
        )
        for ch in channels
    )


def normalize_comment(value):
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def comment_text(contact):
    """Merge legacy topics and the note for display only, preserving paragraphs."""
    topics = normalize_comment(contact.topics)
    note = normalize_comment(contact.note)
    if not topics:
        return note
    if not note:
        return topics

    # Preserve the note as a whole, including any intentional blank lines.
    existing = {line.strip().casefold() for line in note.splitlines()}
    missing = [
        line
        for line in topics.splitlines()
        if not line.strip() or line.strip().casefold() not in existing
    ]
    return "\n".join([*missing, note]).strip()


def visibility_note(contact, channels):
    if not contact.private and not any(ch.private for ch in channels):
        return ""
    flags = set(contact.flags)
    if contact.source == "yonote":
        for extra in contact.sources.filter(
            source="yonote", batch=contact.batch
        ).values_list("flags", flat=True):
            flags.update(extra)
    for channel in channels:
        if not channel.private:
            continue
        channel.visibility_note = "Доступ к этому способу связи ограничен отдельно."
        if channel.source == "manual":
            channel.visibility_note = (
                "Для этого способа связи вручную ограничен доступ."
            )
        elif channel.source == "yonote":
            if (
                channel.kind == "email"
                and "Проверить почту" in flags
                and not valid_channel(channel)
            ):
                channel.visibility_note = (
                    "При импорте не удалось проверить формат адреса."
                )
            elif (
                channel.kind == "phone" and "Разобрать телефон или добавочный" in flags
            ):
                channel.visibility_note = (
                    "При импорте отмечена необходимость сверить номер и добавочный."
                )
    if not contact.private:
        return ""
    explanations = {
        "Проверить актуальность или замену": "Уточните, работает ли здесь сотрудник.",
        "Конфликт организаций": "В источниках разные организации.",
        "Расхождение или ошибка mailto": "Адрес в ссылке отличается от указанного в тексте.",
        "Проверить личные данные": "Проверьте, нет ли в записи личных сведений или ограничений на передачу данных.",
        "Уточнить договор по пометке раздела": "Уточните договор по пометке в источнике.",
    }
    reasons = [
        description for flag, description in explanations.items() if flag in flags
    ]
    if reasons:
        return " ".join(reasons)
    if contact.source == "manual":
        return "В карточке вручную ограничен доступ."
    return "В карточке ограничен доступ. Причина не указана."


def valid_channel(ch):
    if ch.kind == "email" and not ch.extension:
        try:
            validate_email(ch.value)
            return True
        except ValidationError:
            return False
    return False
