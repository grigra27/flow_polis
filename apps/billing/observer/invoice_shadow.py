"""Independent invoice observation. No reference payment, outgoing text, date,
recipient, file path or historical decision is an input to the predictor.
The numbered policy inventory is the current reference book, not a ground truth.
"""
from decimal import Decimal
from dataclasses import dataclass, field
import re
from apps.billing.observer import invoice_amount


@dataclass(frozen=True, repr=False)
class Observation:
    status: str
    amount_cents: int | None = None
    numbers: frozenset = field(default_factory=frozenset)
    text: str = ""
    pages: int = 0


def normalize_number(number):
    return invoice_amount.normalized(str(number or "")).strip()


class PolicyIndex:
    """Exact normalized boundary match in the entire current Flow policy register."""

    def __init__(self, numbers):
        self.index = {}
        self.duplicates = set()
        for number in numbers:
            key = normalize_number(number)
            if len(key) >= 5 and any(ch.isdigit() for ch in key):
                seen = self.index.setdefault(key[:4], set())
                if key in seen:
                    self.duplicates.add(key)
                seen.add(key)

    def lookup(self, pdf):
        candidates = set()
        for start in re.finditer(r"(?<![\w/-])(?=[^\s])", pdf):
            i = start.start()
            for key in self.index.get(pdf[i : i + 4], ()):
                end = i + len(key)
                if pdf.startswith(key, i) and (
                    end >= len(pdf) or not re.match(r"[\w/-]", pdf[end])
                ):
                    candidates.add(key)
        return frozenset(candidates)


def predict_text(content, index, pages=1):
    """Bill and independently identified policies are frozen before joining labels."""
    if not content.strip():
        return Observation("no_text", pages=pages)
    if len(content) > 50000:
        return Observation("long_text", pages=pages)
    if "\0" in content or "\ufffd" in content:
        return Observation("encoding", pages=pages)
    clean = invoice_amount.normalized(content)
    candidates = index.lookup(clean)
    cents = invoice_amount.total(clean)
    identified = next(iter(candidates)) if len(candidates) == 1 else None
    # A constant control amount only exercises the stock warnings, 'different'
    # is not a mismatch until a reference amount becomes available.
    check = invoice_amount.compare("", content, identified, Decimal("1.00"))
    status = check["status"]
    if status in ("same", "different"):
        status = "proposed"
    if status == "policy" and len(candidates) > 1:
        status = "multiple_policies"
    return Observation(
        status, check["bill"] if cents is not None else None, candidates, content, pages
    )


_DIGIT = {
    "ноль": 0,
    "нуль": 0,
    "один": 1,
    "одна": 1,
    "два": 2,
    "две": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
    "одиннадцать": 11,
    "двенадцать": 12,
    "тринадцать": 13,
    "четырнадцать": 14,
    "пятнадцать": 15,
    "шестнадцать": 16,
    "семнадцать": 17,
    "восемнадцать": 18,
    "девятнадцать": 19,
    "двадцать": 20,
    "тридцать": 30,
    "сорок": 40,
    "пятьдесят": 50,
    "шестьдесят": 60,
    "семьдесят": 70,
    "восемьдесят": 80,
    "девяносто": 90,
    "сто": 100,
    "двести": 200,
    "триста": 300,
    "четыреста": 400,
    "пятьсот": 500,
    "шестьсот": 600,
    "семьсот": 700,
    "восемьсот": 800,
    "девятьсот": 900,
}
_SCALE = {
    "тысяч": 1000,
    "тысячи": 1000,
    "тысяча": 1000,
    "миллионов": 1000000,
    "миллиона": 1000000,
    "миллион": 1000000,
}
_WORDS = re.compile(
    r"\b((?:(?:"
    + "|".join(sorted(set(_DIGIT) | set(_SCALE), key=len, reverse=True))
    + r")\s+){1,14})руб(?:ль|ля|лей|\.)(?:\s|\))*(\d{1,2})\s*коп(?:\.|ейк[аи]|еек)(?!\w)"
)
_DIGITAL = re.compile(
    r"(?<![\w.,/\-])([0-9]{1,3}(?: [0-9]{3}){1,3}|[0-9]{1,11})[.,-]([0-9]{2})(?![0-9.,/\-%])"
)
_BILLED = re.compile(
    r"(?:к\s+оплате|итого|всего(?:\s+на\s+сумму)?|сумма(?:\s+счета|\s+платежа)?)\s*(?:\(?(?:руб(?:лей|ля|ль)?\.?|₽)\)?)?\s*[:=]?\s*$",
    re.I,
)
_MONEY = re.compile(r"^\s*(?:руб(?:лей|ля|ль)?\.?|₽|р\.)(?!\w)")


def number(words):
    result = part = 0
    last_unit = 10**9
    step = 1000
    for word in words.split():
        if word in _SCALE:
            unit = _SCALE[word]
            if not part or unit >= last_unit:
                return None
            result += part * unit
            part, step, last_unit = 0, 1000, unit
        else:
            value = _DIGIT[word]
            if not value or value >= step:
                return None
            step = 100 if value >= 100 else 10 if value >= 20 else 1
            part += value
    return result + part or None


@dataclass(frozen=True, repr=False)
class Evidence:
    kind: str
    cents: int | None = None


# A business activity code may resemble a decimal amount. Only an explicit
# code heading and its standard two-part format qualify. Keep currency units.
_ACTIVITY = re.compile(r"\bоквэд *: *$")
_SPLIT_COLUMN = re.compile(
    r"(?<![\w.,/\-])([0-9]{1,3}) *\n *руб ?\. ([0-9]{3}[,.][0-9]{2}) *(?=\n|$)"
)


def ocr_conflict(views, choices, cents):
    """Veto other totals. A reordered table header is not a second price.

    Do not manufacture evidence by repairing a scan. Only two already accepted
    readings with the amount in words AND digits can explain a split column.
    Do not use this correction for a labelled total or a free-standing amount.
    """
    confirmed = {
        i
        for i, p in enumerate(choices)
        if p.kind == "words_and_digits" and p.cents == cents
    }
    for i, text in enumerate(views):
        if i in confirmed and len(confirmed) >= 2:
            pieces = list(_SPLIT_COLUMN.finditer(text))
            if len(pieces) == 1:
                m = pieces[0]
                full = m[1] + " " + m[2]
                value = int(m[1] + m[2][:3] + m[2][-2:])
                header = re.compile(r"\bруб ?\. " + re.escape(full) + r" *(?=\n|$)")
                prefix = text[text.rfind("\n", 0, m.start()) + 1 : m.start()]
                if (
                    value == cents
                    and not invoice_amount.TOTAL.search(prefix)
                    and not _BILLED.search(prefix)
                    and not _MONEY.match(text[m.end() : m.end() + 18])
                    and any(header.search(views[j]) for j in confirmed if i != j)
                ):
                    text = text[: m.start()] + full + text[m.end() :]
        if independent_amount(text, veto_against=cents).kind == "disagree":
            return True
    return False


def independent_amount(text, *, veto_against=None):
    """Ignore dates and references. Require two agreeing representations."""
    clean = " ".join(invoice_amount.normalized(text).split())
    words = set()
    labelled = set()
    amounts = set()
    explicit = set()
    for m in _WORDS.finditer(clean):
        rub = number(m[1])
        if rub:
            words.add(rub * 100 + int(m[2]))
    for m in _DIGITAL.finditer(clean):
        cents = int(m[1].replace(" ", "")) * 100 + int(m[2])
        if not cents:
            continue
        if (
            re.fullmatch(r"[0-9]{2}\.[0-9]{2}", m[0])
            and _ACTIVITY.search(clean[max(0, m.start() - 16) : m.start()])
            and not _MONEY.match(clean[m.end() : m.end() + 18])
        ):
            continue
        amounts.add(cents)
        if _BILLED.search(clean[max(0, m.start() - 62) : m.start()]):
            labelled.add(cents)
        if _MONEY.match(clean[m.end() : m.end() + 18]):
            explicit.add(cents)
    all_amounts = explicit | words | labelled
    if veto_against is not None and (all_amounts | amounts) - {veto_against}:
        return Evidence("disagree")
    if len(all_amounts) > 1:
        return Evidence("disagree")
    if len(words) == 1 and words <= amounts:
        return Evidence("words_and_digits", next(iter(words)))
    if len(labelled) == 1 and labelled == explicit:
        # One explicit labelled total alone is for human review only.
        return Evidence("label_and_currency", next(iter(labelled)))
    if words:
        return Evidence("only_words")
    if labelled:
        return Evidence("only_label")
    if explicit:
        return Evidence("only_currency")
    if amounts:
        return Evidence("only_digits")
    return Evidence("none")


@dataclass(frozen=True, repr=False)
class Proposal:
    kind: str
    number: str | None = None
    cents: int | None = None


def propose(observation):
    """Return a shadow proposal, never an authorization to send.

    The input is the frozen result of blind.predict_text(). Neither scheduled
    amounts, previous mail nor the previous decision are accepted parameters.
    Preserve all warnings except a missing total supported by double evidence.
    """
    if len(observation.numbers) != 1:
        return Proposal("uncertain_policy")
    policy = next(iter(observation.numbers))
    if observation.status == "proposed" and observation.amount_cents:
        words = independent_amount(observation.text)
        if words.kind == "disagree" or (
            words.cents and words.cents != observation.amount_cents
        ):
            return Proposal("conflict")
        return Proposal("baseline", policy, observation.amount_cents)
    if observation.status != "amount":
        return Proposal("review")
    result = independent_amount(observation.text)
    if result.kind != "words_and_digits":
        return Proposal("unresolved_total")
    marked = marked_numbers(observation.text)
    if any(p.rstrip(".") != policy for p in marked):
        return Proposal("policy_marker_conflict")
    return Proposal("words_and_digits", policy, result.cents)


def marked_numbers(text):
    return re.findall(
        r"\bполис(?:у|а|ом)?(?: страхования)? *(?:no|n|№|#|:) *([\w./-]*\d[\w./-]*)",
        invoice_amount.normalized(text),
    )
