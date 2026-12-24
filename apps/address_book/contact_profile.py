"""Shared, query-free interpretation of address book fields."""
import re


ALLIANCE = "Альянс Лизинг"
NO_INSURER = "Без страховщика"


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
        and ch.status != "archived"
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
