"""Only visible recipients from acknowledged deliveries. No subject, body or BCC."""
import hashlib
import json
from collections import Counter, defaultdict

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, F, OuterRef

from apps.communications.models import EmailDeliveryAttempt as Attempt
from apps.communications.models import (
    OutboundEmail as Mail,
    OutboundEmailRecipient as Recipient,
)
from apps.insurers.models import Insurer, LeasingManager

from .models import BillingTask

KINDS = {
    Mail.KIND_BILLING_INSURER_REQUEST: "request",
    Mail.KIND_BILLING_ALLIANCE_FORWARD: "forward",
}


def addresses(values):
    return frozenset(
        v.strip().casefold() for v in values if isinstance(v, str) and v.strip()
    )


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def candidates(email_id=None):
    directory = defaultdict(set)
    for insurer in Insurer.objects.all():
        if insurer.emails:
            directory[addresses(insurer.emails)].add(insurer.pk)
    extra = getattr(settings, "ALLIANCE_BRANCH_EXTRA_EMAILS", {}) or {}
    known = {
        "request": set().union(*directory),
        "forward": set(
            addresses(LeasingManager.objects.values_list("email", flat=True))
        ),
    }
    for values in extra.values():
        known["forward"].update(
            addresses([values] if isinstance(values, str) else values)
        )
    success = Attempt.objects.filter(
        email_id=OuterRef("email_id"),
        status=Attempt.STATUS_SENT,
        finished_at__isnull=False,
        provider_response="smtp sent count: 1",
    )
    sent = (
        Recipient.objects.filter(
            Exists(success),
            email__status=Mail.STATUS_SENT,
            email__sent_at__isnull=False,
            email__kind__in=KINDS,
            recipient_type__in=("to", "cc"),
            email__content_type__app_label="billing",
            email__content_type__model="billingtask",
        )
        .order_by("email_id", "pk")
        .values(
            "email_id",
            "email__object_id",
            "email__kind",
            "email__sent_at",
            "address",
            "recipient_type",
            options=F("email__metadata__insurer_emails_snapshot"),
            snapshot=F("email__metadata__address_book"),
        )
    )
    if email_id is not None:
        sent = sent.filter(email_id=email_id)
    rows = list(sent)
    tasks = {
        pk: (ins, branch)
        for pk, ins, branch in BillingTask.objects.filter(
            pk__in={r["email__object_id"] for r in rows}
        ).values_list(
            "pk",
            "payment_schedule__policy__insurer_id",
            "payment_schedule__policy__branch_id",
        )
    }
    counts = Counter(r["email_id"] for r in rows if r["recipient_type"] == "to")
    grouped = defaultdict(dict)
    for r in rows:
        purpose = KINDS[r["email__kind"]]
        address = r["address"].strip().casefold()
        if not address or address in known[purpose]:
            continue
        role = r["recipient_type"]
        task = r["email__object_id"]
        ins, branch = tasks.get(task, (None, None))
        basis = "task" if task in tasks else "unknown"
        snapshot = r["snapshot"]
        if (
            isinstance(snapshot, dict)
            and snapshot.get("purpose") == purpose
            and snapshot.get("task") == task
        ):
            ins, branch = snapshot.get("insurer_id"), snapshot.get("branch_id")
            basis = "snapshot"
        elif purpose == "request" and not ins and isinstance(r["options"], list):
            options = directory.get(addresses(r["options"]), ())
            if len(options) == 1:
                (ins,) = options
                basis = "candidate"
        grouped[purpose, role, address][r["email_id"]] = dict(
            task=task if task in tasks else None,
            insurer=ins,
            branch=branch,
            basis=basis,
            at=r["email__sent_at"].isoformat(),
            multiple=counts[r["email_id"]] > 1,
        )
    for (purpose, role, address), items in sorted(grouped.items()):
        entries = list(items.values())

        def only(key):
            ids = {e[key] for e in entries if key != "insurer" or e[key] is not None}
            return next(iter(ids)) if len(ids) == 1 else None

        data = dict(
            email=address,
            purpose=purpose,
            role=role,
            count=len(items),
            last=max(e["at"] for e in entries),
            insurer_id=only("insurer"),
            branch_id=only("branch"),
            inferred=any(e["basis"] == "candidate" for e in entries),
            multiple=any(e["multiple"] for e in entries),
            task_ids=sorted({e["task"] for e in entries if e["task"]}),
        )
        flags = ["Требуется проверка назначения"]
        if data["inferred"]:
            flags.append("Страховщик по совпадению снимка")
        if any(e["basis"] == "unknown" for e in entries):
            flags.append("Есть письма без подтверждённой связи с задачей")
        if data["multiple"]:
            flags.append("Несколько получателей в поле Кому")
        yield "history:" + fingerprint([purpose, role, address]), dict(
            data=data,
            flags=flags,
            raw={"deliveries": {str(k): v for k, v in items.items()}},
        )


@transaction.atomic
def sync_history(*, apply=False, expected=None, batch=None, email_id=None):
    from apps.address_book.models import SourceRecord

    if email_id is not None and connection.vendor == "postgresql":
        with connection.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = 300")
            cur.execute("SET LOCAL statement_timeout = 1200")
    rows = dict(candidates(email_id))
    stored = SourceRecord.objects.filter(source="history", key__in=rows)
    if apply:
        stored = stored.select_for_update()
    previous = {obj.key: obj for obj in stored}
    pending = {k: v for k, v in rows.items() if k not in previous}
    updates = {}
    for key, obj in previous.items():
        if obj.status != "review" or not isinstance(obj.raw.get("deliveries"), dict):
            continue
        retained = obj.raw["deliveries"]
        added = {
            k: v for k, v in rows[key]["raw"]["deliveries"].items() if k not in retained
        }
        if added:
            updates[key] = added
    plan = fingerprint([pending, updates])
    if apply:
        if expected is not None and expected != plan:
            raise ValueError("Изменилась выборка. Повторите предварительную сверку.")
        for key, data in pending.items():
            SourceRecord.objects.get_or_create(
                key=key, defaults=dict(source="history", batch=batch or plan, **data)
            )
        for key, added in updates.items():
            obj = previous[key]
            obj.raw["deliveries"].update(added)
            obj.data.update(
                count=len(obj.raw["deliveries"]),
                last=max(obj.data["last"], rows[key]["data"]["last"]),
            )
            obj.save(update_fields=["raw", "data"])
    return dict(
        plan=plan,
        updated=len(updates),
        total=len(rows),
        additional=len(pending),
        repeated=sum(r["data"]["count"] >= 2 for r in rows.values()),
        requests=sum(r["data"]["purpose"] == "request" for r in rows.values()),
        observed=sum(r["data"]["inferred"] for r in rows.values()),
    )


def delivered(sender, instance, **kwargs):
    if (
        instance.status != Attempt.STATUS_SENT
        or instance.provider_response != "smtp sent count: 1"
    ):
        return

    def after():
        try:
            if Mail.objects.filter(
                pk=instance.email_id, kind__in=KINDS, status=Mail.STATUS_SENT
            ).exists():
                sync_history(
                    apply=True, batch="new-delivery", email_id=instance.email_id
                )
        except Exception:
            # A directory issue must not retry an accepted delivery or log an address.
            import logging

            logging.getLogger(__name__).warning(
                "Не удалось обновить предложения адресной книги."
            )

    transaction.on_commit(after)
