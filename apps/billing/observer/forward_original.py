"""DE-48A. One operator-authorized private draft. No send approval or delivery."""
import os
import time

from django.contrib.auth import get_user_model
from django.views.decorators.debug import sensitive_variables

from . import forward_projects as projects, one_invoice, pilot_letters as letters
from . import pilot_original as original
from .one_contract import Closed, HEX, fingerprint, need, sha
from .one_reply import Book

PREFIX = "forward_original_"
NOTICES = {
    "missing": "Оригинал счёта не приложен.",
    "unconfirmed": "Не удалось подтвердить создание черновика. Проверьте результат в Assistant. Не повторяйте операцию.",
    "draft": "В Assistant был создан личный черновик с одним проверенным PDF. Письмо не отправлено.",
    "stale": "После подготовки черновика данные изменились. Не используйте прежнюю версию. Проверьте её в Assistant.",
}


def _book(payment_id):
    need(type(payment_id) is int and payment_id > 0)
    key = one_invoice.signature(["forward-original-v1", payment_id])
    book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=key)))
    book.prefix = PREFIX
    return book


def _signed(book, phase, **values):
    return dict(
        values, signature=one_invoice.signature([book.parent, PREFIX, phase, values])
    )


def status(payment_id, project=None):
    """Read-only history. A stale or damaged marker never claims a current draft."""
    try:
        book = _book(payment_id)
        start, result = book.read("start"), book.read("result")
        if not start and not result:
            return "missing"
        need(start and result)
        need(
            start
            == _signed(
                book,
                "start",
                project=start["project"],
                plan=start["plan"],
                evidence=start["evidence"],
            )
        )
        need(
            result
            == _signed(
                book,
                "result",
                previous=start["signature"],
                file=result["file"],
                operation=result["operation"],
                draft=result["draft"],
            )
        )
        need(
            all(
                HEX.fullmatch(value)
                for row in (start, result)
                for value in row.values()
            )
        )
        if project is not None and start["project"] != project:
            return "stale"
        return "draft"
    except (Closed, OSError, KeyError, TypeError, ValueError):
        return "unconfirmed"


@sensitive_variables()
def snapshot(identity, cfg, policy, release, *, final=False):
    """Re-derive both signed checkpoints on each web call in a fresh DB snapshot."""
    gmail = letters.validate(cfg)
    payment_id = identity["payment_id"]
    need(cfg == letters.control("policy.json"))
    need(
        cfg["owner"] == identity["owner_id"]
        and cfg["forward"] == payment_id
        and cfg["request"] is None
    )
    need(
        set(policy) == {"gmail_sha256", "exclude"}
        and policy["gmail_sha256"] == cfg["gmail_sha256"]
    )
    excluded = policy["exclude"]
    need(
        type(excluded) is list
        and all(type(p) is int and p > 0 for p in excluded)
        and payment_id not in excluded
    )
    user = get_user_model().objects.get(pk=cfg["owner"])
    _, rows = original.one_case.observe_month(
        letters.forward_month(payment_id), payment_id=payment_id, show_cc=True
    )
    (row,) = rows
    (letter,) = row.letters
    need(letter.email.pk == identity["request_id"])
    target, parent, *_ = original.current(**identity)
    rule = projects.book_rules.resolve(row.payment, "forward")
    draft = dict(
        rule=rule,
        subject=row.task.build_alliance_letter_subject(),
        body=row.task.build_alliance_letter_text(),
    )
    project = projects.annotate(user, row, draft)
    need(draft["prepared"] and project and draft["pilot_to"])
    # Compare the exact text approved for Flow. Assistant adds the configured
    # owner's signature itself, so do not also copy the Flow signature.
    need(draft["body"].endswith(letters.SIGN_OFF))
    text = dict(
        subject=draft["subject"], body=draft["body"].removesuffix(letters.SIGN_OFF)
    )
    _, subject, body, _ = letters.project(cfg, "forward", preflight=True)
    need(
        text
        == dict(
            subject=letters.MARK + " " + subject,
            body=projects._envelope(cfg["gmail_sha256"], subject, body)["body"],
        )
    )
    # Leave room for the signed control fields inside the existing wire limits.
    import json

    need(len(json.dumps(text, separators=(",", ":")).encode()) < 60000)
    slot = letters.slot(cfg, "forward")
    book = _book(payment_id)
    legacy = Book(dict(ledger=letters.LEDGER, rule=dict(parent=slot)))
    path = original.receipt_path(payment_id, identity["request_id"])
    need(not os.path.lexists(path))
    if not final:
        need(legacy.unused() and book.unused())
    ticket = dict(
        op="pilot-original-v1",
        parent=parent,
        release=release,
        target=dict(
            target,
            mode="anchored",
            slot=slot,
            policy_hash=fingerprint(cfg),
            policy_until=cfg["until"],
            private=dict(
                project=project,
                key=book.parent,
                letter=fingerprint(text),
                gmail_sha256=sha(gmail),
                sender_sha256=cfg["sender_sha256"],
            ),
        ),
    )
    return ticket, text, book, legacy


def reservation(ticket, book, info):
    need(set(info) == {"case", "sha256", "proof", "until", "size", "ready_draft"})
    need(info["ready_draft"] is True and info["case"] == fingerprint(ticket))
    need(type(info["size"]) is int and 0 < info["size"] <= 4 << 20)
    need(type(info["until"]) is int and time.time() + 30 < info["until"])
    need(HEX.fullmatch(info["proof"]) and HEX.fullmatch(info["sha256"]))
    private = ticket["target"]["private"]
    need(private["key"] == book.parent)
    return _signed(
        book,
        "start",
        project=private["project"],
        plan=info["case"],
        evidence=fingerprint(info),
    )


def reserve(snapshot, info):
    ticket, text, book, legacy = snapshot
    start = reservation(ticket, book, info)
    need(legacy.unused() and book.unused())
    # Consume the same DE-29D slot. It cannot be used to obtain a DE-18D release.
    legacy.save("start", {"private_only": start["signature"]})
    book.save("start", start)
    return dict(
        action="pilot-import-private",
        case=start["plan"],
        evidence=start["evidence"],
        text=text,
    )


@sensitive_variables()
def finish(snapshot, cfg, identity, info, result):
    ticket, _, book, legacy = snapshot
    start = reservation(ticket, book, info)
    need(legacy.read("start") == {"private_only": start["signature"]})
    need(book.read("start") == start and book.read("result") is None)
    need(set(result) == {"end", "case", "evidence", "file", "created", "draft"})
    need(
        result["end"] is True
        and result["case"] == start["plan"]
        and result["evidence"] == start["evidence"]
    )
    meta = result["file"]
    need(meta["sha256"] == info["sha256"] and meta["size"] == info["size"])
    deadline = min(info["until"], cfg["until"])
    target, parent, *_ = original.current(**identity)
    need(
        parent == ticket["parent"]
        and all(ticket["target"][k] == v for k, v in target.items())
    )
    original.store_receipt(
        identity, target, meta, deadline, start["evidence"], fingerprint(cfg)
    )
    gmail = letters.validate(cfg)
    _, args, files = letters.compose(cfg, "forward", gmail)
    need(
        files[0]["id"] == meta["attachment_id"] and files[0]["sha256"] == info["sha256"]
    )
    call = letters.check_draft(
        cfg, args, files, result["created"], result["draft"], private=True
    )
    need(
        time.time() < min(deadline, meta["expires_at"])
        and letters.control("policy.json") == cfg
    )
    book.save(
        "result",
        _signed(
            book,
            "result",
            previous=start["signature"],
            file=meta["sha256"],
            operation=sha(call["operation_id"]),
            draft=fingerprint(result["draft"]),
        ),
    )
    need(status(identity["payment_id"], start["project"]) == "draft")
    return {"confirmed": True}
