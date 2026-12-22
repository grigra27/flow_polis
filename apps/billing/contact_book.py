"""One directory lookup shared by the manual and Billy cards. Never sends mail."""
from datetime import date

from django.core import signing
from django.core.exceptions import ValidationError
from django.utils.crypto import constant_time_compare

from apps.communications.models import OutboundEmail
from .contact_history import KINDS, fingerprint
from .models import BillingPeriod, BillingTask

SALT = "billing.contact_pick.v1"


def scope(task, purpose):
    p = task.payment_schedule
    policy = p.policy
    return dict(
        purpose=purpose,
        insurer_id=policy.insurer_id,
        branch_id=policy.branch_id,
        manager_id=policy.leasing_manager_id,
        payment_id=p.pk,
    )


def blocker(task, purpose, user, pick):
    p = task.payment_schedule
    if (
        not task.is_actual
        or task.period.status != BillingPeriod.STATUS_ACTIVE
        or not p.policy.broker_participation
        or not p.policy.policy_active
        or not p.policy.dfa_active
        or p.paid_date
        or p.alliance_paid
        or task.sent_to_leasing_at
    ):
        return "Проверьте актуальность взноса и историю передачи."
    kind = next(k for k, v in KINDS.items() if v == purpose)
    if OutboundEmail.objects.for_object(task).filter(kind=kind).exists():
        return "Уже есть исходящее письмо или попытка. Сначала проверьте историю."
    if purpose == "request":
        if (
            task.requested_at
            or task.status != BillingTask.STATUS_TO_REQUEST
            or task.comment.strip()
        ):
            return "Проверьте, не был ли запрос уже отправлен."
        from .observer.addresses import groups

        for g in groups(date(task.period.year, task.period.month, 1), user, p.pk):
            for item in g["items"]:
                if item["pk"] != p.pk:
                    continue
                if item["excluded"] or item["issues"]:
                    return "В группе взносов есть исключение. Требуется сверка."
                if item.get("address") and [x.casefold() for x in pick["to"]] != [
                    item["address"].casefold()
                ]:
                    return "Выбор по группе отличается от правила. Уточните получателя."
    elif task.status != BillingTask.STATUS_REQUESTED or not task.requested_at:
        return "Сначала проверьте исходный запрос счёта."
    if purpose == "forward" and not pick["cc"]:
        return "Уточните адрес копии для передачи счёта."
    if purpose != "forward" and pick["cc"]:
        return "В этой форме нет поля копии. Не переносите её в «Кому»."
    if not pick["to"]:
        return "Нужен адрес получателя."
    return ""


def lookup(task, purpose, user):
    from apps.address_book.services import suggest

    result = dict(suggest(**scope(task, purpose)))
    if result["ready"]:
        result["warning"] = blocker(task, purpose, user, result)
        if not result["warning"]:
            result["ticket"] = signing.dumps(
                fingerprint(
                    [
                        user.pk,
                        task.pk,
                        str(task.updated_at),
                        scope(task, purpose),
                        result["rule_id"],
                        result["version"],
                        result["to"],
                        result["cc"],
                    ]
                ),
                salt=SALT,
            )
    return result


def snapshot(request, task, payload):
    purpose = KINDS.get(payload["kind"])
    if not purpose:
        return
    data = dict(
        **scope(task, purpose),
        task=task.pk,
        mode="manual",
        to=list(payload["to"]),
        cc=list(payload.get("cc") or []),
        rule_id=None,
        version=None
    )
    ticket = request.POST.get("address_pick")
    if ticket:
        try:
            current = lookup(task, purpose, request.user)
            checked = signing.loads(ticket, salt=SALT, max_age=3600)
            if (
                not current.get("ticket")
                or data["to"] != current["to"]
                or data["cc"] != current["cc"]
                or not constant_time_compare(
                    checked, signing.loads(current["ticket"], salt=SALT)
                )
            ):
                raise ValueError()
        except (signing.BadSignature, TypeError, ValueError, KeyError):
            raise ValidationError(
                "Данные изменились. Ещё раз проверьте адреса и историю взноса."
            ) from None
        data.update(mode="book", rule_id=current["rule_id"], version=current["version"])
    payload["metadata"]["address_book"] = data
