"""Atomic, versioned InsFlow preview and confirmation. SMTP never runs in a web request."""
from datetime import timedelta
from functools import partial
import secrets
import re

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction, IntegrityError
from django.utils import timezone

from apps.communications.models import MailAccount, OutboundEmail
from . import access, history, files, routing
from .common import Problem, digest, exact, ident, number, require, sha, sign
from .models import Draft, Enclosure, Event, Item, Operation

SIGNATURE = "Заранее благодарим.\nС Уважением,\nОН-ЛАЙН брокер"
PREVIEW_LIFE = timedelta(minutes=30)
START_LIMIT = timedelta(minutes=10)


def body_text(body, operation_id):
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    body = re.sub(r"(?im)^Код запроса: ZS-[a-f0-9-]{36}\s*$", "", body).strip()
    if not re.search(r"(?i)с\s+уважением\b", body):
        body = f"{body}\n\n{SIGNATURE}"
    return f"{body}\n\nКод запроса: ZS-{operation_id}"


def wire(
    draft, preview, message_id, attachments, *, checked_types=None, checked_parts=None
):
    from .transport import build_message

    try:
        raw = build_message(
            sender=draft.profile["sender"],
            sender_name=draft.profile["sender_name"],
            reply_to=draft.profile["reply_to"],
            to=preview["to"],
            cc=preview["cc"],
            subject=preview["subject"],
            body=preview["body"],
            message_id=message_id,
            date=draft.created_at,
            files=attachments,
            checked_types=checked_types,
            checked_parts=checked_parts,
        )
    except ValueError as exc:
        if "limit" in str(exc) or "size" in str(exc) or "large" in str(exc):
            raise Problem("mime_limit", 413) from None
        raise Problem("invalid_message") from None
    require(len(raw) <= files.MIME_LIMIT, "mime_limit", 413)
    return raw


def sealing(draft, operations):
    return sign(
        "preview",
        [
            str(draft.pk),
            draft.source,
            draft.actor_id,
            draft.revision,
            draft.digest,
            draft.mode,
            draft.profile,
            draft.totals,
            draft.created_at.isoformat(),
            draft.expires_at.isoformat(),
            [
                [
                    str(op.operation_id),
                    op.insurer_ref,
                    op.kind,
                    op.purpose,
                    op.previous_id,
                    op.inputs,
                    op.preview,
                    op.message_id,
                    op.wire_hash,
                ]
                for op in operations
            ],
        ],
    )


def ordered(draft):
    return draft.operations.order_by("pk")


def preview(draft):
    return dict(
        group_id=str(draft.pk),
        revision=draft.revision,
        preview_token=draft.seal,
        expires_at=draft.expires_at.isoformat(),
        sender=draft.profile["sender"],
        sender_name=draft.profile["sender_name"],
        reply_to=draft.profile["reply_to"],
        totals=draft.totals,
        operations=[dict(o.preview, state=o.state) for o in ordered(draft)],
    )


def status(op):
    return dict(
        operation_id=str(op.operation_id),
        state=op.state,
        change_seq=op.change_seq,
        changed_at=op.changed_at.isoformat(),
        message_id=op.message_id,
        reason_code=op.reason_code,
        recipients=op.recipients,
        copy_status=op.copy_status,
    )


def record(op, state, reason="", **facts):
    op.state, op.reason_code = state, reason
    op.change_seq += 1
    op.changed_at = timezone.now()
    # Never rewrite a frozen preview, envelope or publication timestamp from a
    # stale worker instance during a state transition.
    op.save(
        update_fields=[
            "state",
            "reason_code",
            "change_seq",
            "changed_at",
            "checked_at",
            "copy_status",
            "recipients",
        ]
    )
    Event.objects.create(
        operation=op,
        change_seq=op.change_seq,
        state=state,
        facts={"reason_code": reason, **facts},
    )
    if op.anchor_id:
        # Old admin and send services may never read or send an envelope here.
        old = {
            "accepted": "sent",
            "partial": "sent",
            "expired": "cancelled",
            "unknown": "sending",
        }.get(state, state)
        fields = {"status": old}
        if old in ("queued", "sent", "failed"):
            fields[old + "_at"] = op.changed_at
        elif old == "sending" and state != "unknown":
            fields["sending_started_at"] = op.changed_at
        OutboundEmail.objects.filter(
            pk=op.anchor_id, kind=OutboundEmail.KIND_INSFLOW_QUOTE
        ).update(**fields)


class _GroupChecks:
    """One transaction only. At most one message's worth of shared bytes.

    Every operation still checks its own ACL, file references and byte hashes.
    Confirm creates a fresh set of checks. Workers always recheck independently.
    """

    def __init__(self):
        self.routes = {}
        self.templates = set()
        self.types = {}
        self.uploads = {}
        self.parts = {}

    def route(self, op):
        key = digest(
            [
                op[field]
                for field in (
                    "insurer_ref",
                    "branch_ref",
                    "mapping_version",
                    "route_revision",
                    "kind",
                    "to",
                    "cc",
                    "override_reason",
                )
            ]
        )
        if key not in self.routes:
            self.routes[key] = routing.check_route(op)
        return self.routes[key]


def _make_operation(draft, op, shares, checks):
    roles = checks.route(op)
    previous = history.previous(op)
    retry = previous if op["kind"] == "retry" else None
    purpose = retry.purpose if retry else op["kind"]
    descriptors, upload_ids, files_data = files.load_files(
        draft,
        op,
        retry,
        checked_templates=checks.templates,
        checked_uploads=checks.uploads,
    )
    for value in roles["to"] + roles["cc"]:
        companies = shares.setdefault(value.casefold(), [])
        for other in companies:
            if other["insurer_ref"] != op["insurer_ref"]:
                require(
                    op["override_reason"].strip() and other["override_reason"].strip(),
                    "cross_insurer_recipient",
                )
        companies.append(op)
    message_id = f'<zs.{op["operation_id"]}@{draft.profile["sender"].rsplit("@",1)[1]}>'
    visible = {
        **op,
        **roles,
        "files": descriptors,
        "message_id": message_id,
        "body": body_text(
            retry.inputs["body"] if retry else op["body"], op["operation_id"]
        ),
        "bcc_count": int(
            not retry or retry.copy_status not in ("accepted", "excluded")
        ),
    }
    raw = wire(
        draft,
        visible,
        message_id,
        files_data,
        checked_types=checks.types,
        checked_parts=checks.parts,
    )
    visible["mime_size_bytes"] = len(raw)
    operation = Operation(
        draft=draft,
        operation_id=op["operation_id"],
        kind=op["kind"],
        purpose=purpose,
        insurer_ref=op["insurer_ref"],
        previous=previous,
        inputs=op,
        preview=visible,
        message_id=message_id,
        wire_hash=sha(raw),
    )
    return operation, upload_ids


def _create(data, fingerprint):
    now = timezone.now()
    operations = data["operations"]
    mode = data["mode"]
    require(mode in ("single", "batch_common", "batch_separate"), "invalid_mode")
    require(
        isinstance(operations, list) and 1 <= len(operations) <= 100, "operation_limit"
    )
    for op in operations:
        history.validate(op)
    pairs = history.pairs(operations)
    objects = {key[0] for key in pairs}
    insurers = {key[1] for key in pairs}
    if mode == "single":
        require(len(objects) == 1, "single_object")
    elif mode == "batch_separate":
        require(all(len(op["items"]) == 1 for op in operations), "separate_objects")
    else:
        require(
            len(insurers) == len(operations)
            and all(
                op["items"] == operations[0]["items"]
                and op["branch_ref"] == operations[0]["branch_ref"]
                for op in operations
            ),
            "incomplete_batch",
        )
    shared = {}
    for op in operations:
        for item in op["items"]:
            require(
                shared.setdefault(item["request_id"], item) == item,
                "inconsistent_object",
            )
    draft = Draft.objects.create(
        id=data["group_id"],
        actor_id=data["actor_id"],
        mode=mode,
        digest=fingerprint,
        profile=routing.profile(),
        created_at=now,
        expires_at=now + PREVIEW_LIFE,
    )
    shares, prepared, uploads = {}, [], []
    checks = _GroupChecks()
    for op in operations:
        try:
            operation, ids = _make_operation(draft, op, shares, checks)
            prepared.append(operation)
            uploads.append(ids)
        except Problem as exc:
            exc.operation_id = op["operation_id"]
            raise
    Operation.objects.bulk_create(prepared)
    Enclosure.objects.bulk_create(
        [
            Enclosure(operation=operation, upload_id=uid)
            for operation, ids in zip(prepared, uploads)
            for uid in ids
        ]
    )
    Event.objects.bulk_create(
        [Event(operation=op, change_seq=1, state="draft") for op in prepared]
    )
    draft.totals = dict(
        letters=len(prepared),
        insurers=len(insurers),
        objects=len(objects),
        bcc=sum(o.preview["bcc_count"] for o in prepared),
    )
    draft.seal = sealing(draft, prepared)
    draft.save(update_fields=["totals", "seal"])
    return draft


def prepare(data):
    exact(data, "group_id actor_id mode operations")
    group = ident(data["group_id"])
    actor = number(data["actor_id"])
    fingerprint = digest(data)
    try:
        with transaction.atomic():
            draft = Draft.objects.filter(pk=group).first()
            if not draft:
                draft = _create(data, fingerprint)
    except IntegrityError:
        draft = Draft.objects.filter(pk=group).first()
        require(draft, "operation_conflict", 409)
    require(draft.actor_id == actor, "not_found", 404)
    require(draft.digest == fingerprint, "group_conflict", 409)
    return preview(draft)


def _attach_anchors(operations):
    # Only safe technical markers bridge the two ledgers. No recipient records,
    # user FK, payload or file references in the legacy outbox or its audit log.
    # Avoid the legacy get_default_mail_account() which mutates existing rows.
    account_code = settings.COMMUNICATIONS_DEFAULT_ACCOUNT
    if not MailAccount.objects.filter(code=account_code).exists():
        MailAccount.objects.bulk_create(
            [
                MailAccount(
                    code=account_code,
                    name="Системный почтовый ящик",
                    email=operations[0].draft.profile["sender"],
                    display_name=operations[0].draft.profile["sender_name"],
                    is_default=True,
                )
            ],
            ignore_conflicts=True,
        )
    account = MailAccount.objects.get(code=account_code)
    require(
        account.is_active
        and account.provider == "smtp"
        and account.email.casefold()
        == operations[0].draft.profile["sender"].casefold(),
        "profile_changed",
        409,
    )
    content_type = ContentType.objects.get_for_model(Operation)
    anchors = OutboundEmail.objects.bulk_create(
        [
            OutboundEmail(
                account=account,
                kind=OutboundEmail.KIND_INSFLOW_QUOTE,
                content_type=content_type,
                object_id=o.pk,
                message_id=o.message_id,
                subject="ЗС",
                body_text="",
                from_email="",
                status=OutboundEmail.STATUS_QUEUED,
                queued_at=o.draft.confirmed_at,
            )
            for o in operations
        ]
    )
    for op, anchor in zip(operations, anchors):
        op.anchor = anchor


@transaction.atomic
def confirm(group, data):
    from .tasks import publish_group

    exact(data, "actor_id revision preview_token idempotency_key acknowledged_totals")
    draft = (
        Draft.objects.select_for_update()
        .filter(pk=group, actor_id=number(data["actor_id"]))
        .first()
    )
    require(draft, "not_found", 404)
    require(access.can_send(draft.actor_id), "owner_only", 409)
    fingerprint = digest(data)
    response = {"group_id": str(draft.pk), "state": "queued"}
    if draft.confirmed_at:
        require(draft.confirmation_digest == fingerprint, "confirmation_conflict", 409)
        return response
    require(settings.FLOW_MAIL_CONFIRM_ENABLED, "confirmation_disabled", 503)
    require(not draft.cancelled_at, "draft_cancelled", 409)
    require(timezone.now() < draft.expires_at, "preview_expired", 410)
    require(
        number(data["revision"]) == draft.revision
        and isinstance(data["preview_token"], str)
        and secrets.compare_digest(data["preview_token"].encode(), draft.seal.encode()),
        "invalid_preview",
        409,
    )
    key = ident(data["idempotency_key"])
    ack = data["acknowledged_totals"]
    if draft.totals["letters"] > 15 or ack is not None:
        require(
            isinstance(ack, dict) and digest(ack) == digest(draft.totals),
            "totals_required",
            409,
        )
    operations = list(
        ordered(draft).select_for_update(of=("self",)).select_related("previous")
    )
    require(draft.seal == sealing(draft, operations), "preview_changed", 409)
    require(draft.profile == routing.profile(), "profile_changed", 409)
    for op in operations:
        access.check_recipients(op)
    pairs = history.lock_pairs(history.pairs([o.inputs for o in operations]))
    history.check_history(operations, pairs)
    checks = _GroupChecks()
    files.verify_group(operations)
    items = []
    for op in operations:
        require(op.state == "draft", "state_conflict", 409)
        try:
            checks.route(op.inputs)
        except Problem as exc:
            exc.operation_id = str(op.operation_id)
            raise
        for item in op.inputs["items"]:
            pair = pairs[(item["request_id"], op.insurer_ref)]
            items.append(
                Item(
                    operation=op,
                    pair=pair,
                    request_revision=item["request_revision"],
                    terms_revision=item["terms_revision"],
                    position=item["position"],
                    summary_id=item["summary_id"],
                )
            )
    Item.objects.bulk_create(items)
    draft.confirmed_at = timezone.now()
    _attach_anchors(operations)
    require(draft.confirmed_at < draft.expires_at, "preview_expired", 410)
    draft.confirmation_key, draft.confirmation_digest = key, fingerprint
    draft.save(
        update_fields=["confirmed_at", "confirmation_key", "confirmation_digest"]
    )
    for op in operations:
        op.start_by = draft.confirmed_at + START_LIMIT
        op.state, op.changed_at = "queued", draft.confirmed_at
        op.change_seq += 1
    Operation.objects.bulk_update(
        operations, ["anchor", "start_by", "state", "changed_at", "change_seq"]
    )
    Event.objects.bulk_create(
        [
            Event(
                operation=op,
                change_seq=op.change_seq,
                state=op.state,
                created_at=op.changed_at,
                facts={"reason_code": ""},
            )
            for op in operations
        ]
    )
    require(timezone.now() < draft.expires_at, "preview_expired", 410)
    keys = [str(op.operation_id) for op in operations]
    transaction.on_commit(partial(publish_group, keys), robust=True)
    return response


@transaction.atomic
def cancel_group(group, actor):
    draft = (
        Draft.objects.select_for_update()
        .filter(pk=group, actor_id=number(actor))
        .first()
    )
    require(draft, "not_found", 404)
    require(not draft.confirmed_at, "already_confirmed", 409)
    if not draft.cancelled_at:
        draft.cancelled_at = timezone.now()
        draft.save(update_fields=["cancelled_at"])
        for op in ordered(draft).select_for_update():
            record(op, "cancelled", "actor_cancelled")
    return {"state": "cancelled"}


@transaction.atomic
def cancel_operation(operation_id, actor):
    op = (
        Operation.objects.select_for_update(of=("self",))
        .filter(operation_id=operation_id, draft__actor_id=number(actor))
        .first()
    )
    require(op, "not_found", 404)
    if op.state == "queued":
        record(op, "cancelled", "actor_cancelled")
    if op.state != "cancelled":
        return {"code": "already_claimed", **status(op)}, 409
    return {"state": "cancelled"}, 200
