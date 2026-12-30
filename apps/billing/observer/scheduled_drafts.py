"""Gmail-only private request drafts. Called by the existing server runner, never by GET."""
from django.utils import timezone

from . import daily, followup_drafts, handover, one_case, one_invoice, pilot_letters
from .one_contract import Closed, HEX, fingerprint, need
from .one_reply import Book


def _book(payment):
    # One immutable claim per payment, independent of a rule, body or release change.
    need(type(payment) is int and payment > 0)
    key = fingerprint(["DE35-request-v1", payment])
    book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=key)))
    book.prefix = "owner_draft_"
    return book


def _read(book, stage):
    saved = book.read(stage)
    if saved is not None:
        tag = saved.pop("signature")
        need(saved["case"] == book.parent and saved["stage"] == stage)
        need(tag == one_invoice.signature(saved))
    return saved


def _save(book, stage, revision, **data):
    item = dict(case=book.parent, stage=stage, revision=revision, **data)
    book.save(stage, dict(item, signature=one_invoice.signature(item)))
    need(item == _read(book, stage))


def state(book, revision):
    start, result = _read(book, "start"), _read(book, "result")
    if not start and not result:
        return "new"
    if not start or start["revision"] != revision:
        return "changed"
    if not result or result["revision"] != revision:
        return "unknown"
    return "created"


def label(payment, revision):
    try:
        status = state(_book(payment), revision)
    except Exception:
        status = "unknown"
    return {
        "new": "",
        "created": "Билли создал черновик для директора. Статус отправки доступен в Assistant.",
        "changed": "Данные изменились. Сверьте прежний черновик в Assistant. Повторная подготовка остановлена.",
        "unknown": "Создание черновика не подтверждено. Проверьте Assistant перед повтором.",
    }[status]


def run(mode, user, policy, target=None):
    """Selection and reservation must be separate fresh read-only snapshots."""
    one_case.owner(user, dict(owner=user.pk))
    need(handover.enabled())
    need(set(policy) == {"gmail_sha256", "exclude"})
    need(HEX.fullmatch(policy["gmail_sha256"]))
    need(
        type(policy["exclude"]) is list
        and all(type(x) is int and x > 0 for x in policy["exclude"])
    )
    pilot_letters.director(policy["gmail_sha256"])
    today = timezone.localdate()
    if mode == "draft_result":
        need(set(target) == {"payment", "revision", "receipt"})
        need(all(HEX.fullmatch(target[k]) for k in ("revision", "receipt")))
        book = _book(target["payment"])
        claim = _read(book, "start")
        need(
            claim
            and claim["revision"] == target["revision"]
            and claim["gmail"] == policy["gmail_sha256"]
        )
        _save(book, "result", target["revision"], receipt=target["receipt"])
        return {"confirmed": True}
    # Both list and reserve rebuild the exact request. Follow-ups have their
    # own signed decision. Keep unknown / changed claims visible even when the
    # old approval no longer applies, but never offer them for a second send.
    from .approval import accepted

    requests = {}
    daily.projects(today, user, collect=requests)
    pending = {pk: (rev, body) for pk, (rev, body, _) in requests.items()}

    def approved(pk):
        return pk not in requests or accepted(pk, "request", requests[pk][2])

    held = followup_drafts.collect(today, user, policy["exclude"], pending)
    if mode == "draft_list":
        ready = []
        for payment, (revision, draft) in pending.items():
            if payment in policy["exclude"]:
                continue
            status = state(_book(payment), revision)
            if status == "created":
                continue
            try:
                pilot_letters.staff_letter(draft, "request")
            except Closed:
                held += 1
                continue
            if status == "new":
                if approved(payment):
                    ready.append(dict(payment=payment, revision=revision))
            else:
                held += 1
        return dict(ready=ready, held=held)
    need(mode == "draft_reserve" and set(target) == {"payment", "revision"})
    payment = target["payment"]
    if payment not in pending or payment in policy["exclude"]:
        return {}
    revision, draft = pending[payment]
    book = _book(payment)
    if (
        target["revision"] != revision
        or state(book, revision) != "new"
        or not approved(payment)
    ):
        return {}
    data = dict(case=book.parent, **pilot_letters.staff_letter(draft, "request"))
    need(timezone.localdate() == today and book.unused())
    # A lost reply, process death or profile change cannot reopen this case.
    _save(book, "start", revision, gmail=policy["gmail_sha256"])
    return data
