"""DE-16. Only signed, fresh DE-13 exceptions. No networking or mail in Django."""
import base64
import json
import re
import time
from decimal import Decimal
from uuid import UUID, uuid4

from . import invoice_amount as rules
from .one_contract import fingerprint, need
from .one_invoice import signature

KINDS = ("conflict", "withdrawal")
SENSITIVE = re.compile(
    r"@|://|www\.|\b(?:парол|ключ|секрет|токен|логин|код доступа|авторизац|инн|кпп|бик|банк|реквизит|"
    r"паспорт|телефон|подпис[ьи]|код подтверждения|сесси|token|key|bearer|secret|cookie|password|pin)|"
    r"[a-z]{3,}|[0-9]{10}|[^а-яёa-z0-9 №#.,:!?()«»/₽%+−–—-]",
    re.I,
)
CONTEXT = re.compile(
    r"\b(?:предыдущ|прежн|стар|нов|вместо|взамен|уточн|исправ|действу|актуал|направл|отправл|примен|оплат|оплач|платеж|замен|перевыстав)"
)
DOUBT = re.compile(
    r"\b(?:возможно|уточни\w*|если|какой|какого|какому|действителен ли|не (?:отозван|отменен|аннулирован))\b|\?"
)


def fragments(kind, body, document, policy, plan):
    """Only strict invoices with a policy match and a readable, unique total."""
    pdf, mail = map(rules.normalized, (document, body))
    checked = rules.compare("", document, policy, plan)
    if checked["status"] not in ("same", "different") or rules.CURRENCY.search(mail):
        return
    bill = checked["bill"]
    lines = []
    for raw in mail.splitlines():
        line = raw.strip()
        if not line or line.startswith((">", "от:", "from:", "-----")):
            if line:
                break
            continue
        if (
            rules.SIGNAL.search(line)
            or rules.REVIEW.search(line)
            or rules.TOTAL.search(line)
            or CONTEXT.search(line)
        ):
            if len(line) > 250 or SENSITIVE.search(line):
                return
            lines.append(line)
    text = " ".join(lines)
    if not 1 <= len(lines) <= 3 or len(text) > 400:
        return
    # A status override by DE-13 can mask policy_missing or policy_other.
    expected = rules.normalized(str(policy)).strip()
    for value in (pdf, mail):
        for mark in re.findall(
            r"\bполис(?:у|а|ом)?(?: страхования)? *(?:no|n|№|#|:) *([\w./-]*\d[\w./-]*)",
            value,
        ):
            if mark.rstrip(".") != expected:
                return
    if kind == "conflict":
        if not CONTEXT.search(text) or not any(
            rules.total(line) not in (None, bill) for line in lines
        ):
            return
    elif kind == "withdrawal":
        if not (rules.withdrawal(text) or rules.REVIEW.search(text)):
            return
        if not (
            DOUBT.search(text)
            or (
                re.search(r"\b(?:прежн|стар|предыдущ)", text)
                and re.search(r"\b(?:нов|друг|взамен|исправ)", text)
            )
        ):
            return
    else:
        return
    # Project just the invoice designation and total, never the PDF or policy.
    heading = re.search(
        r"(?m)^ *счет(?: на оплату)? *(?:no|n|№|#|:) *([0-9]{1,9})(?![\w/-])", pdf
    )
    if not heading:
        return
    return dict(
        reply=text,
        document=f"Счёт № {heading[1]}. Итого к оплате {bill//100},{bill%100:02d} руб.",
        schedule={"amount_rub": float(plan)},
    )


def _save(book, stage, data):
    record = dict(data, signature=signature(data))
    need(len(json.dumps(record, separators=(",", ":")).encode()) <= 1024)
    book.save(stage, record)
    need(book.read(stage) == record)
    return record


def _read(book, stage):
    row = book.read(stage)
    if row is not None:
        raw = dict(row)
        need(raw.pop("signature") == signature(raw))
    return row


def _eligible(record):
    return (
        record.get("status") in KINDS
        and record["detail"] == record["status"]
        and record["pdf"] == "strict"
        and record["step"] == "result"
    )


def reserve(book, record, response, policy, plan, until):
    if not _eligible(record):
        return
    now = int(time.time())
    need(0 <= time.time() - record["at"] < 60 and until > now + 125)
    parts = fragments(
        record["status"], response["body"], response["invoice"], policy, plan
    )
    if not parts:
        return
    uid = str(uuid4())
    task = dict(id=uid, version=1, mode="REVIEW", **parts)
    book.prefix = "de16_"
    need(book.read("result") is None)
    start = _save(
        book,
        "probe",
        dict(
            id=uid,
            version=1,
            previous=fingerprint(record),
            payload=fingerprint(task),
            until=now + 110,
            plan=int(plan * 100),
            bill=rules.total(rules.normalized(response["invoice"])),
        ),
    )
    return dict(task=task, until=start["until"], binding=fingerprint(start))


def _start(book, record):
    book.prefix = "de16_"
    row = _read(book, "probe")
    if row:
        need(row["previous"] == fingerprint(record) and row["version"] == 1)
    return row


def accept(book, record, answer):
    need(_eligible(record))
    start = _start(book, record)
    need(start and time.time() < start["until"])
    need(
        set(answer) == {"binding", "ack", "result"}
        and answer["binding"] == fingerprint(start)
    )
    ack, result = answer["ack"], answer["result"]
    receipt = ack["receipt"]
    need(str(UUID(receipt, version=4)) == receipt)
    need(
        ack
        == dict(
            id=start["id"],
            version=1,
            receipt=receipt,
            origin="remote_mcp",
            accepted=True,
        )
    )
    need(ack["accepted"] is True and type(ack["version"]) is int)
    need(
        set(result)
        == {
            "id",
            "version",
            "classification",
            "amount_rub",
            "mismatch",
            "human_review",
            "reason",
        }
    )
    need(
        result["id"] == start["id"]
        and type(result["version"]) is int
        and result["version"] == 1
    )
    need(
        result["human_review"] is True
        and result["classification"] in ("invoice", "unclear", "amendment")
    )
    amount = result["amount_rub"]
    if amount is None:
        need(result["mismatch"] is None)
    else:
        need(
            type(amount) in (int, float)
            and Decimal(str(amount)) == Decimal(start["bill"]) / 100
        )
        need(result["mismatch"] is (start["bill"] != start["plan"]))
    reason = result["reason"]
    need(type(reason) is str and 1 <= len(reason.strip()) <= len(reason) <= 160)
    need(
        reason.isprintable()
        and not SENSITIVE.search(reason)
        and re.search("[а-яА-Я]", reason)
    )
    _save(
        book,
        "result",
        dict(
            previous=fingerprint(start),
            receipt=receipt,
            origin="remote_mcp",
            reason=base64.b64encode(reason.encode()).decode(),
            at=int(time.time()),
            response=fingerprint(answer),
        ),
    )


def display(book, record):
    if not _eligible(record):
        return
    try:
        start = _start(book, record)
        if not start:
            return
        row = _read(book, "result")
        if not row and time.time() < start["until"]:
            return {"waiting": True}
        need(
            row
            and row["previous"] == fingerprint(start)
            and row["origin"] == "remote_mcp"
        )
        need(record["at"] - 1 <= row["at"] < start["until"])
        return dict(
            reason=base64.b64decode(row["reason"], validate=True).decode(),
            receipt=row["receipt"],
            version=start["version"],
        )
    except Exception:
        return {"stopped": True}
