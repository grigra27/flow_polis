"""Conservative invoice arithmetic. Never persist or display untrusted strings."""
import re
import unicodedata
from decimal import Decimal

# Смотрим на распоряжения и статус счёта. Слово «новый» и сведения
# о поступлении оплаты сами по себе не меняют действительность документа.
STOP_PAYMENT = re.compile(
    r"\b(?:не\s+(?:(?:нужно|надо|следует|стоит|рекомендуем)\s+)?(?:(?:его|пока)\s+)?"
    r"(?:оплачива(?:ть|йте|й|ется)|оплатить|платить|платите|использ(?:овать|уйте|уй)|"
    r"(?:принимайте|принимать)\s+(?:к\s+)?оплате|(?:проводите|проводить|производить|производите)\s+оплату)"
    r"|(?:оплачивать|оплатить|использовать|платить)\s+не\s+(?:нужно|надо|следует|стоит)"
    r"|оплату\s+(?:пока\s+)?не\s+(?:производить|проводить|производите|проводите|осуществлять)"
    r"|не\s+(?:для|к)\s+оплат[ые]|оплате\s+не\s+подлежит"
    r"|(?:приостановите|приостановить|отложите|отложить)\s+оплату)\b"
)
REPLACEMENT = re.compile(
    r"\b(?:аннулир(?:ован\w*|у\w*|овать)|аннуляци\w*|отозва(?:н\w*|ли|ть)|отзыв(?:а(?:ем|ю|ют|ется))?|"
    r"отмен(?:ен\w*|ить|или|яем|яю|а|яется)|не\s?действител\w*|не\s+действует|утратил\s+силу|"
    r"замен(?:ен\w*|ить|или|яем|яю|а|яет|яется|им)|взамен|вместо|"
    r"(?:исправленн|скорректированн|перевыставленн|заменяющ)\w*)\b"
)


# Неоднозначность в реквизитах или просьба игнорировать счёт требуют
# сверки. Наличие отдельных слов «ошибка» и «реквизиты» ничего не решает.
INVOICE_CONTEXT = re.compile(r"\bсчет(?:[аеуы]|ом|ов|ам|ами|ах)?\b")
INVOICE_DOUBT = re.compile(
    r"\b(?:ошибочно|ошибочн(?:ый|ым|ого)|по ошибке|не ?актуал(?:ен|ьн\w*)|"
    r"(?:направлю|направим|пришлем|пришлю|вышлю|вышлем) корректный счет|"
    r"неверн(?:ый|ым|ого|ые|ая|ую|о|а)?|ошибк[аеиу] в (?:банковских )?реквизитах|"
    r"(?:изменились|меняются|изменены) (?:банковские )?реквизиты|"
    r"(?:банковские )?реквизиты (?:изменились|меняются|изменены)|"
    r"(?:про)?игнорир(?:овать|уйте|уй)|не учитыва(?:ть|йте|й))\b"
)


def disputed_invoice(value):
    for match in INVOICE_DOUBT.finditer(value):
        start = match.start()
        before = value[max(0, start - 80) : start]
        after = value[match.end() : match.end() + 80]
        if re.search(r"\bне $", before):
            continue
        # Исключаем только саму нейтральную фразу. Следующий сигнал
        # в том же письме по-прежнему требует проверки.
        if match[0].startswith("ошибк") and (
            re.search(r"\bнет $", before)
            or re.match(r" (?:счета )?(?:нет|не (?:обнаружены|выявлены))\b", after)
        ):
            continue
        if match[0] in ("по ошибке", "ошибочно") and re.search(
            r"\bесли (?:вы )?получили (?:это |данное )?письмо $", before
        ):
            continue
        if match[0].startswith("не учитыва") and re.match(
            r" (?:выходные|праздничные|нерабочие)\b", after
        ):
            continue
        context = value[max(0, start - 80) : match.end() + 80]
        if INVOICE_CONTEXT.search(context):
            return True
    return False


def withdrawal(text):
    value = " ".join(
        unicodedata.normalize("NFC", text).casefold().replace("ё", "е").split()
    )
    # Подмена латинской C допускается только для предупреждения.
    value = re.sub(r"\bc(?=чет\w*\b)", "с", value)
    if STOP_PAYMENT.search(value) or disputed_invoice(value):
        return True
    # «Счёт не аннулирован» и «замены не требуется» не означают отзыв.
    for match in REPLACEMENT.finditer(value):
        if value[max(0, match.start() - 3) : match.start()] == "не ":
            continue
        if re.match(
            r"\s+(?:счета?\s+)?не\s+(?:требуется|будет|нужна)\b",
            value[match.end() : match.end() + 50],
        ):
            continue
        context = value[max(0, match.start() - 90) : match.end() + 90]
        if re.search(r"\b(?:счет(?:а|у|ом|е|ов|ы)?|документ\w*|оплат\w*)\b", context):
            return True
    return bool(
        re.search(
            r"\b(?:ждите|ожидайте|дождитесь|дождаться|ожидать|пришлем|направим|вышлем)"
            r".{0,36}\bнов\w+\s+счет\w*\b|\bперевыстав(?:им|ляем|ить|или|лен)\w*\s+счет\w*\b",
            value,
        )
    )


AMOUNT = (
    r"(?P<whole>[0-9]{1,3}(?: [0-9]{3}){1,4}|[0-9]{1,14})(?:[.,-](?P<cents>[0-9]{2}))?"
)
UNIT = r"(?:руб(?:лей|ля|ль)?\.?|р\.|₽|rub)"
TOTAL = re.compile(
    r"(?<!\w)(?:(?:всего|итого|сумма|итого сумма) к оплате|итого(?: по счету)?|всего(?: на сумму)?|к оплате|сумма (?:платежа|счета)|на сумму|amount due|total)\b"
)
VALUE = re.compile(
    r"\s*[:,]?\s*(?:(?P<prefix>"
    + UNIT
    + r")\s*:?\s*)?"
    + AMOUNT
    + r"(?![\d.,-])(?: *(?P<unit>"
    + UNIT
    + r")(?!\w))?(?: *(?P<kop>[0-9]{1,2}) *коп(?:еек|ейка|ейки)?\.?)?"
)
CURRENCY = re.compile(
    r"\b(?:usd|eur|cny|gbp|kzt|byn|доллар\w*|евро|тенге|юан\w*|у\.? ?е\.)\b|[$€£¥]"
)
SIGNAL = re.compile(r"\b(?:счет(?:[ауеы]|ом)?|invoice)\b(?![ -]фактур)")
REVIEW = re.compile(
    r"\b(?:взамен|вместо|аннулир\w*|отозв\w*|недействител\w*|отмен\w*|замен\w*|перевыстав\w*|исправлен\w*|корректиров\w*|приостанов\w*|сторн\w*|доп(?:олнительное)?\.? *соглашени\w*|не (?:оплачива\w*|платить|платите|действует|актуал\w*)|cancel\w*|replac\w*|void|credit note|do not pay)\b"
)


def normalized(value):
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    return re.sub(r"[^\S\n]+", " ", text)


def total(text):
    # A column named «Всего» without a numeric value is not a total.
    values = set()
    for label in TOTAL.finditer(text):
        tail = text[label.end() : label.end() + 120]
        m = VALUE.match(tail)
        if not m:
            if re.match(r"\s*:?\s*[-+−(\d]", tail):
                return None
            continue
        rest = tail[m.end() :]
        if re.match(r" *[0-9.,-][0-9]", rest) or (m["cents"] and m["kop"]):
            return None
        if not (
            m["unit"]
            or m["prefix"]
            or (m["cents"] and re.search(r"(?<!\w)" + UNIT + r"(?!\w)", text))
        ):
            return None
        if re.match(r" *[%/]", rest):
            return None
        n = int(m["whole"].replace(" ", "")) * 100 + int(m["cents"] or m["kop"] or "0")
        if n <= 0 or n >= 10**16:
            return None
        values.add(n)
    if len(values) == 1:
        return values.pop()
    return None


def conflicting(text, expected):
    # A missing email total is normal. Multiple or malformed totals are not.
    labelled = False
    for label in TOTAL.finditer(text):
        tail = text[label.end() : label.end() + 120]
        if VALUE.match(tail) or re.match(r"\s*:?\s*[-+−(\d]", tail):
            labelled = True
    if labelled and total(text) != expected:
        return True
    # Also catch inconsistent free-standing ruble totals across MIME alternatives.
    explicit = (
        r"(?<![\w.,])"
        + AMOUNT
        + r" *"
        + UNIT
        + r"(?!\w)(?: *(?P<kop>[0-9]{1,2}) *коп\w*\.?)?"
    )
    for m in re.finditer(explicit, text):
        if m["cents"] and m["kop"]:
            return True
        n = int(m["whole"].replace(" ", "")) * 100 + int(m["cents"] or m["kop"] or "0")
        if n != expected:
            return True
    return False


def compare(body, document, policy_number, scheduled):
    email, pdf = normalized(body), normalized(document)
    combined = " ".join((email + " " + pdf).split())
    amount = total(pdf)
    warning = None
    if withdrawal(combined) or REVIEW.search(combined):
        warning = "withdrawal"
    elif CURRENCY.search(combined):
        warning = "currency"
        amount = None
    elif (
        not SIGNAL.search(pdf)
        or len(
            re.findall(
                r"(?m)^ *(?:счет(?: на оплату)?|invoice) *(?:no|n|#|№|:|\d)", pdf
            )
        )
        > 1
    ):
        warning = "document"
    elif amount is None:
        warning = "amount"
    elif conflicting(email, amount) or conflicting(pdf, amount):
        warning = "conflict"
    else:
        policy = normalized(str(policy_number or "")).strip()
        marked = re.findall(
            r"\bполис(?:у|а)?(?: страхования)? *(?:no|n|№|#|:) *([\w./-]*\d[\w./-]*)",
            pdf,
        )
        if (
            not policy
            or not re.search(r"(?<![\w/-])" + re.escape(policy) + r"(?![\w/-])", pdf)
            or any(p.rstrip(".") != policy for p in marked)
        ):
            warning = "policy"
    if (
        type(scheduled) is not Decimal
        or not scheduled.is_finite()
        or scheduled <= 0
        or scheduled * 100 != int(scheduled * 100)
    ):
        raise ValueError("schedule")
    plan = int(scheduled * 100)
    return {
        "status": warning or ("same" if amount == plan else "different"),
        "bill": amount,
        "plan": plan,
    }
