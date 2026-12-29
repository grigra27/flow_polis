from django.db import models


class Versioned(models.Model):
    status = models.TextField(default="review")
    source = models.TextField(default="manual")
    batch = models.TextField(blank=True, db_index=True)
    version = models.PositiveIntegerField(default=1)
    private = models.BooleanField(default=False)
    verified_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class RequestSplit(models.Model):
    """Pin the routing setting to the insurer even if its display name changes."""

    insurer = models.OneToOneField(
        "insurers.Insurer",
        primary_key=True,
        related_name="request_split",
        on_delete=models.CASCADE,
    )


class Contact(Versioned):
    REMOVED = "Удаление контакта"

    @classmethod
    def removed(cls):
        # Import rollback also archives rows. This legacy set is only a first filter for cleanup.
        actions = SourceRecord.objects.filter(
            source="audit", data__action__in=[cls.REMOVED, "Изменение", "Создание"]
        )
        return cls.objects.filter(
            status="archived", pk__in=actions.values("contact_id")
        )

    name = models.TextField(blank=True)
    organization = models.TextField(blank=True)
    department = models.TextField(blank=True)
    workplace = models.TextField(blank=True)
    position = models.TextField(blank=True)
    topics = models.TextField(blank=True)
    note = models.TextField(blank=True)
    kind = models.TextField(default="person")
    roles = models.JSONField(default=list, blank=True)
    directions = models.JSONField(default=list, db_default=[], blank=True)
    territories = models.JSONField(default=list, blank=True)
    flags = models.JSONField(default=list, blank=True)
    insurer = models.ForeignKey(
        "insurers.Insurer", null=True, blank=True, on_delete=models.PROTECT
    )
    branch = models.ForeignKey(
        "insurers.Branch", null=True, blank=True, on_delete=models.PROTECT
    )
    manager = models.ForeignKey(
        "insurers.LeasingManager", null=True, blank=True, on_delete=models.PROTECT
    )
    branches = models.ManyToManyField(
        "insurers.Branch", blank=True, related_name="served_contacts"
    )

    class Meta:
        permissions = [
            ("review_sources", "Проверять закрытые источники адресной книги"),
            ("confirm_routes", "Подтверждать правила получателей"),
        ]


class Channel(Versioned):
    contact = models.ForeignKey(
        Contact, on_delete=models.CASCADE, related_name="channels"
    )
    kind = models.TextField()
    value = models.TextField()
    extension = models.TextField(blank=True)
    label = models.TextField(blank=True)


class SourceRecord(models.Model):
    key = models.CharField(max_length=512, unique=True)
    source = models.TextField()
    batch = models.TextField(blank=True, db_index=True)
    raw = models.JSONField(default=dict, blank=True)
    data = models.JSONField(default=dict, blank=True)
    flags = models.JSONField(default=list, blank=True)
    status = models.TextField(default="review")
    contact = models.ForeignKey(
        Contact, null=True, blank=True, on_delete=models.PROTECT, related_name="sources"
    )
    created_at = models.DateTimeField(auto_now_add=True)


class Route(models.Model):
    """Append-only revisions by scope. Deletion retires the entire chain."""

    purpose = models.CharField(max_length=16)
    insurer = models.ForeignKey("insurers.Insurer", null=True, on_delete=models.PROTECT)
    branch = models.ForeignKey("insurers.Branch", null=True, on_delete=models.PROTECT)
    payment_id = models.PositiveBigIntegerField(null=True)
    scope = models.CharField(max_length=100)
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=16)
    targets = models.JSONField(default=list)
    until = models.DateField(null=True)
    author_id = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scope", "version"], name="address_route_revision"
            )
        ]
