"""DE-41. Blind observations of messages outside the single-PDF workflow."""
from dataclasses import dataclass
import re

from . import invoice_amount as rules, invoice_shadow as model, shadow
from .one_contract import need


@dataclass(frozen=True, repr=False)
class Observation:
    proposal: model.Proposal
    parts: tuple[model.Proposal, ...]
    method: str
    review: bool = True


# A matching policy and price alone cannot disambiguate two invoice numbers.
_BILL = re.compile(
    r"\b(?:счет(?: на оплату)?|invoice)\b *(?:(?:no\.?|n|#|:) *)?([\w./-]*\d[\w./-]*)"
)
_POLICY = re.compile(
    r"\bполис(?:у|а|ом)?(?: страхования)? +(?:no\.? *|n *|# *|: *)?([\w./-]*\d[\w./-]*)"
)


def _validate(doc):
    need(type(doc) is dict and set(doc) == {"format", "method", "views"})
    method, views = doc["method"], doc["views"]
    allowed = (
        {"legacy"} if doc["format"] == "doc" else {"strict", "layout", "ocr", "partial"}
    )
    need(type(views) is list and method in allowed | {"none"})
    if method == "none":
        need(not views)
        return
    need(1 <= len(views) <= (3 if method == "ocr" else 1))
    for view in views:
        need(type(view) is str and view.strip() and len(view) <= 50000)
        need("\0" not in view and "\ufffd" not in view)


def _combine(parts, texts):
    for text in texts:
        if rules.withdrawal(text) or rules.REVIEW.search(text):
            return model.Proposal("withdrawal")
        if rules.CURRENCY.search(text):
            return model.Proposal("currency")
    for p in parts:
        if p.kind in {
            "withdrawal",
            "currency",
            "conflict",
            "policy_marker_conflict",
            "duplicate_number",
        }:
            return p
    votes = [(i, p) for i, p in enumerate(parts, 1) if p.cents is not None]
    if not votes:
        return model.Proposal("pair_unresolved")
    i, chosen = votes[0]
    if any((p.number, p.cents) != (chosen.number, chosen.cents) for _, p in votes):
        return model.Proposal("pair_conflict")
    bills = {n.rstrip(".") for t in texts for n in _BILL.findall(t)}
    if len(bills) > 1:
        return model.Proposal("pair_conflict")
    # A second file can carry contrary evidence even if it isn't a readable bill.
    for text in texts:
        markers = model.marked_numbers(text) + _POLICY.findall(text)
        if any(n.rstrip(".") != chosen.number for n in markers):
            return model.Proposal("policy_marker_conflict")
        if (
            rules.conflicting(text, chosen.cents)
            or model.independent_amount(text, veto_against=chosen.cents).kind
            == "disagree"
        ):
            return model.Proposal("pair_conflict")
    kind = f"pair_{i}_review" if len(votes) == 1 else "pair_agree_review"
    return model.Proposal(kind, chosen.number, chosen.cents)


def predict(documents, body):
    """Keep file order and separate proposals. Only one DOC or exactly two PDFs."""
    need(
        type(body) is str
        and len(body) <= 65536
        and "\0" not in body
        and "\ufffd" not in body
    )
    need(isinstance(documents, (list, tuple)) and len(documents) in (1, 2))
    for doc in documents:
        _validate(doc)
    formats = [d["format"] for d in documents]
    need(formats in (["doc"], ["pdf", "pdf"]))
    parts = tuple(
        shadow.predict(tuple(d["views"]), body, d["method"], single_pdf=False)
        if d["views"]
        else model.Proposal("unreadable")
        for d in documents
    )
    if formats == ["doc"]:
        p = parts[0]
        if p.cents is not None:
            p = model.Proposal("doc_review", p.number, p.cents)
        return Observation(p, parts, "doc")
    texts = [body, *(v for d in documents for v in d["views"])]
    return Observation(
        _combine(parts, [rules.normalized(t) for t in texts]), parts, "pdf_pair"
    )
