"""Independent invoice observation. No reference payment, outgoing text, date,
recipient, file path or historical decision is an input to the predictor.
The numbered policy inventory is the current reference book, not a ground truth.
"""
from decimal import Decimal
from dataclasses import dataclass, field, replace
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


# Match the entire registered spelling. Hyphens and slashes are significant.
# Only visually equivalent Cyrillic and Latin letters can be interchanged.
_PRINT = str.maketrans("авекмнорстух‐‑‒–—−", "abekmhopctyx------")
_VALID_KEY = re.compile(r"[a-zа-я0-9]+(?:[-/][a-zа-я0-9]+)*")
_EDGE = re.compile(r"[\w/-]")


_OTHER_REFERENCE = re.compile(
    r"\b(?:счет(?:а|у|ом)?(?:\s+на\s+оплату)?|invoice|инн|кпп|огрн(?:ип)?|бик|"
    r"платеж(?:а|у|ом)?|платежн(?:ое|ого|ому)\s+поручени(?:е|я|ю)|"
    r"номер\s+(?:счета|платежа|платежного\s+поручения))"
    r"\s*[:#-]?\s*(?:(?:no|n)\.?\s*)?$"
)


# A slash can have padding. A dash attached to the token extends an ID.
# A sentence dash before prose or a formatted amount is not a suffix.
_BEFORE_ID = re.compile(r"\w(?: */ *|-)$")
_AFTER_ID = re.compile(
    r"(?: */ *\w|- *\w| +- *(?:[a-zа-я](?!\w)|[0-9]+(?![\w.,]| +[0-9])))"
)


def _confirmed_payment_reference(text, number, index):
    """A standalone invoice ID may corroborate, but cannot supply, a contract ID."""
    if (
        not re.fullmatch(r"[0-9]+(?:/[0-9]+)+", number)
        or sum(c.isdigit() for c in number) < 7
        or text.count(number) != 2
    ):
        return False
    key = re.escape(number)
    if not re.search(
        r"\bсчет\s+no\s*" + key + r"\s+от\s+\d{1,2}\.\d{1,2}\.\d{2,4}",
        text,
    ):
        return False
    # Only a full insurance payment statement followed by a multi-word
    # description. A free suffix, even a long one, remains ambiguous.
    payment = re.search(
        r"\bоплата\s+страховой\s+премии\s+по\s+договору\s+страхования\s+"
        r"(?:\w+\s+)?no\s*"
        + key
        + r"[-–—]([а-яa-z]{5,})[,;.]?\s+[а-яa-z0-9]{2,}\s+[а-яa-z0-9]+",
        text,
    )
    if not payment or re.match(
        r"серия|часть|верси|продлен|дополн|прилож|изменен|переоформ|"
        r"дубликат|суффикс|вариант|renew|suffix|addendum|version",
        payment[1],
    ):
        return False
    # A registered continuation is always stronger than a layout explanation.
    return not any(
        "".join(p.translate(_PRINT).split()).startswith((number + "-", number + "/"))
        for group in index.index.values()
        for p in group
    )


def only_invalid_reference(text, number, index):
    """A payment identifier or a fragment of a longer key is not a policy."""
    found = False
    for match in re.finditer(re.escape(number) + r"(?![\w/-])", text):
        left = text[max(0, match.start() - 72) : match.start()]
        if (
            left
            and _EDGE.fullmatch(left[-1])
            and not re.search(r"(?<![\w/-])no$", left)
        ):
            continue
        right = text[match.end() : match.end() + 40]
        if not (
            _OTHER_REFERENCE.search(left)
            or _BEFORE_ID.search(left.translate(_PRINT))
            or _AFTER_ID.match(right.translate(_PRINT))
        ):
            return False
        found = True
    return found and not _confirmed_payment_reference(text, number, index)


def _printed_index(index):
    by_head = {}
    for group in index.index.values():
        for spelling in group:
            key = "".join(spelling.translate(_PRINT).split())
            if (
                7 <= len(key) <= 48
                and sum(c.isdigit() for c in key) >= 7
                and _VALID_KEY.fullmatch(key)
            ):
                by_head.setdefault(key[:5], []).append((key, spelling))
    return by_head


def _printed_matches(text, by_head):
    line = text.translate(_PRINT)
    positions = [n for n, c in enumerate(line) if not c.isspace()]
    compact = "".join(line[p] for p in positions)
    for i, start in enumerate(positions):
        if start and _EDGE.fullmatch(line[start - 1]):
            # NFKC turns № into No, sometimes without a following space.
            if line[max(0, start - 2) : start] != "no" or (
                start > 2 and _EDGE.fullmatch(line[start - 3])
            ):
                continue
        if _OTHER_REFERENCE.search(text[max(0, start - 72) : start]):
            continue
        for key, spelling in by_head.get(compact[i : i + 5], ()):
            if not compact.startswith(key, i):
                continue
            end = positions[i + len(key) - 1] + 1
            if end < len(line) and _EDGE.fullmatch(line[end]):
                continue
            if _AFTER_ID.match(line[end : end + 40]):
                continue
            if _BEFORE_ID.search(line[max(0, start - 16) : start]):
                continue
            source = line[start:end]
            if len(source) > len(key) + 8 or source.count("\n") > 1:
                continue
            # Do not combine separate standalone numbers across table cells.
            if key.isdigit() and " " not in spelling and source != key:
                continue
            yield start, end, spelling


def recover_printed_policy(index, views, observations):
    """Only rescue empty lookups. Do not change text used to read money or warnings."""
    if any(o.numbers or o.status not in ("policy", "amount") for o in observations):
        return observations, views
    by_head = _printed_index(index)
    by_view = [list(_printed_matches(text, by_head)) for text in views]
    all_hits = {p for matches in by_view for _, _, p in matches}
    if len(all_hits) != 1 or all_hits & index.duplicates:
        return observations, views
    policy = next(iter(all_hits))
    confirmed, markers = [], []
    for text, obs, matches in zip(views, observations, by_view):
        if matches:
            # Use the registered form for the marker check only. A view with no
            # corroborating spelling cannot vote on the strength of another view.
            for start, end, _ in reversed(matches):
                text = text[:start] + policy + text[end:]
            obs = replace(
                obs,
                numbers=frozenset({policy}),
                status="proposed" if obs.status == "policy" else obs.status,
            )
        confirmed.append(obs)
        markers.append(text)
    return confirmed, markers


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


def propose(observation, *, policy_text=None):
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
    marked = marked_numbers(observation.text if policy_text is None else policy_text)
    if any(p.rstrip(".") != policy for p in marked):
        return Proposal("policy_marker_conflict")
    return Proposal("words_and_digits", policy, result.cents)


def marked_numbers(text):
    return re.findall(
        r"\bполис(?:у|а|ом)?(?: страхования)? *(?:no|n|№|#|:) *([\w./-]*\d[\w./-]*)",
        invoice_amount.normalized(text),
    )
