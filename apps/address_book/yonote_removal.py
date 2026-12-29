"""Forget one imported person, including their entry in shared Markdown exports."""
from .models import SourceRecord
from .yonote import digest, markdown, require

MARKER = "yonote_removed"


def marker(identity):
    return "removed:" + digest(identity)


def suppressed(keys, key, data):
    return marker(data["identity"]) in keys or marker(key) in keys


def redact(raw, keys):
    # The file record intentionally contains the whole original Markdown.
    # Locate parsed rows in order, preserving all other bytes and headings.
    text = raw["text"]
    offset = 0
    pieces = []
    for row in markdown(text, "Остальные.md"):
        fragment = row["raw"]["text"]
        start = text.index(fragment, offset)
        pieces.append(text[offset:start])
        if not suppressed(keys, row["key"], row["data"]):
            pieces.append(fragment)
        offset = start + len(fragment)
    pieces.append(text[offset:])
    return dict(raw, text="".join(pieces))


def prepare_sources(sources, *, lock):
    """Return opaque markers and only the shared records requiring redaction."""
    keys = set()
    fragments = set()
    for src in sources:
        if src.source != "yonote":
            continue
        data = src.data
        identity = data.get("identity")
        require(
            isinstance(identity, str)
            and identity
            and src.key.startswith(identity + ":")
        )
        require(
            data["kind"] in ("json", "markdown")
            and data["raw_digest"] == digest(src.raw)
        )
        if data["kind"] == "markdown":
            fragments.add(src.raw["text"])
            # A name and company are weaker evidence than a stable JSON row ID.
            # Keep other people sharing that identity, including unnamed mailboxes.
            others = SourceRecord.objects.filter(
                source="yonote", data__identity=identity
            ).exclude(contact_id=src.contact_id)
            if not data.get("name") or others.exists():
                require(not others.filter(raw=src.raw).exists())
                identity = src.key
        keys.add(marker(identity))
    changes = []
    if fragments:
        files = SourceRecord.objects.filter(
            source="yonote", data__kind="file", data__file="Остальные.md"
        ).order_by("pk")
        if lock:
            files = files.select_for_update()
        for file in files:
            require(file.data["raw_digest"] == digest(file.raw))
            cleaned = redact(file.raw, keys)
            if cleaned != file.raw:
                changes.append((file, cleaned))
            require(all(fragment not in cleaned["text"] for fragment in fragments))
    return sorted(keys), changes


def apply_sources(keys, changes):
    for key in keys:
        SourceRecord.objects.get_or_create(key=key, source=MARKER, status="archived")
    for file, cleaned in changes:
        file.raw = cleaned
        file.data["raw_digest"] = digest(cleaned)
        file.save(update_fields=["raw", "data"])
