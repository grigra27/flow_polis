"""Private InsFlow ledger. Only technical, non-deliverable references reach the legacy outbox."""
import uuid

from django.db import models
from django.utils import timezone


class Blob(models.Model):
    """PostgreSQL bytea: no public path or content-addressable read endpoint."""

    sha256 = models.CharField(max_length=64, primary_key=True)
    data = models.BinaryField()


class Upload(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group_id = models.UUIDField(db_index=True)
    actor_id = models.PositiveBigIntegerField()
    blob = models.ForeignKey(Blob, on_delete=models.PROTECT)
    filename = models.CharField(max_length=255)
    media_type = models.CharField(max_length=128)
    size_bytes = models.PositiveIntegerField()
    created_at = models.DateTimeField(default=timezone.now, db_index=True)


class Draft(models.Model):
    id = models.UUIDField(primary_key=True)
    source = models.CharField(max_length=32, default="insflow")
    actor_id = models.PositiveBigIntegerField()
    mode = models.CharField(max_length=24)
    revision = models.PositiveIntegerField(default=1)
    digest = models.CharField(max_length=64)
    profile = models.JSONField()
    totals = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_index=True)
    cancelled_at = models.DateTimeField(null=True)
    confirmed_at = models.DateTimeField(null=True)
    confirmation_key = models.UUIDField(unique=True, null=True)
    confirmation_digest = models.CharField(max_length=64, blank=True)
    seal = models.CharField(max_length=64, blank=True)


class Operation(models.Model):
    """A separate billable object for one external command, never a BillingTask."""

    operation_id = models.UUIDField(unique=True)
    draft = models.ForeignKey(
        Draft, related_name="operations", on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=16)
    purpose = models.CharField(max_length=16)
    previous = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    insurer_ref = models.PositiveBigIntegerField()
    # Immutable inputs and signed preview. No BCC in either public document.
    inputs = models.JSONField()
    preview = models.JSONField()
    message_id = models.CharField(max_length=255, unique=True)
    wire_hash = models.CharField(max_length=64)
    state = models.CharField(max_length=16, default="draft")
    change_seq = models.PositiveIntegerField(default=1)
    changed_at = models.DateTimeField(default=timezone.now)
    reason_code = models.CharField(max_length=64, blank=True)
    recipients = models.JSONField(default=list)
    copy_status = models.CharField(max_length=16, default="not_sent")
    start_by = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    checked_at = models.DateTimeField(null=True)
    smtp_started_at = models.DateTimeField(null=True)
    anchor = models.OneToOneField(
        "communications.OutboundEmail", null=True, on_delete=models.PROTECT
    )

    class Meta:
        indexes = [models.Index(fields=["state", "changed_at"])]
        permissions = [("settle_unknown", "Сверять спорные письма ЗС")]


class Enclosure(models.Model):
    operation = models.ForeignKey(
        Operation, related_name="enclosures", on_delete=models.PROTECT
    )
    upload = models.ForeignKey(Upload, related_name="links", on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "upload"], name="fm_attachment"
            )
        ]


class Pair(models.Model):
    """One durable lock row for all versions and modes of a request/insurer."""

    request_id = models.PositiveBigIntegerField()
    insurer_ref = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["request_id", "insurer_ref"], name="fm_pair"
            )
        ]


class Item(models.Model):
    operation = models.ForeignKey(
        Operation, on_delete=models.PROTECT, related_name="items"
    )
    pair = models.ForeignKey(Pair, on_delete=models.PROTECT, related_name="items")
    terms_revision = models.TextField()
    request_revision = models.TextField()
    position = models.PositiveIntegerField()
    summary_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["operation", "pair"], name="fm_unique_item")
        ]


class EventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValueError("immutable_event")

    def delete(self):
        raise ValueError("immutable_event")

    def bulk_create(self, objs, *args, **kwargs):
        if kwargs.get("update_conflicts"):
            raise ValueError("immutable_event")
        return super().bulk_create(objs, *args, **kwargs)


class Event(models.Model):
    """One immutable event per sequence number, including manual findings."""

    operation = models.ForeignKey(
        Operation, on_delete=models.PROTECT, related_name="events"
    )
    change_seq = models.PositiveIntegerField()
    state = models.CharField(max_length=16)
    created_at = models.DateTimeField(default=timezone.now)
    facts = models.JSONField(default=dict)
    objects = EventQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding or kwargs.get("force_update"):
            raise ValueError("immutable_event")
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("immutable_event")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["operation", "change_seq"], name="fm_event")
        ]


class Diagnostic(models.Model):
    """Sanitized operational indicators, deliberately separate from business history."""

    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    operation_id = models.UUIDField()
    code = models.CharField(max_length=64)
