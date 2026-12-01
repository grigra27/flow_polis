"""Подтверждённое удаление одной связи полиса со сводом ЗС."""
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .flow_permissions import FlowAccessDenied, explain_denial, require_access
from .models import FlowPolicyLink, Policy
from .services.flow_client import FlowError
from .services.flow_link_warnings import REASON_LIMIT, coverage_label
from .services.flow_unlink import unlink_policy_from_summary

logger = logging.getLogger(__name__)

CONSEQUENCE = (
    "Вы собираетесь удалить связь между полисом и сводом ЗС. "
    "Сам полис, его реквизиты, график платежей и комиссионное вознаграждение "
    "останутся без изменений. Соответствующая позиция оформления в своде будет освобождена."
)


def _link(policy_id, link_id):
    return get_object_or_404(
        FlowPolicyLink.objects.select_related(
            "source", "policy__insurer", "created_by"
        ),
        pk=link_id,
        policy_id=policy_id,
    )


def _context(policy, link, *, reason="", error=""):
    return {
        "policy": policy,
        "link": link,
        "reason": reason,
        "error": error,
        "reason_limit": REASON_LIMIT,
        "consequence": CONSEQUENCE,
        "coverage": coverage_label(policy),
        "back_url": reverse("policies:detail", args=[policy.pk]),
        "origin_label": (
            "Полис создан из этого свода"
            if link.created_from_summary
            else "Полис привязан к своду позднее"
        ),
    }


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@explain_denial
def unlink(request, pk, link_id):
    require_access(request.user, unlink=True)
    policy = get_object_or_404(
        Policy.objects.select_related("insurer", "insurance_type"), pk=pk
    )
    if request.method == "GET":
        return render(
            request,
            "policies/flow_unlink_confirm.html",
            _context(policy, _link(policy.pk, link_id)),
        )
    reason = request.POST.get("reason", "")
    try:
        event = unlink_policy_from_summary(
            policy_id=policy.pk,
            link_id=link_id,
            user=request.user,
            reason=reason,
        )
    except FlowAccessDenied:
        raise
    except FlowError as exc:
        status = getattr(exc, "status", 409)
        link = (
            FlowPolicyLink.objects.filter(pk=link_id, policy_id=policy.pk)
            .select_related("source", "policy__insurer", "created_by")
            .first()
        )
        if link is None:
            messages.warning(request, str(exc))
            return redirect("policies:detail", pk=policy.pk)
        return render(
            request,
            "policies/flow_unlink_confirm.html",
            _context(policy, link, reason=reason, error=str(exc)),
            status=status,
        )
    except Exception:
        logger.exception("Не удалось удалить связь %s полиса %s", link_id, policy.pk)
        link = (
            FlowPolicyLink.objects.filter(pk=link_id, policy_id=policy.pk)
            .select_related("source", "policy__insurer", "created_by")
            .first()
        )
        if link is None:
            raise Http404
        return render(
            request,
            "policies/flow_unlink_confirm.html",
            _context(
                policy,
                link,
                reason=reason,
                error="Не удалось удалить связь. Данные не изменены.",
            ),
            status=409,
        )
    messages.success(
        request,
        f"Связь со сводом № {event.summary_id} удалена. Полис не изменён.",
    )
    return redirect("policies:detail", pk=policy.pk)
