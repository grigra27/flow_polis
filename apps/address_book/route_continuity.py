"""Prove that a saved recipient survived every intervening contact edit."""
from django.forms.models import model_to_dict

from .models import Channel, SourceRecord


def _revision(snapshot, channel, identity, branches, *, history):
    """Return only versions and verification states for an unchanged recipient."""
    if not isinstance(snapshot, dict) or snapshot.get("branches") != branches:
        return
    card = snapshot.get("contact")
    channels = snapshot.get("channels")
    if not isinstance(card, dict) or not isinstance(channels, list):
        return
    if any(k not in card or card[k] != v for k, v in identity.items()):
        return
    matches = [
        row for row in channels if isinstance(row, dict) and row.get("pk") == channel.pk
    ]
    if len(matches) != 1:
        return
    mail = matches[0]
    if (
        mail.get("kind") != "email"
        or mail.get("private") is not False
        or mail.get("extension") != channel.extension
        or not isinstance(mail.get("value"), str)
        or mail["value"].strip().casefold() != channel.value.strip().casefold()
    ):
        return
    for row in (mail, card):
        if type(row.get("version")) is not int or row["version"] < 1:
            return
        if row.get("status") != "active" and not (
            history and row.get("status") == "review"
        ):
            return
    return (mail["version"], card["version"]), (mail["status"], card["status"])


def _continuous(channel, versions, *, history, directional=False):
    # A matching final address alone cannot prove it was never hidden or replaced.
    contact = channel.contact
    current = (channel.version, contact.version)
    if not all(type(v) is int and 0 < v <= now for v, now in zip(versions, current)):
        return False
    if versions == current:
        return True
    # The editor merges note and topics in the comment field. Retain all
    # identity, responsibility, visibility and ownership fields, including flags.
    identity = model_to_dict(
        contact,
        exclude=["branches", "note", "topics", "status", "version", "verified_at"],
    )
    if not directional:
        # Earlier snapshots lack this field. It has no routing meaning for
        # proposals, forwarding or unsplit requests.
        identity.pop("directions", None)
    branches = sorted(contact.branches.values_list("pk", flat=True))
    expected = current, (channel.status, contact.status)
    changes = (
        SourceRecord.objects.filter(
            contact_id=contact.pk,
            source="audit",
            status="accepted",
            data__action__in=["Изменение", "Подтверждение контакта"],
        )
        .order_by("-pk")
        .values_list("raw", flat=True)
    )
    for change in changes:
        if not isinstance(change, dict):
            return False
        before, after = (
            _revision(change.get(key), channel, identity, branches, history=history)
            for key in ("before", "after")
        )
        if not before or after != expected:
            return False
        old_versions, old_states = before
        new_versions, new_states = after
        for old, new, status, updated, minimum in zip(
            old_versions, new_versions, old_states, new_states, versions
        ):
            if old < minimum or new - old not in (0, 1):
                return False
            if status != updated and (old == new or status != "review"):
                return False
        if old_versions == versions:
            return True
        expected = before
    return False


def history_matches(saved, stamp, channels):
    if (
        not isinstance(saved, list)
        or len(saved) != 5
        or saved[:4] != stamp[:4]
        or not isinstance(saved[4], list)
        or len(saved[4]) != len(channels)
    ):
        return False
    for row, ch in zip(saved[4], channels):
        if (
            not isinstance(row, list)
            or len(row) != 4
            or not all(type(v) is int for v in row)
            or row[0] != ch.pk
            or row[2] != ch.contact_id
            or not _continuous(ch, (row[1], row[3]), history=True)
        ):
            return False
    return True


def matches_target(target, option):
    """Only compare saved rules here. Editors still sign the full live stamp."""
    saved = target.get("stamp")
    live = option["stamp"]
    if saved == live:
        return True
    if target["key"].startswith("history:"):
        return isinstance(saved, list) and saved == option.get("approved_stamp")
    if (
        not target["key"].startswith("channel:")
        or not isinstance(saved, list)
        or len(saved) not in (6, 7)
        or saved[6:] != live[6:]
        or saved[0] != live[0]
        or saved[2:5] != live[2:5]
    ):
        return False
    ch = (
        Channel.objects.select_related("contact")
        .filter(
            pk=option["key"].removeprefix("channel:"),
            kind="email",
            status="active",
            private=False,
            version=live[1],
            contact_id=live[2],
            contact__status="active",
            contact__private=False,
            contact__insurer_id=live[3],
            contact__branch_id=live[4],
            contact__version=live[5],
        )
        .first()
    )
    return bool(
        ch
        and ch.value.strip() == live[0]
        and _continuous(
            ch, (saved[1], saved[5]), history=False, directional=len(saved) == 7
        )
    )
