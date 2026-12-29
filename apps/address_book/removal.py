"""Physical deletion after confirmation, shared by the editor and legacy cleanup."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from apps.policies.models import PaymentSchedule
from . import directions, views
from .models import Channel, Contact, Route, SourceRecord
from .route_catalog import _current, _query
from .route_state import legacy_manager
from .services import PURPOSES
from .yonote_removal import apply_sources, prepare_sources


def lock_writers():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            # Coordinate with import/rollback and prevent new JSON references
            # between the final dependency check and commit. Readers continue.
            cursor.execute("SELECT pg_try_advisory_xact_lock(17421704)")
            if not cursor.fetchone()[0]:
                return False
            table = connection.ops.quote_name(Route._meta.db_table)
            cursor.execute(f"LOCK TABLE {table} IN SHARE MODE")
    return True


def affected_rules(cards, channels, sources, branches):
    ids = {card.pk for card in cards}
    channel_ids = {row.pk for row in channels}
    keys = {f"channel:{pk}" for pk in channel_ids}
    keys.update(f"history:{row.pk}" for row in sources if row.source == "history")
    # Removing an extra matching channel could also silently re-enable a stale
    # history rule whose saved evidence no longer equals the live membership.
    live = set()
    for card in cards:
        if (
            card.status not in ("active", "review")
            or card.private
            or {"Проверить актуальность или замену", "Уточнить замещение"}.intersection(
                card.flags
            )
        ):
            continue
        offices = {card.branch_id, *(b for c, b in branches if c == card.pk)}
        for ch in channels:
            if (
                ch.contact_id == card.pk
                and ch.kind == "email"
                and not ch.private
                and ch.status in ("review", "active")
            ):
                for office in offices:
                    live.add((card.insurer_id, office, ch.value.strip().casefold()))

    def assigned(rule, target):
        if not isinstance(target, dict) or not isinstance(target.get("key"), str):
            return False
        key = target["key"]
        if key in keys:
            return True
        stamp = target.get("stamp")
        if not isinstance(stamp, list):
            return False
        if key.startswith("channel:"):
            return len(stamp) >= 3 and type(stamp[2]) is int and stamp[2] in ids
        if not key.startswith("history:") or len(stamp) != 5:
            return False
        if (
            isinstance(stamp[0], str)
            and (rule.insurer_id, rule.branch_id, stamp[0].strip().casefold()) in live
        ):
            return True
        return isinstance(stamp[4], list) and any(
            isinstance(row, list)
            and len(row) >= 3
            and (
                (type(row[0]) is int and row[0] in channel_ids)
                or (type(row[2]) is int and row[2] in ids)
            )
            for row in stamp[4]
        )

    for rule in _current().select_related("insurer", "branch"):
        if not isinstance(rule.targets, list) or not any(
            assigned(rule, t) for t in rule.targets
        ):
            continue
        code = directions.from_scope(rule.scope)
        manager = legacy_manager(rule)
        legacy = manager and not rule.payment_id and ":m:" not in rule.scope
        if rule.payment_id:
            manager = (
                PaymentSchedule.objects.filter(pk=rule.payment_id)
                .values_list("policy__leasing_manager_id", flat=True)
                .first()
            )
        elif ":m:" in rule.scope:
            manager = rule.scope.rsplit(":m:", 1)[1]
        rule.title = PURPOSES[rule.purpose] + (
            " · " + directions.label(code) if code else ""
        )
        rule.query = _query(
            purpose=rule.purpose,
            insurer=rule.insurer_id,
            branch=rule.branch_id,
            payment=rule.payment_id,
            direction=code or None,
            manager=manager,
            legacy_branch=1 if legacy else None,
            edit=1,
        )
        yield rule


def fields(obj):
    return {f.attname: getattr(obj, f.attname) for f in obj._meta.concrete_fields}


class Removal:
    def __init__(self, cards, *, actor=None, lock=False):
        self.ids = [c.pk for c in cards]

        def related(model):
            qs = model.objects.filter(contact_id__in=self.ids).order_by("pk")
            return qs.select_for_update() if lock else qs

        channels = list(related(Channel))
        sources = list(related(SourceRecord))
        branches = list(
            related(Contact.branches.through).values_list("contact_id", "branch_id")
        )
        self.source_ids = [s.pk for s in sources]
        self.rules = (
            list(affected_rules(cards, channels, sources, branches)) if cards else []
        )
        self.incompatible = False
        try:
            self.markers, self.changes = prepare_sources(sources, lock=lock)
        except (KeyError, ValueError, TypeError, AttributeError):
            self.incompatible = True
            self.markers, self.changes = [], []
        self.signature = views.token(
            [
                "permanent-delete-v1",
                actor,
                [fields(c) for c in cards],
                [fields(c) for c in channels],
                [fields(s) for s in sources],
                branches,
                [fields(rule) for rule in self.rules],
                self.incompatible,
                self.markers,
                [(fields(file), cleaned) for file, cleaned in self.changes],
            ]
        )
        self.report = dict(
            contacts=len(cards),
            channels=len(channels),
            sources=len(sources),
            shared_files=len(self.changes),
            markers=len(self.markers),
            blocking_rules=len(self.rules),
            incompatible=self.incompatible,
            plan=self.signature,
        )

    def apply(self, signature):
        if (
            self.incompatible
            or self.rules
            or not constant_time_compare(signature, self.signature)
        ):
            return False
        apply_sources(self.markers, self.changes)
        SourceRecord.objects.filter(pk__in=self.source_ids).delete()
        Contact.objects.filter(pk__in=self.ids).delete()
        return True


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@csrf_protect
@transaction.atomic
def change(request, pk):
    if not views.permissions(request.user)["edit"]:
        raise PermissionDenied
    post = request.method == "POST"
    cards = Contact.objects.filter(status="active")
    if post:
        if not lock_writers():
            return views.stale()
        cards = cards.select_for_update()
    card = cards.filter(pk=pk).first()
    if not card:
        if post:
            return views.stale()
        raise Http404
    plan = Removal([card], actor=request.user.pk, lock=post)
    if not post:
        return render(
            request,
            "address_book/removal_confirm.html",
            dict(
                card=card,
                signature=plan.signature,
                rules=plan.rules,
                incompatible=plan.incompatible,
            ),
        )
    if (
        request.POST.getlist("version") != [str(card.version)]
        or len(request.POST.getlist("signature")) != 1
        or not plan.apply(request.POST["signature"])
    ):
        return views.stale()
    messages.success(request, "Контакт удалён навсегда.")
    return redirect("address_book:index")
