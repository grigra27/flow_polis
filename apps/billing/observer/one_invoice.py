"""Owner-only second operation. Preserve all DE-08 reservations byte for byte."""
import hmac
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from . import one_case
from .one_contract import HEX, fingerprint, need, sha
from .invoice_amount import compare

LEDGER = "/var/lib/flow-one-reply"
PRIOR = ("start", "resume", "callback", "probe", "result")
PDF_REASON = {
    "ocr_unavailable": "Распознавание скана недоступно.",
    "encrypted": "PDF зашифрован.",
    "no_extractable_text": "Не удалось получить текст даже при распознавании.",
    "document_limit": "Превышено ограничение на обработку PDF.",
    "parser_isolation_unavailable": "Не удалось безопасно открыть PDF.",
    "invalid_document": "Не удалось разобрать структуру или кодировку PDF.",
    "parser_timeout": "Истекло время обработки PDF.",
    "parser_unavailable": "Обработчик PDF недоступен.",
    "parser_busy": "Обработчик PDF занят.",
    "format_mismatch": "Формат файла не подтверждён.",
    "other": "Текст PDF не подтверждён.",
}
LABELS = {
    "preliminary": "Сумма предварительная. Сверьте её с оригиналом вручную.",
    "same": "Сумма счёта совпадает с графиком. Сверьте реквизиты перед оплатой.",
    "different": "Сумма счёта отличается от графика. Проверьте расхождение со страховщиком.",
    "document": "Один счёт не подтверждён. Проверьте документ вручную.",
    "withdrawal": "Есть признаки отмены, замены или исправления. Не используйте счёт до ручной проверки.",
    "amount": "Не удалось однозначно выделить сумму к оплате. Проверьте счёт вручную.",
    "policy": "Номер полиса в документе не подтверждён однозначно. Нужна ручная проверка.",
    "currency": "Валюта не подтверждена. Сверьте документ вручную.",
    "conflict": "Суммы в документе или письме противоречат друг другу. Нужна ручная проверка.",
    "denied": "Согласие не дано. Тексты не получены.",
    "oversize": "Превышен безопасный объём передачи текста. Проверьте счёт вручную.",
    "document_unavailable": "Нет подтверждённого текста PDF. Проверьте документ вручную.",
    "unconfirmed": "Единственный прежний ответ с одним PDF не подтверждён. Нужна ручная проверка.",
    "review": "Сверка не завершена. Повторная проверка недоступна. Сверьте счёт вручную.",
}


def signature(value):
    return salted_hmac(
        "billing.invoice.receipt.v1", fingerprint(value), algorithm="sha256"
    ).hexdigest()


def history(book):
    old = {k: book.read(k) for k in PRIOR}
    need(
        old["result"]["status"] == "one"
        and old["resume"]["binding"] == old["result"]["binding"]
    )
    timestamps = [old[k]["at"] for k in PRIOR]
    need(all(type(t) in (float, int) and 0 < t <= time.time() + 3 for t in timestamps))
    need(timestamps == sorted(timestamps))
    return fingerprint(old)


def prior(cfg, book):
    from .one_reply import Book

    permit = cfg["invoice"]
    need(set(permit) == {"action", "scope", "chain", "previous", "grant", "decision"})
    need(permit["action"] == "compare-invoice-v1" and HEX.fullmatch(permit["decision"]))
    raw = {k: v for k, v in cfg.items() if k != "invoice"}
    need(permit["grant"] == fingerprint(raw))
    prev = permit["previous"]
    need(
        set(prev) == {"client", "since", "until"}
        and prev["client"] != cfg["rule"]["client"]
    )
    need(
        prev["since"] < cfg["rule"]["since"]
        and 0 < prev["until"] - prev["since"] <= 3600
    )
    need(fingerprint({**cfg["rule"], **prev}) == permit["scope"])
    old = Book(raw)
    need(
        history(old) == permit["chain"]
        and prev["since"]
        <= old.read("resume")["at"]
        <= old.read("result")["at"]
        < prev["until"]
    )
    files = {old.path(k) for k in PRIOR}
    present = set(book.base.iterdir())
    need(
        files
        <= present
        <= files | {book.path(k) for k in ("start", "callback", "probe", "result")}
    )
    return files


def audience(request, payment, period, parent):
    return signature([request.user.pk, request.get_host(), payment, period, parent])


@sensitive_variables()
def finish(request, cfg, book, reply):
    prior(cfg, book)
    need(book.read("callback") and book.read("start")["binding"] == fingerprint(cfg))
    status = reply.get("status")
    result = {"status": "review", "bill": None, "plan": None}
    if status in ("denied", "document_unavailable", "unconfirmed", "oversize") and set(
        reply
    ) == {"status"}:
        result["status"] = status
    elif status == "verified":
        need(set(reply) == {"status", "scope", "chain", "body", "invoice", "seen"})
        need(
            reply["scope"] == cfg["invoice"]["scope"]
            and reply["chain"] == cfg["invoice"]["chain"]
        )
        need(reply["seen"] == "unchanged" and book.read("probe"))
        for k, n in (("body", 65536), ("invoice", 50000)):
            s = reply[k]
            need(
                type(s) is str
                and s.strip()
                and len(s) <= n
                and not any(c in s for c in ("\0", "\ufffd"))
            )
        _, _, amount, policy = one_case.snapshot(cfg, details=True)
        result = compare(reply["body"], reply["invoice"], policy, amount)
    reply.clear()
    one_case.checked(request, cfg)
    record = {
        "binding": fingerprint(cfg),
        "at": time.time(),
        "source": cfg["rule"]["source"],
        "revision": cfg["rule"]["revision"],
        "chain": cfg["invoice"]["chain"],
        "audience": audience(request, cfg["payment"], cfg["period"], book.parent),
        **result,
    }
    book.save("result", {**record, "signature": signature(record)})


def money(cents, delta=False):
    if cents is None:
        return "Не определена"
    sign = "−" if cents < 0 else "+" if delta and cents else ""
    whole = f"{abs(cents)//100:,}".replace(",", " ")
    return sign + f"{whole},{abs(cents)%100:02d} ₽"


def presentation(item):
    value = dict(item)
    tag = value.pop("signature")
    need(hmac.compare_digest(tag, signature(value)))
    bill, plan = value["bill"], value["plan"]
    result = {
        "invoice": True,
        "message": LABELS[value["status"]],
        "status": value["status"],
        "detail": value.get("detail"),
        "equal": bill is not None and bill == plan,
        "when": datetime.fromtimestamp(value["at"], ZoneInfo("Europe/Moscow")).strftime(
            "%d.%m.%Y %H:%M"
        ),
    }
    if plan is not None:
        result.update(
            bill=money(bill),
            plan=money(plan),
            difference=money(bill - plan, True)
            if bill is not None
            else "Не определена",
        )
    return result


def continued(book, first):
    """One append-only technical continuation, never a replacement receipt."""
    from .one_reply import Book

    follow = Book(dict(ledger=LEDGER, rule=dict(parent=book.parent)))
    follow.prefix = "invoice_net_"
    record = follow.read("result")
    if record is None:
        return None
    need(first["status"] == "unconfirmed" and first["actor"] == "billy-delegated")
    need(record["actor"] == first["actor"] and record["at"] > first["at"])
    need(record["decision"] != first["decision"])
    need(record["previous"] == fingerprint(first))
    need(record["reason"] == "missing-mail-allow-before-pin")
    for key in ("source", "revision", "chain", "audience"):
        need(record[key] == first[key])
    for stage in ("start", "probe", "callback"):
        event = follow.read(stage)
        for key in ("actor", "binding", "decision", "previous", "reason"):
            need(event[key] == record[key])
    previous = presentation(record)
    follow.prefix = "invoice_pdf_"
    final = follow.read("result")
    if final is None:
        return previous
    need(record["status"] == "document_unavailable")
    need(final["previous"] == fingerprint(record) and final["at"] > record["at"])
    need(final["decision"] not in (record["decision"], first["decision"]))
    need(final["reason"] == "pdf-recovery" and final["actor"] == record["actor"])
    for key in ("source", "revision", "chain", "audience"):
        need(final[key] == record[key])
    for stage in ("start", "probe", "callback"):
        event = follow.read(stage)
        for key in ("actor", "binding", "decision", "previous", "reason"):
            need(event[key] == final[key])
    result = presentation(final)
    method = final.get("pdf")
    if final["status"] == "document_unavailable":
        result["message"] = PDF_REASON[method] + " Нужна ручная проверка."
    elif method in ("layout", "partial", "ocr"):
        need(final["status"] not in ("same", "different"))
        prefix = {
            "layout": "Текст прочитан запасным способом. Сверьте оригинал.",
            "partial": "Часть страниц без текста.",
            "ocr": "Распознавание скана. Сверьте с оригиналом.",
        }[method]
        result["message"] = prefix + " " + result["message"]
    elif final["status"] in ("same", "different"):
        need(method == "strict")
    follow.prefix = "invoice_amount_"
    last = follow.read("result")
    if last is None:
        return result
    need(final["status"] == "amount" and method == "ocr")
    need(last["previous"] == fingerprint(final) and last["at"] > final["at"])
    need(last["reason"] == "ocr-amount" and last["actor"] == final["actor"])
    need(
        last["decision"]
        not in (first["decision"], record["decision"], final["decision"])
    )
    for key in ("source", "revision", "chain", "audience"):
        need(last[key] == final[key])
    for stage in ("start", "probe", "callback"):
        event = follow.read(stage)
        for key in ("actor", "binding", "decision", "previous", "reason"):
            need(event[key] == last[key])
    result = presentation(last)
    status = last["status"]
    need(status not in ("same", "different"))
    if status == "preliminary":
        need(last["pdf"] in ("ocr", "layout", "strict"))
        need(
            all(
                type(last[k]) is int and 0 < last[k] < 10**16
                for k in ("bill", "plan")
            )
        )
        if last["pdf"] == "ocr":
            result[
                "message"
            ] = "Сумма распознана по скану и требует ручной сверки с оригиналом. Разница рассчитана предварительно."
    else:
        need(last["bill"] is None)
        if status == "document_unavailable":
            result["message"] = PDF_REASON[last["pdf"]] + " Нужна ручная проверка."
        elif status in ("amount", "policy", "conflict"):
            message = {
                "no_label": "Не найдена строка итога.",
                "no_rubles": "Не удалось прочитать итог в рублях.",
                "unclear": "Запись суммы неоднозначна.",
                "conflict": "Найдены разные суммы.",
                "policy_missing": "Не удалось прочитать номер полиса.",
                "policy_other": "Номер полиса не совпадает.",
            }[last["detail"]]
            result["message"] = message + " Сверьте оригинал вручную."
    return result


BATCH_REASONS = {
    "absent": "Прямой ответ на этот запрос не найден.",
    "multiple": "Найдено несколько возможных ответов. Проверьте переписку вручную.",
    "relation": "Не удалось подтвердить прямую связь ответа с запросом.",
    "no_pdf": "В ответе нет PDF. Проверьте ответ вручную.",
    "many_pdf": "В ответе несколько PDF. Выберите счёт вручную.",
    "uncertain": "Проверка ответа не завершена. Проверьте переписку вручную до повторной проверки.",
    "no_label": "В счёте не найдена строка итога.",
    "no_rubles": "Не удалось определить итог в рублях.",
    "unclear": "Запись суммы неоднозначна.",
    "policy_missing": "Номер полиса не удалось прочитать.",
    "policy_other": "Номер полиса не совпадает.",
}
BATCH_STATUS = {
    "absent": {"absent"},
    "unconfirmed": {"multiple", "relation", "no_pdf", "many_pdf", "uncertain"},
    "amount": {"no_label", "no_rubles", "unclear"},
    "policy": {"policy_missing", "policy_other"},
    "preliminary": {"clear"},
    **{
        s: {s}
        for s in (
            "conflict",
            "currency",
            "withdrawal",
            "document",
            "oversize",
            "document_unavailable",
        )
    },
}
LABELS["absent"] = BATCH_REASONS["absent"]


def batch_result(book, expected):
    """Only the signed result of a fresh request. Reading has no side effects."""
    base, view = _batch_chain(book, expected)
    if base is None or base.get("status") != "absent":
        return base, view
    late, update = _batch_chain(book, expected, base)
    if late is None:
        return base, view
    return late, update


def _batch_chain(book, expected, waiting=None):
    book.prefix = "invoice_late_" if waiting else "invoice_batch_"
    steps = ("start", "probe", "callback", "result")
    common = {
        "actor",
        "order",
        "source",
        "revision",
        "audience",
        "binding",
        "step",
        "previous",
        "at",
        "signature",
    }
    previous = fingerprint(waiting) if waiting else book.parent
    started = None
    when = waiting["at"] if waiting else 0
    for i, step in enumerate(steps):
        record = book.read(step)
        if record is None:
            need(all(book.read(k) is None for k in steps[i + 1 :]))
            if started is None:
                return None, None
            return started, {
                "invoice": True,
                "message": "Сверка начата. Итог пока не подтверждён. Повторная проверка недоступна.",
            }
        need(
            set(record)
            == (
                common | {"status", "detail", "pdf", "bill", "plan"}
                if step == "result"
                else common
            )
        )
        unsigned = dict(record)
        tag = unsigned.pop("signature")
        need(hmac.compare_digest(tag, signature(unsigned)))
        need(record["actor"] == "billy-delegated" and record["step"] == step)
        need(when <= record["at"] <= time.time() + 3)
        when = record["at"]
        need(
            record["previous"] == previous
            and hmac.compare_digest(expected, record["audience"])
        )
        for key in ("source", "revision", "binding", "order"):
            need(HEX.fullmatch(record[key]))
            if started is not None:
                need(record[key] == started[key])
        if waiting:
            need(record["order"] != waiting["order"])
            need(record["source"] == waiting["source"])
            need(record["revision"] == waiting["revision"])
        started = started or record
        previous = fingerprint(record)
    status, detail, method = record["status"], record["detail"], record["pdf"]
    need(status in BATCH_STATUS and detail in BATCH_STATUS[status])
    need(not waiting or status != "absent")
    if status == "document_unavailable":
        need(method in PDF_REASON)
    elif status in ("absent", "unconfirmed", "oversize"):
        need(method == "none")
    else:
        need(method in ("ocr", "layout", "strict", "partial"))
    if status == "preliminary":
        need(
            all(
                type(record[k]) is int and 0 < record[k] < 10**16
                for k in ("bill", "plan")
            )
        )
    else:
        need(record["bill"] is None and record["plan"] is None)
    result = presentation(record)
    if detail in BATCH_REASONS:
        result["message"] = BATCH_REASONS[detail]
    if status == "document_unavailable":
        result["message"] = PDF_REASON[method] + " Нужна ручная проверка."
    if method == "ocr":
        result["message"] = "Распознавание скана. " + result["message"]
    return record, result


@sensitive_variables()
def retained(request, row, period):
    # Only the exact card and active authenticated owner can retrieve an old receipt.
    need(request.is_secure() and period and len(row.letters) == 1)
    pay = row.payment
    m = row.letters[0].email
    parent = sha(m.message_id)
    rule = {"flow": "https://" + request.get_host(), "parent": parent}
    cfg = dict(
        owner=request.user.pk,
        payment=pay.pk,
        period=period.code,
        ledger=LEDGER,
        rule=rule,
    )
    one_case.identity(request, cfg)
    return verified_result(request, row, period, cfg)


@sensitive_variables()
def verified_result(request, row, period, cfg, *, page_snapshot=False):
    """Called after identity(), once per card or once per list request."""
    from .one_reply import Book

    pay = row.payment
    m = row.letters[0].email
    rule = cfg["rule"]
    parent = rule["parent"]
    book = Book({**cfg, "invoice": True})
    receipt = book.read("result")
    if receipt is None:
        receipt, result = batch_result(
            book, audience(request, pay.pk, period.code, parent)
        )
        if receipt is None:
            return None
    else:
        need(
            hmac.compare_digest(
                receipt["audience"], audience(request, pay.pk, period.code, parent)
            )
        )
        result = presentation(receipt)
        need(receipt["chain"] == history(Book(cfg)))
        need(
            book.read("start")["binding"] == receipt["binding"]
            and book.read("callback")
        )
        if receipt["status"] != "denied":
            need(book.read("probe"))
        result = continued(book, receipt) or result
    try:
        rule.update(source=receipt["source"], revision=receipt["revision"])
        cfg.update(
            policy=pay.policy_id,
            branch=pay.policy.branch_id,
            insurer=pay.policy.insurer_id,
            task=row.task.pk,
            mail=m.pk,
            recipient=one_case.recipient_binding(m),
        )
        one_case.eligible(row, period, cfg)
        if page_snapshot:
            revision = one_case.row_snapshot(cfg, row, period)[0]
        else:
            revision = one_case.snapshot(cfg)[0]
        need(revision == rule["revision"])
        if (
            receipt.get("actor") == "billy-delegated"
            and result.get("status") == "preliminary"
            and result.get("equal")
        ):
            from .forward_projects import independent, BLOCKED

            try:
                independent(row, receipt, parent, book.prefix == "invoice_late_")
            except Exception:
                result.update(project_review=True, message=BLOCKED)
        if not page_snapshot and receipt.get("actor") == "billy-delegated":
            from .grok_advice import display

            if advice := display(book, receipt):
                result["grok"] = advice
        return result
    except Exception:
        return {
            "invoice": True,
            "status": "stale",
            "message": "Состояние дела изменилось. Прежнюю сверку нужно проверить вручную.",
        }
