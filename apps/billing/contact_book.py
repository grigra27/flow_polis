"""One directory lookup shared by the manual and Billy cards. Never sends mail."""
from datetime import date

from django.core import signing
from django.core.exceptions import ValidationError
from django.utils.crypto import constant_time_compare

from apps.address_book import directions
from apps.communications.models import OutboundEmail
from .contact_history import KINDS, fingerprint
from .models import BillingPeriod, BillingTask

SALT = "billing.contact_pick.v1"


def scope(task, purpose):
    p = task.payment_schedule
    policy = p.policy
    params = dict(
        purpose=purpose,
        insurer_id=policy.insurer_id,
        branch_id=policy.branch_id,
        manager_id=policy.leasing_manager_id,
        payment_id=p.pk,
    )
    if purpose == "request":
        direction = directions.for_policy(policy)
        if direction:
            params.update(direction=direction)
    return params


def binding(task, params):
    if not params.get("direction"):
        return {}
    policy = task.payment_schedule.policy
    return dict(policy_id=policy.pk, insurance_type_id=policy.insurance_type_id)


def check_retry(task, email):
    """A retry reuses frozen recipients. Never silently address a changed policy."""
    if KINDS.get(email.kind) != "request":
        return
    saved = (email.metadata or {}).get("address_book")
    if not isinstance(saved, dict):
        saved = {}
    params = scope(task, "request")
    if not params.get("direction") and not saved.get("direction"):
        return
    unchanged = (
        all(saved.get(k) == v for k, v in {**params, **binding(task, params)}.items())
        and saved.get("task") == task.pk
        and saved.get("to") == email.to_addresses
        and saved.get("cc") == email.cc_addresses
    )
    if unchanged and saved.get("mode") == "book":
        from apps.address_book.services import suggest

        rule = suggest(**params)
        unchanged = rule["ready"] and all(
            rule[k] == saved.get(k) for k in ("rule_id", "version", "to", "cc")
        )
    if not unchanged or saved.get("mode") not in ("manual", "book"):
        raise ValidationError(
            "Перепроверьте полис и адреса. Подготовьте запрос заново."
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
    if purpose == "forward" and not pick["cc"] and not pick.get("backup_in_to"):
        return "Уточните адрес копии для передачи счёта."
    if purpose != "forward" and pick["cc"]:
        return "В этой форме нет поля копии. Не переносите её в «Кому»."
    if not pick["to"]:
        return "Нужен адрес получателя."
    return ""


def lookup(task, purpose, user):
    from apps.address_book.services import suggest

    params = scope(task, purpose)
    result = dict(suggest(**params))
    if params.get("direction"):
        result.update(
            direction=params["direction"],
            direction_label=directions.label(params["direction"]),
        )
    if result["ready"]:
        result["warning"] = blocker(task, purpose, user, result)
        if not result["warning"]:
            result["ticket"] = signing.dumps(
                fingerprint(
                    [
                        user.pk,
                        task.pk,
                        str(task.updated_at),
                        {**params, **binding(task, params)},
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
    params = scope(task, purpose)
    data = dict(
        **params,
        **binding(task, params),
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
            if (
                params.get("direction")
                and not BillingTask.objects.filter(
                    pk=task.pk,
                    payment_schedule_id=params["payment_id"],
                    payment_schedule__policy_id=data["policy_id"],
                    payment_schedule__policy__insurance_type_id=data[
                        "insurance_type_id"
                    ],
                ).exists()
            ):
                raise ValueError()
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
    if purpose == "request" and ticket:
        freeze_request(task, payload, data)
    else:
        payload["metadata"].pop("billing_request_v1", None)


def request_evidence(task, subject, saved):
    """Bind the approved roles and rule to this exact payment, independent of later edits."""
    from django.utils.crypto import salted_hmac

    p = task.payment_schedule
    details = dict(
        policy_id=p.policy_id,
        insurance_type_id=p.policy.insurance_type_id,
        amount=format(p.amount, ".2f"),
        due_date=p.due_date.isoformat(),
        year=p.year_number,
        installment=p.installment_number,
        subject=subject,
    )
    details["signature"] = salted_hmac(
        "billing.request.snapshot.v1",
        fingerprint([saved, details]),
        algorithm="sha256",
    ).hexdigest()
    return details


def freeze_request(task, payload, book):
    """Only after checking the exact rule (ticket or approved request). No dispatch."""
    saved = {
        **scope(task, "request"),
        "mode": "book",
        "evidence": 1,
        "task": task.pk,
        "to": list(payload["to"]),
        "cc": list(payload.get("cc") or []),
        "rule_id": book["rule_id"],
        "version": book["version"],
    }
    saved.update(binding(task, saved))
    if (
        KINDS.get(payload["kind"]) != "request"
        or saved["to"] != book["to"]
        or saved["cc"] != book["cc"]
        or not all(
            type(saved[k]) is int and saved[k] > 0 for k in ("rule_id", "version")
        )
    ):
        raise ValidationError("Перепроверьте правило и получателей запроса.")
    payload["metadata"].update(
        address_book=saved,
        billing_request_v1=request_evidence(task, payload["subject"], saved),
    )
