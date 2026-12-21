"""Reversible removal of address-book cards only. No master data writes."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods

from . import views
from .models import Contact, Route


def affected_rules(channels):
    keys = {f"channel:{ch['pk']}" for ch in channels if ch["kind"] == "email"}
    if not keys:
        return []
    latest = {}
    for rule in Route.objects.order_by("scope", "-version"):
        latest.setdefault(rule.scope, rule)
    today = timezone.localdate()
    return [
        r.pk
        for r in latest.values()
        if r.status == "active"
        and (not r.until or r.until >= today)
        and any(t["key"] in keys for t in r.targets)
    ]


@never_cache
@login_required
@require_GET
def removed(request):
    if not views.permissions(request.user)["edit"]:
        raise PermissionDenied
    cards = (
        Contact.removed()
        .select_related("insurer", "branch")
        .order_by("-updated_at", "-pk")
    )
    return render(
        request,
        "address_book/removed.html",
        {"cards": Paginator(cards, 25).get_page(request.GET.get("page"))},
    )


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@csrf_protect
@transaction.atomic
def change(request, pk, restore=False):
    if not views.permissions(request.user)["edit"]:
        raise PermissionDenied
    post = request.method == "POST"
    cards = Contact.objects.all()
    if post:
        cards = cards.select_for_update()
    card = get_object_or_404(cards, pk=pk)
    if (card.status == "archived") != restore or (
        restore and not Contact.removed().filter(pk=pk).exists()
    ):
        if post:
            return views.stale()
        raise Http404
    if post:
        list(
            card.channels.select_for_update()
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    before = views.snapshot(card)
    action = "Восстановление контакта" if restore else Contact.REMOVED
    rules = affected_rules(before["channels"])
    sources = list(card.sources.order_by("pk").values_list("pk", "status"))
    signature = views.token([action, request.user.pk, pk, before, sources, rules])
    review = request.GET.get("origin") == "review" and not restore
    if not post:
        return render(
            request,
            "address_book/removal_confirm.html",
            {
                "card": card,
                "restore": restore,
                "signature": signature,
                "rule_count": len(rules),
                "review": review,
            },
        )
    if request.POST.get("version") != str(card.version) or not constant_time_compare(
        request.POST.get("signature", ""), signature
    ):
        return views.stale()

    card.status = "review" if restore else "archived"
    card.version += 1
    card.verified_at = None
    card.save(update_fields=["status", "version", "verified_at", "updated_at"])
    card.channels.filter(status="active").update(
        status="review",
        verified_at=None,
        version=F("version") + 1,
        updated_at=timezone.now(),
    )
    views.audit(
        request.user,
        action,
        {
            "before": before,
            "after": views.snapshot(card),
            "rules": rules,
        },
        card,
    )
    if restore:
        messages.success(
            request, "Контакт восстановлен. Проверьте его данные и правила переписки."
        )
        return views.home(tab="review", contact=pk)
    messages.success(
        request, "Контакт удалён. Его можно восстановить в разделе «Удалённые»."
    )
    return views.home(tab="review") if review else redirect("address_book:removed")
