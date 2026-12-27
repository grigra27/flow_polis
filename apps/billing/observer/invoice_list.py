"""Only categorical results leave the signed receipt reader."""
import os

from django.views.decorators.debug import sensitive_variables

from . import one_case, one_invoice
from .one_contract import sha
from .service import observe_month


def label(result):
    status = result.get("status")
    if status == "absent":
        return "Прямого ответа пока нет", "draft"
    if status == "preliminary":
        if result["equal"]:
            return "Предварительно совпадает", "requested"
        return "Расхождение", "conflict"
    if status == "same":
        return "Предварительно совпадает", "requested"
    if status == "different":
        return "Расхождение", "conflict"
    if (
        status in ("review", "denied")
        or result.get("detail") == "uncertain"
        or not status
    ):
        return "Не завершена", "queued"
    return "Ручная проверка", "gap"


def display_result(row, result):
    """Keep the already disclosed categories only. Never retain the receipt."""
    row.invoice_label, row.invoice_tone = label(result)
    if row.invoice_tone == "conflict":
        # Принятое решение не должно перейти на другой результат сверки.
        row.invoice_revision = one_invoice.signature(
            [
                result.get("bill"),
                result.get("plan"),
                result.get("when"),
                result.get("status"),
            ]
        )
    row.invoice_status = result.get("status")
    row.invoice_detail = result.get("detail")
    if result.get("project_review"):
        row.invoice_label, row.invoice_tone = "Проверьте оригинал", "gap"
        row.invoice_detail = "project_review"


@sensitive_variables()
def annotate_page(request, month, period, page):
    if not os.environ.get(one_case.ENV) or not period or not request.is_secure():
        return
    try:
        base = dict(
            owner=request.user.pk, period=period.code, ledger=one_invoice.LEDGER
        )
        flow = "https://" + request.get_host()
        one_case.identity(request, dict(base, rule={"flow": flow}))
    except Exception:
        return

    candidates = {r.payment.pk: r for r in page if len(r.letters) == 1}
    if not candidates:
        return
    current, rows = observe_month(
        month, snapshot_ids=candidates, show_cc=True, show_files=True
    )
    unchecked = []
    verified_owner = False
    for row in rows:
        target = candidates[row.payment.pk]
        if (
            len(row.letters) != 1
            or row.letters[0].email.pk != target.letters[0].email.pk
        ):
            continue
        try:
            parent = sha(row.letters[0].email.message_id)
            cfg = dict(
                base, payment=row.payment.pk, rule={"flow": flow, "parent": parent}
            )
            result = one_invoice.verified_result(
                request, row, current, cfg, page_snapshot=True
            )
        except Exception:
            # Invalid signature, wrong audience or inaccessible ledger: disclose nothing.
            continue
        if result is None:
            unchecked.append(target)
        else:
            verified_owner = True
            from .handover import advise

            display_result(target, result)
            advise(target, result, month)

    # An unrelated superuser must not infer ledger membership from missing badges.
    if not verified_owner:
        try:
            one_case.owner(request.user, one_case.config())
        except Exception:
            return
    for target in unchecked:
        target.invoice_label, target.invoice_tone = "Нет проверки", "none"
