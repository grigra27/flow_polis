"""Immutable binary store. A digest only permits deduplication, never a read."""
from collections import defaultdict
from datetime import timedelta
from pathlib import PurePath

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from .common import Problem, exact, ident, number, require, sha, string
from .models import Blob, Draft, Enclosure, Upload

FILE_LIMIT = 15 * 1024 * 1024
MIME_LIMIT = 22 * 1024 * 1024
TEMP_LIFE = timedelta(hours=24)


def metadata(upload):
    return dict(
        upload_id=str(upload.pk),
        filename=upload.filename,
        media_type=upload.media_type,
        size_bytes=upload.size_bytes,
        sha256=upload.blob_id,
    )


def upload(group, actor, file):
    from .attachments import validate_file

    ident(group)
    number(actor)
    require(not Draft.objects.filter(pk=group).exists(), "group_exists", 409)
    name = string(file.name, 255)
    require(
        PurePath(name).name == name and not set(name).intersection("/\\:"),
        "invalid_filename",
    )
    require(0 < file.size <= FILE_LIMIT, "file_limit", 413)
    data = file.read(FILE_LIMIT + 1)
    require(len(data) == file.size, "file_size", 413)
    try:
        media_type = validate_file(name, data)
    except ValueError:
        raise Problem("unsafe_file") from None
    with transaction.atomic():
        blob, _ = Blob.objects.select_for_update().get_or_create(
            sha256=sha(data), defaults={"data": data}
        )
        require(bytes(blob.data) == data, "file_changed", 409)
        item, _ = Upload.objects.get_or_create(
            group_id=group,
            actor_id=actor,
            blob=blob,
            filename=name,
            created_at__gt=timezone.now() - TEMP_LIFE,
            defaults={"media_type": media_type, "size_bytes": len(data)},
        )
        return metadata(item)


def load_files(draft, op, parent=None, *, checked_templates=None, checked_uploads=None):
    from .attachments import validate_xlsx_ids

    objects = {i["request_id"]: i["summary_id"] for i in op["items"]}
    files = op["files"]
    if parent and not files:
        files = [
            {key: f[key] for key in ("upload_id", "role", "request_refs")}
            for f in parent.preview["files"]
        ]
    require(isinstance(files, list) and len(files) <= 6 + len(objects), "file_count")
    result, uploads, data = [], [], []
    total = pdf_count = extra_count = 0
    sheets = set()
    for field in files:
        exact(field, "upload_id role request_refs")
        key = ident(field["upload_id"])
        # Reuse a locked upload only within this actor's single draft. A retry
        # must check the original relationship even for an identical digest.
        cache = checked_uploads if not parent else None
        item = cache.get(key) if cache is not None else None
        if item is None:
            query = (
                Upload.objects.select_for_update(of=("self",))
                .select_related("blob")
                .filter(pk=key)
            )
            if parent and parent.enclosures.filter(upload_id=key).exists():
                item = query.first()
            else:
                item = query.filter(
                    group_id=draft.pk,
                    actor_id=draft.actor_id,
                    created_at__gt=timezone.now() - TEMP_LIFE,
                ).first()
            if cache is not None and item is not None:
                if (
                    sum(v.size_bytes for v in cache.values()) + item.size_bytes
                    <= FILE_LIMIT
                ):
                    cache[key] = item
        require(item is not None, "file_unavailable", 404)
        require(item.pk not in uploads, "duplicate_file")
        total += item.size_bytes
        require(total <= FILE_LIMIT, "attachment_limit", 413)
        role, refs = field["role"], field["request_refs"]
        require(
            isinstance(refs, list)
            and refs
            and all(number(r) in objects for r in refs)
            and len(set(refs)) == len(refs),
            "invalid_file_refs",
        )
        content = bytes(item.blob.data)
        require(
            sha(content) == item.blob_id and item.size_bytes == len(content),
            "file_changed",
            409,
        )
        if role == "pdf":
            require(
                item.filename.lower().endswith(".pdf") and set(refs) == objects.keys(),
                "pdf_required",
            )
            pdf_count += 1
        elif role == "xlsx":
            require(
                item.filename.lower().endswith(".xlsx")
                and len(refs) == 1
                and refs[0] not in sheets,
                "xlsx_required",
            )
            try:
                binding = (item.blob_id, refs[0], objects[refs[0]])
                if checked_templates is None or binding not in checked_templates:
                    validate_xlsx_ids(content, refs[0], objects[refs[0]])
                    if checked_templates is not None:
                        checked_templates.add(binding)
            except ValueError:
                raise Problem("invalid_xlsx_ids") from None
            sheets.add(refs[0])
        else:
            require(role == "extra", "unknown_file_role")
            extra_count += 1
        result.append({**metadata(item), **field})
        uploads.append(item.pk)
        data.append((item.filename, content))
    if not (parent and parent.purpose == "reminder" or op["kind"] == "reminder"):
        require(pdf_count == 1 and sheets == objects.keys(), "incomplete_documents")
    else:
        require(not pdf_count and not sheets, "reminder_documents")
    require(extra_count <= 5, "extra_file_limit")
    if parent:

        def compare(descriptors):
            return [
                {k: v for k, v in f.items() if k != "upload_id"} for f in descriptors
            ]

        require(
            compare(result) == compare(parent.preview["files"]), "retry_changed", 409
        )
    return result, uploads, data


def verify_group(operations):
    """Check each attachment grant and each distinct stored file before enqueue."""
    references = defaultdict(dict)
    for link in (
        Enclosure.objects.filter(operation__in=operations)
        .select_related("upload")
        .order_by("upload_id")
        .select_for_update(of=("self", "upload"))
    ):
        references[link.operation_id][str(link.upload_id)] = metadata(link.upload)
    blobs = {}
    for op in operations:
        for manifest in op.preview["files"]:
            entry = references[op.pk].pop(manifest["upload_id"], None)
            if not entry or any(manifest.get(k) != v for k, v in entry.items()):
                raise Problem("file_changed", 409, operation_id=str(op.operation_id))
            size, _ = blobs.setdefault(
                entry["sha256"], (entry["size_bytes"], str(op.operation_id))
            )
            require(size == entry["size_bytes"], "file_changed", 409)
        require(not references[op.pk], "file_changed", 409)
    # Stream, never load an entire group's bytea payload into a web process.
    for row in Blob.objects.filter(pk__in=blobs).iterator(chunk_size=1):
        size, operation_id = blobs.pop(row.pk)
        if len(row.data) != size or sha(row.data) != row.pk:
            raise Problem("file_changed", 409, operation_id=operation_id)
    require(not blobs, "file_changed", 409)


def frozen_files(operation):
    uploads = {
        str(link.upload_id): link.upload
        for link in operation.enclosures.select_related("upload", "upload__blob")
    }
    files = operation.preview["files"]
    require(len(files) == len(uploads), "file_changed", 409)
    result = []
    for manifest in files:
        item = uploads.get(manifest["upload_id"])
        require(
            item is not None
            and all(manifest.get(k) == v for k, v in metadata(item).items()),
            "file_changed",
            409,
        )
        data = bytes(item.blob.data)
        require(
            sha(data) == manifest["sha256"] and len(data) == manifest["size_bytes"],
            "file_changed",
            409,
        )
        result.append((item.filename, data))
    return result


def download(upload_id, operation_id):
    relation = (
        Enclosure.objects.filter(
            upload_id=upload_id, operation__operation_id=ident(operation_id)
        )
        .filter(
            Q(operation__draft__confirmed_at__isnull=False)
            | Q(
                operation__state="draft",
                operation__draft__cancelled_at__isnull=True,
                operation__draft__expires_at__gt=timezone.now(),
            )
        )
        .select_related("operation", "upload", "upload__blob")
        .first()
    )
    require(relation is not None, "not_found", 404)
    operation, item = relation.operation, relation.upload
    manifest = next(
        (f for f in operation.preview["files"] if f["upload_id"] == str(upload_id)),
        None,
    )
    data = bytes(item.blob.data)
    require(
        manifest
        and sha(data) == manifest["sha256"]
        and len(data) == manifest["size_bytes"]
        and all(manifest.get(k) == v for k, v in metadata(item).items()),
        "file_changed",
        409,
    )
    return item, data


def purge(now):
    # Never delete confirmed data, even after a close. Blobs can be shared
    # between unrelated operations; each reference has its own access check.
    old = now - TEMP_LIFE
    # Do not revisit every historic draft, or lock all the confirmed uploads
    # once a minute. Lock matching groups before checking their references.
    expired_links = Enclosure.objects.filter(
        operation__draft_id=OuterRef("pk"), upload__created_at__lte=old
    )
    temporary = Draft.objects.filter(
        Exists(expired_links), confirmed_at=None, expires_at__lte=now
    )
    with transaction.atomic():
        groups = list(
            temporary.select_for_update().order_by("pk").values_list("pk", flat=True)
        )
        Enclosure.objects.filter(
            operation__draft_id__in=groups, upload__created_at__lte=old
        ).delete()
        links = Enclosure.objects.filter(upload_id=OuterRef("pk"))
        rows = (
            Upload.objects.filter(~Exists(links), created_at__lte=old)
            .select_for_update()
            .order_by("pk")
        )
        candidates = list(rows.values_list("pk", "blob_id"))
        if not candidates:
            return
        # A concurrent draft may have just released the upload lock. Re-read
        # the relationship before deleting, then lock only potential orphans.
        Upload.objects.filter(
            ~Exists(links), pk__in=[pk for pk, _ in candidates]
        ).delete()
        hashes = {digest for _, digest in candidates}
        list(
            Blob.objects.filter(pk__in=hashes)
            .select_for_update()
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        active = Upload.objects.filter(blob_id=OuterRef("pk"))
        Blob.objects.filter(~Exists(active), pk__in=hashes).delete()
