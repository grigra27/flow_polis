"""Проверка карточек контактов. Решения об адресатах сюда не входят."""
import re
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import OuterRef, Prefetch, Subquery
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.policies.services.policy_template import can_create_from_policy

from . import directions, views
from .contact_profile import serves_all
from .directory import profile_fields
from .models import Channel, Contact, SourceRecord
from .review_progress import SPECIAL, organization_key, progress
from .yonote_import import CLOSED, mark

LATER = "Уточнить позже"
CONFIRMED = "Подтверждение контакта"
FILTERS = {
    "all": "Все",
    "invoices": "Счета и взносы",
    "quick": "Без замечаний",
    "attention": "Требуют внимания",
    "later": LATER,
}
INVOICES = "Проверить работу со счетами или взносами"
WARNINGS = {
    "Проверить актуальность или замену": "Уточните, работает ли здесь сотрудник.",
    "Уточнить замещение": "Возможно, сотрудника временно замещают.",
    "Конфликт организаций": "В источниках разные организации.",
    "Уточнить страховщика": "Проверьте организацию.",
    "Уточнить имя или отдел": "Сверьте имя или название отдела.",
    "Расхождение или ошибка mailto": "Адрес в ссылке отличается от указанного в тексте.",
    "Проверить почту": "Сверьте написание почты с источником.",
    "Разобрать телефон или добавочный": "Проверьте номер и добавочный.",
    "Повтор адреса в выгрузке": "Проверьте, кому принадлежит общий адрес.",
    "Возможное совпадение в книге": "В книге может быть второй контакт с этими данными.",
    "Сверить новую версию с карточкой": "Сверьте изменения с источником.",
    "Дополнительные способы связи для проверки": "В источнике есть другие способы связи.",
    "Проверить личные данные": "Проверьте, какие сведения можно показать коллегам.",
}


def visibility_note(contact, sources, channels):
    if not contact.private and not any(ch.private for ch in channels):
        return ""
    flags = set(contact.flags)
    for source in sources:
        if (
            source.source == "yonote"
            and contact.source == "yonote"
            and source.batch == contact.batch
        ):
            flags.update(source.flags)
    for channel in channels:
        if not channel.private:
            continue
        channel.visibility_note = "Доступ к этому способу связи ограничен отдельно."
        if channel.source == "manual":
            channel.visibility_note = (
                "Для этого способа связи вручную ограничен доступ."
            )
        elif channel.source == "yonote":
            if (
                channel.kind == "email"
                and "Проверить почту" in flags
                and not valid_channel(channel)
            ):
                channel.visibility_note = (
                    "При импорте не удалось проверить формат адреса."
                )
            elif (
                channel.kind == "phone" and "Разобрать телефон или добавочный" in flags
            ):
                channel.visibility_note = (
                    "При импорте отмечена необходимость сверить номер и добавочный."
                )
    if not contact.private:
        return ""
    explanations = {
        **WARNINGS,
        "Проверить личные данные": "Проверьте, нет ли в записи личных сведений или ограничений на передачу данных.",
        "Уточнить договор по пометке раздела": "Уточните договор по пометке в источнике.",
    }
    reasons = [
        explanations[flag] for flag in CLOSED if flag in flags and flag in explanations
    ]
    if reasons:
        return "При импорте отмечено, что нужна проверка. " + " ".join(reasons)
    if contact.source == "manual":
        return "В карточке вручную ограничен доступ."
    return "В карточке ограничен доступ. Причина не указана."


def valid_channel(ch):
    if ch.kind == "email" and not ch.extension:
        try:
            validate_email(ch.value)
            return True
        except ValidationError:
            return False
    if ch.kind != "phone" or not re.fullmatch(r"\+?[0-9() .-]+", ch.value):
        return False
    digits = re.sub(r"\D", "", ch.value)
    return bool(
        re.fullmatch(r"(?:[78]?[3489][0-9]{9})", digits)
        and re.fullmatch(r"[0-9]{0,7}", ch.extension)
    )


def pending_sources():
    return SourceRecord.objects.filter(
        source="yonote", status__in=("review", "clarify")
    ).order_by("pk")


def check_card(c):
    flags = set(c.flags)
    for source in c.imports:
        flags.update(source.flags)
    c.needs_branch = (
        not serves_all(c) and "Территория без однозначного филиала" in flags
    )
    c.invoices = INVOICES in flags
    c.warnings = [text for flag, text in WARNINGS.items() if flag in flags]
    if any(s.status == "clarify" for s in c.imports):
        c.warnings.append("Ранее эту запись отложили для уточнения.")
    c.visible_channels = [ch for ch in c.channels.all() if ch.status != "archived"]
    c.eligible = []
    for ch in c.visible_channels:
        if ch.private:
            ch.reason = "Видят только редакторы"
        elif not valid_channel(ch):
            ch.reason = "Проверьте формат"
        elif ch.status in ("active", "review"):
            ch.reason = ""
            c.eligible.append(ch)
        else:
            ch.reason = "Требует проверки"
    c.blocked = ""
    if c.private:
        c.blocked = "Сначала проверьте данные и видимость карточки в редакторе."
    elif not (c.name.strip() or c.department.strip()) or not (
        c.insurer_id or c.branch_id or c.organization.strip()
    ):
        c.blocked = "Укажите имя или отдел и организацию."
    elif not c.eligible:
        c.blocked = "Укажите рабочий телефон или почту в редакторе."
    elif len(c.eligible) != len(c.visible_channels):
        c.warnings.append(
            "Скрытые и некорректные способы связи останутся без изменений."
        )
    c.attention = bool(c.warnings or c.blocked)
    return c


def queue_context(request, ctx):
    last = SourceRecord.objects.filter(
        contact_id=OuterRef("pk"), source="audit", data__action__in=[LATER, CONFIRMED]
    ).order_by("-pk")
    contacts = (
        Contact.objects.filter(status="review")
        .annotate(last_action=Subquery(last.values("data__action")[:1]))
        .select_related("insurer", "branch")
        .prefetch_related(
            "channels",
            "branches",
            Prefetch(
                "sources",
                queryset=pending_sources().only("contact_id", "status", "flags"),
                to_attr="imports",
            ),
        )
    )
    # The common index accepts only numeric insurer IDs. The review form
    # also offers the two groups without an insurer.
    org = request.GET.get("review_org")
    if org in SPECIAL:
        ctx["special_org"] = org
    elif org:
        pk = views.number(org)
        if pk not in ctx["companies"]:
            raise Http404
        ctx.update(insurer_id=pk, insurer=ctx["companies"][pk])
    for contact in contacts:
        contact.org_key = organization_key(contact)
        contact.later = contact.last_action == LATER
    progress(ctx, contacts)
    cards = []
    for contact in contacts:
        if ctx["review_scope"] and contact.org_key != ctx["review_scope"]:
            continue
        if (
            ctx["branch_id"]
            and not serves_all(contact)
            and ctx["branch"] not in contact.branches.all()
        ):
            continue
        check_card(contact)
        cards.append(contact)
    cards.sort(
        key=lambda c: (
            c.later,
            not c.invoices,
            c.attention,
            bool(c.blocked),
            c.name.casefold(),
            c.pk,
        )
    )
    groups = dict(
        all=cards,
        invoices=[c for c in cards if c.invoices],
        quick=[c for c in cards if not c.later and not c.attention],
        attention=[c for c in cards if c.attention],
        later=[c for c in cards if c.later],
    )
    key = request.GET.get("filter", "all")
    if key not in groups:
        key = "all"
    cards = groups[key]
    ctx.update(
        people=True,
        active_filter=key,
        filters=[(k, title, len(groups[k])) for k, title in FILTERS.items()],
        total=len(cards),
    )
    if not cards:
        return
    pk = views.number(request.GET.get("contact"))
    index = next((i for i, c in enumerate(cards) if c.pk == pk), 0)
    start = max(0, min(index - 3, len(cards) - 7))
    current = cards[index]
    nearby = cards[start : start + 7]
    for contact in nearby:
        contact.profile = profile_fields(contact, contact.visible_channels)
    ctx.update(
        card=current,
        areas=list(current.branches.all()),
        position=index + 1,
        nearby=nearby,
        previous=cards[index - 1] if len(cards) > 1 else None,
        following=cards[(index + 1) % len(cards)] if len(cards) > 1 else None,
    )
    # Only the displayed card needs the full source snapshot.
    current.imports = list(pending_sources().filter(contact=current))
    check_card(current)
    ctx["visibility_note"] = visibility_note(
        current, current.imports, current.visible_channels
    )
    prepare(request, ctx, current)


def prepare(request, ctx, c):
    if c.status != "review":
        return
    if not hasattr(c, "imports"):
        c.imports = list(pending_sources().filter(contact=c))
        check_card(c)
    last = (
        c.sources.filter(source="audit")
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
    )
    if directions.split(c.insurer_id):
        ctx["check_directions"] = directions.CHOICES
    state = [[s.pk, s.key, s.status, s.flags, s.data, s.raw] for s in c.imports]
    ctx.update(
        check=c,
        review_signature=views.token(
            ["confirm-contact", request.user.pk, mark(c), state, last]
        ),
    )


def return_url(params, contact_id=None):
    values = {"tab": "review"}
    if params.get("filter") in FILTERS:
        values["filter"] = params["filter"]
    if params.get("insurer"):
        values["insurer"] = views.number(params["insurer"])
    elif params.get("review_org") in SPECIAL:
        values["review_org"] = params["review_org"]
    elif params.get("review_org"):
        values["insurer"] = views.number(params["review_org"])
    if params.get("branch"):
        values["branch"] = views.number(params["branch"])
    if contact_id:
        values["contact"] = contact_id
    return reverse("address_book:index") + "?" + urlencode(values)


def activate(record, now, *, fields=()):
    record.status = "active"
    record.version += 1
    record.verified_at = now
    record.save(
        update_fields=["status", "version", "verified_at", "updated_at", *fields]
    )


@never_cache
@login_required
@require_POST
@transaction.atomic
def decide(request, pk):
    if not can_create_from_policy(request.user):
        raise PermissionDenied
    action = request.POST.get("action")
    if action not in ("confirm", "later"):
        return HttpResponse(status=400)
    # Match the source review lock order. Nothing is written before the snapshot check.
    sources = list(pending_sources().filter(contact_id=pk).select_for_update())
    c = (
        Contact.objects.select_for_update()
        .filter(pk=pk, status="review")
        .prefetch_related(
            "branches",
            Prefetch(
                "channels", queryset=Channel.objects.select_for_update().order_by("pk")
            ),
        )
        .first()
    )
    if not c:
        return views.stale()
    c.imports = sources
    check_card(c)
    ctx = {}
    prepare(request, ctx, c)
    if not constant_time_compare(
        request.POST.get("signature", ""), ctx["review_signature"]
    ):
        return views.stale()
    if action == "later":
        views.audit(request.user, LATER, {"version": c.version}, c)
        messages.success(
            request, "Карточка отложена. Она доступна в фильтре «Уточнить позже»."
        )
    else:
        if c.blocked:
            return HttpResponse("Сначала проверьте отмеченные сведения.", status=400)
        before = views.snapshot(c)
        now = timezone.now()
        fields = []
        if "directions" in request.POST or "choose_directions" in request.POST:
            chosen = request.POST.getlist("directions")
            if not ctx.get("check_directions") or not all(
                directions.known(k) for k in chosen
            ):
                return HttpResponse("Проверьте направления контакта.", status=400)
            c.directions = [code for code, _ in directions.CHOICES if code in chosen]
            fields.append("directions")
        activate(c, now, fields=fields)
        changed = []
        for channel in c.eligible:
            if channel.status == "review" or not channel.verified_at:
                activate(channel, now)
                changed.append(channel.pk)
        SourceRecord.objects.filter(pk__in=[s.pk for s in sources]).update(
            status="accepted"
        )
        views.audit(
            request.user,
            CONFIRMED,
            {
                "before": before,
                "after": views.snapshot(c),
                "channels": changed,
                "sources": [[s.pk, s.status] for s in sources],
            },
            c,
        )
        messages.success(
            request, "Контакт подтверждён. Получатели писем не изменились."
        )
    if request.POST.get("origin") == "contacts":
        return views.home(
            contact=c.pk,
            **{
                k: request.GET[k]
                for k in ("page", "search", "branch", "insurer", "manager", "kind")
                if k in request.GET
            }
        )
    return redirect(return_url(request.GET, views.number(request.POST.get("next"))))
