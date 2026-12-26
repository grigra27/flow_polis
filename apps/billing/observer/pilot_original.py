"""One short-lived, signed attachment receipt. No mailbox and no writes to Book."""
import hmac
import os
import re
import stat
import time
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.views.decorators.debug import sensitive_variables

from ..models import BillingTaskEvent
from . import one_case, one_invoice
from .one_contract import HEX, fingerprint, need, sha, strict
from .one_reply import Book

RECEIPT = Path("/tmp/billy-pilot-original-v2")
PROFILE = "personal_chatgpt"


def receipt_path(payment_id, request_id):
    need(all(type(i) is int and i > 0 for i in (payment_id, request_id)))
    return RECEIPT.with_name(RECEIPT.name + "-" + fingerprint([payment_id, request_id]))


@sensitive_variables()
def current(payment_id, request_id, owner_id, source, owner_tag):
    need(settings.DIGITAL_EMPLOYEES_ENABLED and HEX.fullmatch(source))
    need(
        all(
            type(v) is int and 0 < v < 2**63
            for v in (payment_id, request_id, owner_id)
        )
    )
    need(
        hmac.compare_digest(
            owner_tag, one_invoice.signature(["DE12B", owner_id, source])
        )
    )
    one_case.owner(get_user_model().objects.get(pk=owner_id), {"owner": owner_id})
    from .pilot_letters import forward_month, project

    month = forward_month(payment_id)
    period, rows = one_case.observe_month(month, payment_id=payment_id, show_cc=True)
    (row,) = rows
    (letter,) = row.letters
    m, p = letter.email, row.payment
    need(
        m.pk == request_id
        and p.pk == payment_id
        and period.code == month.strftime("%Y-%m")
    )
    need(not row.task.comment and p.policy.dfa_active)
    recipient = one_case.recipient_binding(m)
    rule = dict(source=source, parent=sha(m.message_id))
    cfg = dict(
        owner=owner_id,
        payment=p.pk,
        policy=p.policy_id,
        branch=p.policy.branch_id,
        insurer=p.policy.insurer_id,
        task=row.task.pk,
        mail=m.pk,
        recipient=recipient,
        period=period.code,
        ledger=one_invoice.LEDGER,
        rule=rule,
    )
    book = Book(cfg)
    audience = one_invoice.signature(
        [owner_id, "polis.insflow.ru", payment_id, period.code, rule["parent"]]
    )
    rec, view = one_invoice.batch_result(book, audience)
    need(rec and rec["source"] == source and rec["status"] == "preliminary")
    rule["revision"] = rec["revision"]
    _, parent, plan, policy = one_case.row_snapshot(cfg, row, period, details=True)
    need(not any(e.event_type == BillingTaskEvent.EVENT_SYNCED for e in row.events))
    need(
        view["equal"]
        and rec["bill"] == rec["plan"] == plan * 100
        and rec["detail"] == "clear"
    )
    steps = {
        "invoice_batch_" + step for step in ("start", "probe", "callback", "result")
    }
    if book.prefix == "invoice_late_":
        steps.update(s.replace("batch", "late") for s in list(steps))
    need(
        {f.name for f in book.base.glob(book.parent + ".*")}
        == {book.parent + "." + s for s in steps}
    )
    target = dict(
        case=fingerprint(cfg),
        draft_hash=fingerprint(
            project(
                {"owner": owner_id, "forward": payment_id}, "forward", preflight=True
            )
        ),
        rule=rule,
        receipt=fingerprint(rec),
        order=rec["order"],
        audience=audience,
        method=rec["pdf"],
        bill=rec["bill"],
        at=rec["at"],
    )
    return target, parent, plan, policy


def validate_file(meta):
    need(meta["profile"] == PROFILE and meta["filename"] == "invoice.pdf")
    need(
        HEX.fullmatch(meta["sha256"])
        and re.fullmatch(r"[A-Za-z0-9_-]{24}", meta["attachment_id"])
    )
    need(type(meta["size"]) is int and 0 < meta["size"] <= 4 << 20)
    need(type(meta["expires_at"]) is int and time.time() < meta["expires_at"])


def active_policy(identity):
    from . import pilot_letters

    cfg = pilot_letters.control("policy.json")
    pilot_letters.validate(cfg)
    need(
        cfg["owner"] == identity["owner_id"]
        and cfg["forward"] == identity["payment_id"]
    )
    return fingerprint(cfg)


def seal(identity, target, meta, deadline, *, evidence):
    need(type(evidence) is str and HEX.fullmatch(evidence))
    validate_file(meta)
    issued = int(time.time())
    need(issued < deadline <= issued + 1800)
    payload = dict(
        identity=identity,
        target=target,
        file=meta,
        issued=issued,
        until=deadline,
        policy_hash=active_policy(identity),
        evidence=evidence,
    )
    return {
        "data": payload,
        "signature": one_invoice.signature(["pilot-original-v2", payload]),
    }


@sensitive_variables()
def verified_original(*, payment_id: int, request_id: int):
    """Called by the approved pilot only. Fail closed without disclosing a reason."""
    try:
        with os.fdopen(
            os.open(
                receipt_path(payment_id, request_id),
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            ),
            "rb",
        ) as f:
            st = os.fstat(f.fileno())
            need(
                stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
                and st.st_uid == os.geteuid()
            )
            need(stat.S_IMODE(st.st_mode) == 0o600 and 0 < st.st_size < 4096)
            envelope = strict(f.read(4096))
        payload = envelope["data"]
        need(
            hmac.compare_digest(
                envelope["signature"],
                one_invoice.signature(["pilot-original-v2", payload]),
            )
        )
        need(
            payload["issued"]
            <= time.time()
            < payload["until"]
            <= payload["issued"] + 1800
        )
        need(HEX.fullmatch(payload["evidence"]))
        identity = payload["identity"]
        need(type(payment_id) is int and type(request_id) is int)
        need(
            identity["payment_id"] == payment_id
            and identity["request_id"] == request_id
        )
        need(active_policy(identity) == payload["policy_hash"])
        target, *_ = current(**identity)
        need(target == payload["target"])
        meta = payload["file"]
        validate_file(meta)
        return dict(
            payment_id=payment_id,
            request_id=request_id,
            verified=True,
            **{k: meta[k] for k in ("sha256", "size", "filename", "attachment_id")},
        )
    except Exception:
        return None


def store_receipt(identity, target, meta, deadline, evidence, policy_hash):
    """Persist exactly one short-lived DE-29D receipt after a protected import."""
    import json

    path = receipt_path(identity["payment_id"], identity["request_id"])
    envelope = seal(identity, target, meta, deadline, evidence=evidence)
    need(envelope["data"]["policy_hash"] == policy_hash)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(json.dumps(envelope, separators=(",", ":")).encode())
        f.flush()
        os.fsync(f.fileno())
