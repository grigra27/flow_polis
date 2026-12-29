"""Сводка по всей книге для редакторов, независимо от фильтров очереди."""
from dataclasses import dataclass

from django.db.models import Count, Q

from .contact_profile import ALLIANCE, NO_INSURER, is_alliance
from .models import Contact

SPECIAL = {"alliance": ALLIANCE, "unassigned": NO_INSURER}


def organization_key(contact):
    if contact.insurer_id:
        return contact.insurer_id
    return "alliance" if is_alliance(contact, contact.channels.all()) else "unassigned"


@dataclass
class Counts:
    active: int = 0
    pending: int = 0
    later: int = 0
    private: int = 0

    @property
    def total(self):
        return self.active + self.pending


def progress(ctx, contacts):
    companies = ctx["companies"]
    groups = {}
    active = Contact.objects.filter(status="active")
    for item in (
        active.filter(insurer__isnull=False)
        .values("insurer_id")
        .annotate(n=Count("pk"), hidden=Count("pk", filter=Q(private=True)))
    ):
        groups[item["insurer_id"]] = Counts(active=item["n"], private=item["hidden"])
    for contact in (
        active.filter(insurer=None)
        .only("insurer_id", "organization", "private")
        .prefetch_related("channels")
    ):
        row = groups.setdefault(organization_key(contact), Counts())
        row.active += 1
        row.private += contact.private
    for contact in contacts:
        row = groups.setdefault(contact.org_key, Counts())
        row.pending += 1
        row.later += contact.later
        row.private += contact.private

    scope = ctx["insurer_id"] or ctx.get("special_org")
    options = [(pk, c.insurer_name) for pk, c in companies.items()]
    options.sort(key=lambda pair: pair[1].casefold())
    options.extend(
        (k, name) for k, name in SPECIAL.items() if k in groups or k == scope
    )
    rows = [(k, name, groups[k]) for k, name in options if k in groups]
    overall = Counts()
    for _, _, row in rows:
        overall.active += row.active
        overall.pending += row.pending
        overall.later += row.later
        overall.private += row.private
    ctx.update(
        review_options=options,
        review_scope=scope,
        progress_rows=rows,
        progress_total=overall,
    )
