"""Append-only source revisions. Never touch operational recipients or master data."""
import re
from collections import Counter, defaultdict
from django.db import connection, transaction
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from apps.insurers.models import Insurer, Branch, LeasingManager
from .models import Contact, Channel, SourceRecord, Route
from .yonote_removal import MARKER, redact, suppressed
from .yonote import digest, norm, summary, require, CHANGE

SOURCE = "yonote"
OUTCOMES = ("new", "addition", "matched", "duplicate", "disputed", "unparsed")
CLOSED = (
    "Проверить актуальность или замену",
    "Уточнить договор по пометке раздела",
    "Расхождение или ошибка mailto",
    "Проверить личные данные",
    "Конфликт организаций",
)
PRIVATE = re.compile(
    r"@|https?://|\b(?:личн|домашн|паспорт|парол|секрет|конфиденц|не давать|не звонить|не писать|приватн)|\d{5}",
    re.I,
)


def organization(s):
    name = re.sub(
        r"\b(?:ао|пао|ооо|сао|спао|осао|оао|зао|ск|страховая компания|группа)\b",
        "",
        norm(s),
    )
    name = re.sub(r"[^а-яёa-z0-9]", "", name).replace("ё", "е")
    name = name.removesuffix("страхование")
    return name.removeprefix("страховойдом")


def tel(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits[0] in "78":
        return digits[1:]
    return digits


def mark(contact):
    def fields(row):
        return {
            f.attname: str(getattr(row, f.attname))
            for f in row._meta.concrete_fields
            # Keep rollback fingerprints for rows imported before directions.
            if f.name != "directions" or row.directions != []
        }

    return digest(
        [
            fields(contact),
            sorted(b.pk for b in contact.branches.all()),
            [fields(c) for c in sorted(contact.channels.all(), key=lambda c: c.pk)],
        ]
    )


def common(qs, field):
    index = defaultdict(list)
    for obj in qs:
        index[field(obj)].append(obj.pk)
    return index


class Directory:
    def __init__(self, rows):
        insurers = list(
            Insurer.objects.all().only(
                "insurer_name", "email_primary", "email_secondary"
            )
        )
        self.org = common(insurers, lambda i: organization(i.insurer_name))
        self.branches = common(
            Branch.objects.only("branch_name"), lambda b: norm(b.branch_name)
        )
        self.by_email = defaultdict(set)
        for insurer in insurers:
            for addr in insurer.emails:
                self.by_email[norm(addr)].add(insurer.pk)
        self.managers = {
            norm(e)
            for e in LeasingManager.objects.exclude(email="").values_list(
                "email", flat=True
            )
        }
        self.history = defaultdict(list)
        for pk, data in (
            SourceRecord.objects.filter(source="history")
            .exclude(status="archived")
            .values_list("pk", "data")
        ):
            if data.get("email"):
                self.history[norm(data["email"])].append(pk)
        self.known = {}
        self.prior = defaultdict(set)
        self.archived = (
            Contact.removed().prefetch_related("channels", "branches").in_bulk()
        )
        for record in SourceRecord.objects.filter(source=SOURCE).order_by("pk"):
            self.known[record.key] = record
            if record.contact_id and (
                record.status != "archived" or record.contact_id in self.archived
            ):
                self.prior[record.data["identity"]].add(record.contact_id)
        self.repeats = Counter(e for r in rows for e in r["data"].get("emails", []))
        self.contacts = {}
        self.channels = defaultdict(set)
        for c in Contact.objects.exclude(status="archived").prefetch_related(
            "channels", "branches"
        ):
            self.contacts[c.pk] = c
            for ch in c.channels.all():
                if ch.status == "archived":
                    continue
                item = (
                    norm(ch.value)
                    if ch.kind == "email"
                    else (tel(ch.value), ch.extension)
                )
                self.channels[item].add(c.pk)

    def resolve(self, row):
        d, flags = row["data"], row["flags"]
        org = organization(d["organization"])
        companies = self.org.get(org, []) if org else []
        owners = set().union(*(self.by_email[e] for e in d["emails"]))
        company = companies[0] if len(companies) == 1 else None
        if not company:
            flags.append("Уточнить страховщика")
        if owners and owners != {company}:
            flags.append("Конфликт организаций")
            company = None
        d["insurer_id"] = company
        d["email_insurer_ids"] = sorted(owners)
        if owners:
            flags.append("Адрес встречается в карточке страховщика")
        branches = set()
        for s in d["territories"]:
            if norm(s) in ("", "all"):
                continue
            ids = self.branches.get(norm(s), [])
            if len(ids) == 1:
                branches.add(ids[0])
            else:
                flags.append("Территория без однозначного филиала")
        d["branch_ids"] = sorted(branches)
        d["history_ids"] = sorted({i for e in d["emails"] for i in self.history[e]})
        if d["history_ids"]:
            flags.append("Есть в истории переписки")
        if self.managers.intersection(d["emails"]):
            flags.append("Адрес встречается у менеджера лизинга")
        repeated = any(self.repeats[e] > 1 for e in d["emails"])
        if repeated:
            flags.append("Повтор адреса в выгрузке")
        name = norm(d["name"])
        kind = "person"
        if not name or re.search(r"\b(?:общ|единый|ящик|почта)", name) or "@" in name:
            kind = "mailbox"
        elif re.search(r"\b(?:отдел|департамент|служба|управление|центр)\b", name):
            kind = "department"
        elif len(name.split()) < 2:
            flags.append("Уточнить имя или отдел")
        fields = [
            d["name"],
            d["organization"],
            d["position"],
            d["workplace"],
            *d["roles"],
            *d["territories"],
        ]
        if any(PRIVATE.search(s) or CHANGE.search(s) or "\n" in s for s in fields):
            flags.append("Проверить личные данные")
        private = any(x in flags for x in CLOSED)
        valid = []
        for addr in d["emails"]:
            try:
                validate_email(addr)
            except ValidationError:
                flags.append("Проверить почту")
            else:
                valid.append(addr)
        channels = [
            dict(
                kind="email",
                value=addr,
                extension="",
                private=private or addr not in valid,
            )
            for addr in d["emails"]
        ]
        channels.extend(
            dict(
                kind="phone",
                value=phone,
                extension=ext,
                private=private or bool(d.get("partial_phone")),
            )
            for phone, ext in d["phones"]
        )
        if not channels:
            private = True
        fields = dict(
            name=d["name"],
            organization=d["organization"],
            kind=kind,
            workplace=d["workplace"],
            position=d["position"],
            roles=d["roles"],
            territories=d["territories"],
            insurer_id=company,
            private=private,
        )
        addresses = set().union(*(self.channels[e] for e in valid))
        numbers = set().union(
            *(
                self.channels[(tel(v), ext)]
                for v, ext in d["phones"]
                if len(tel(v)) == 10
            )
        )
        prior = self.prior[d["identity"]]
        d["candidate_ids"] = sorted(prior | addresses | numbers)
        # Preserve a revision of a deleted source without reviving its card or
        # importing new addresses. Never infer a deletion from shared email alone.
        if prior & self.archived.keys():
            require(len(prior) == 1)
            flags.append("Сверить новую версию с карточкой")
            d["outcome"] = "addition"
            return self.archived[next(iter(prior))], None, []
        # An unchanged source identity is evidence only with the same name and company.
        candidates = (
            prior
            if prior
            else (
                addresses & numbers
                if not repeated
                and company
                and kind == "person"
                and len(name.split()) >= 2
                else set()
            )
        )
        linked = None
        if len(candidates) == 1 and name:
            c = self.contacts.get(next(iter(candidates)))
            if (
                c
                and not c.manager_id
                and norm(c.name) == name
                and (
                    (company and company == c.insurer_id)
                    or (prior and org and org == organization(c.organization))
                )
            ):
                linked = c
        if linked:
            flags.append(
                "Сверить новую версию с карточкой"
                if prior
                else "Совпадение имени, компании, почты и телефона"
            )
            existing = {
                (
                    ch.kind,
                    norm(ch.value) if ch.kind == "email" else tel(ch.value),
                    ch.extension,
                )
                for ch in linked.channels.all()
                if ch.status != "archived"
            }
            proposed = {
                (
                    ch["kind"],
                    norm(ch["value"]) if ch["kind"] == "email" else tel(ch["value"]),
                    ch["extension"],
                )
                for ch in channels
            }
            if proposed - existing:
                flags.append("Дополнительные способы связи для проверки")
            outcome = "addition" if prior or proposed - existing else "matched"
        else:
            if d["candidate_ids"]:
                flags.append("Возможное совпадение в книге")
            if not channels:
                outcome = "unparsed"
            elif repeated:
                outcome = "duplicate"
            elif private or not company or not name or d["candidate_ids"]:
                outcome = "disputed"
            else:
                outcome = "new"
        row["flags"] = list(dict.fromkeys(flags))
        d["outcome"] = outcome
        return linked, fields, channels


def import_rows(snapshot, rows, apply, expected):
    removed = set(
        SourceRecord.objects.filter(source=MARKER).values_list("key", flat=True)
    )
    directory = Directory(rows)
    totals = Counter({k: 0 for k in OUTCOMES})
    stats = Counter(
        existing=0,
        existing_archived=0,
        existing_contacts=0,
        existing_channels=0,
        new_sources=0,
        new_contacts=0,
        new_channels=0,
        new_branches=0,
        private_contacts=0,
        public_contacts=0,
        unmatched_organizations=0,
        history_matches=0,
        card_matches=0,
    )
    actions = []
    known = set()
    verified_raw = 0
    new = []
    for row in sorted(rows, key=lambda r: r["key"]):
        key = row["key"]
        d = row["data"]
        if removed and suppressed(removed, key, d):
            stats["skipped_removed"] += 1
            if row["status"] == "review":
                totals["removed"] += 1
            actions.append([key, "removed"])
            continue
        if removed and d["kind"] == "file" and d["file"] == "Остальные.md":
            row["raw"] = redact(row["raw"], removed)
        old = directory.known.get(key)
        if old:
            # Exact stable revision must remain present, even when reviewed by staff.
            require(old.data["identity"] == d["identity"])
            require(old.data["raw_digest"] == digest(old.raw))
            if old.batch == snapshot:
                require(old.raw == row["raw"])
            verified_raw += 1
            if row["status"] == "review":
                require(old.contact_id)
                totals["matched"] += 1
                known.add(old.contact_id)
            stats["existing"] += 1
            stats["existing_archived"] += old.status == "archived"
            actions.append([key, old.pk, old.contact_id, old.status])
            continue
        d["raw_digest"] = digest(row["raw"])
        stats["new_sources"] += 1
        linked = fields = None
        channels = []
        if row["status"] == "review":
            linked, fields, channels = directory.resolve(row)
            totals[d["outcome"]] += 1
            stats["unmatched_organizations"] += not d["insurer_id"]
            stats["card_matches"] += bool(d["email_insurer_ids"])
            stats["history_matches"] += bool(d["history_ids"])
            if not linked:
                stats["new_contacts"] += 1
                stats[
                    "private_contacts" if fields["private"] else "public_contacts"
                ] += 1
                stats["new_channels"] += len(channels)
                stats["new_branches"] += len(d["branch_ids"])
            else:
                known.add(linked.pk)
        actions.append(
            [key, d, row["flags"], mark(linked) if linked else None, fields, channels]
        )
        new.append((row, linked, fields, channels))
    stats["verified_raw"] = verified_raw
    stats["existing_contacts"] = len(known)
    stats["existing_channels"] = Channel.objects.filter(contact_id__in=known).count()
    audit = summary(rows)
    require(sum(totals.values()) == audit["meaningful"])
    plan = digest(["yonote-import-v1", snapshot, actions])
    report = dict(
        snapshot=snapshot,
        plan=plan,
        source=audit,
        counts=dict(stats),
        outcomes=dict(totals),
        written=0,
    )
    if not apply:
        return report
    require(plan == expected)
    for row, c, fields, channels in new:
        if fields and not c:
            c = Contact.objects.create(
                **fields, source=SOURCE, batch=snapshot, flags=row["flags"]
            )
            c.branches.set(row["data"]["branch_ids"])
            Channel.objects.bulk_create(
                [
                    Channel(contact=c, source=SOURCE, batch=snapshot, **ch)
                    for ch in channels
                ]
            )
            row["data"]["created_contact"] = mark(c)
        SourceRecord.objects.create(batch=snapshot, source=SOURCE, contact=c, **row)
    if new:
        stored = SourceRecord.objects.filter(
            source=SOURCE, batch=snapshot, key__in=[r["key"] for r, _, _, _ in new]
        )
        expected_rows = {r["key"]: r["data"]["raw_digest"] for r, _, _, _ in new}
        require(
            {k: digest(raw) for k, raw in stored.values_list("key", "raw")}
            == expected_rows
        )
        require(not stored.filter(status="review", contact_id=None).exists())
    report["written"] = len(new)
    return report


def rollback(batch, apply, expected):
    query = SourceRecord.objects.filter(source=SOURCE, batch=batch).order_by("pk")
    if apply:
        query = query.select_for_update()
    records = list(query)
    require(records)
    ids = {r.contact_id for r in records if r.contact_id}
    contacts = Contact.objects.filter(pk__in=ids)
    if apply:
        contacts = contacts.select_for_update()
        list(
            Channel.objects.filter(contact_id__in=ids)
            .select_for_update()
            .values_list("pk", flat=True)
        )
    contacts = {
        c.pk: c for c in contacts.prefetch_related("channels", "branches", "sources")
    }
    # Never remove a contact or channel in use, even from an old rule revision.
    targets = list(Route.objects.values_list("targets", flat=True))
    refs = set(re.findall(r"\d+", str(targets)))
    archive = []
    keep = []
    owned = set()
    for r in records:
        if r.status == "archived":
            continue
        c = contacts.get(r.contact_id)
        if r.status not in ("review", "empty", "skipped"):
            keep.append(r.pk)
            continue
        if c and c.batch == batch and c.source == SOURCE:
            links = {str(c.pk), *(str(ch.pk) for ch in c.channels.all())}
            if (
                r.data.get("created_contact") != mark(c)
                or links & refs
                or any(
                    other.pk != r.pk and other.status != "archived"
                    for other in c.sources.all()
                )
            ):
                keep.append(r.pk)
                continue
            owned.add(c.pk)
        archive.append(r.pk)
    plan = digest(["yonote-rollback-v1", batch, archive, keep, sorted(owned)])
    if apply:
        require(expected == plan)
        Channel.objects.filter(
            source=SOURCE, batch=batch, contact_id__in=owned, status="review", version=1
        ).update(status="archived", private=True)
        n = Contact.objects.filter(
            source=SOURCE, batch=batch, pk__in=owned, status="review", version=1
        ).update(status="archived", private=True)
        require(n == len(owned))
        require(
            SourceRecord.objects.filter(pk__in=archive).update(status="archived")
            == len(archive)
        )
    return dict(
        snapshot=batch,
        plan=plan,
        archive_sources=len(archive),
        archive_contacts=len(owned),
        preserved=len(keep),
        written=len(archive) if apply else 0,
    )


def execute(snapshot, rows=None, *, apply=False, expected=None):
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                    + ("" if apply else " READ ONLY")
                )
                cursor.execute("SET LOCAL lock_timeout = '2s'")
                if apply:
                    cursor.execute("SELECT pg_try_advisory_xact_lock(17421704)")
                    require(cursor.fetchone()[0])
                else:
                    cursor.execute("SHOW transaction_read_only")
                    require(cursor.fetchone()[0] == "on")
        if rows is None:
            return rollback(snapshot, apply, expected)
        return import_rows(snapshot, rows, apply, expected)
