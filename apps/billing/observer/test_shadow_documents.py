import pytest

from . import shadow, shadow_documents
from .one_contract import Closed
from .test_observer import make_payment
from .test_shadow import BODY, DIRECT, DOC, record, sample

pytestmark = pytest.mark.django_db


def pdf(*texts, method="strict"):
    return dict(format="pdf", method=method, views=list(texts))


def test_review_identifies_the_one_readable_invoice_in_either_order(sample):
    for other in [pdf(method="none"), pdf("Памятка"), pdf(DIRECT, method="partial")]:
        for index in range(2):
            docs = [other]
            docs.insert(index, pdf(DIRECT))
            result = shadow_documents.predict(docs, BODY)
            assert result.review
            assert result.method == "pdf_pair"
            assert result.proposal.kind == f"pair_{index + 1}_review"
            assert result.proposal.cents == result.parts[index].cents == 3715000
            assert result.parts[1 - index].cents is None


def test_two_corroborating_files_still_need_review(sample):
    docs = [pdf(DIRECT, DOC, method="ocr"), pdf(DOC)]
    result = shadow_documents.predict(docs, BODY)
    assert result.proposal.kind == "pair_agree_review" and result.review
    assert result.proposal.number == "demo-19000"
    assert result.proposal.cents == 3715000
    result = shadow_documents.predict([pdf(method="none"), pdf("Памятка")], BODY)
    assert result.proposal.cents is None and len(result.parts) == 2


def test_conflicting_proposals_are_available_but_not_chosen(sample):
    make_payment("DEMO-11111")
    for second in [
        DIRECT.replace("19000", "11111"),
        DIRECT.replace("37 150", "37 151"),
        DIRECT.replace("№ 19", "№ 20"),
    ]:
        result = shadow_documents.predict([pdf(DIRECT), pdf(second)], BODY)
        assert len(result.parts) == 2 and all(p.cents for p in result.parts)
        assert result.proposal.kind == "pair_conflict"
        assert result.proposal.cents is result.proposal.number is None


@pytest.mark.parametrize(
    "other",
    [
        "Не оплачивайте счёт",
        "Счёт аннулирован",
        "Просим отменить прежний счёт",
        "Итого: 95 214,00 руб.",
        "Полис № DEMO-99999",
        "Счёт № 58",
        "Дополнительное соглашение",
    ],
)
def test_other_evidence_vetoes_even_without_a_second_proposal(sample, other):
    for mail, document in [(BODY, other), (other, "Памятка")]:
        result = shadow_documents.predict([pdf(DIRECT), pdf(document)], mail)
        assert result.review and result.proposal.cents is None


def test_doc_and_pair_are_reported_separately_from_auto_decisions(sample, tmp_path):
    doc = dict(format="doc", method="legacy", views=[DIRECT])
    result = shadow_documents.predict([doc], BODY)
    assert result.review and result.proposal.kind == "doc_review"
    assert result.method == "doc" and result.proposal.cents == 3715000
    assert shadow_documents.predict([doc], "Счёт отозван").proposal.cents is None
    unreadable = dict(doc, method="none", views=[])
    assert shadow_documents.predict([unreadable], BODY).proposal.cents is None
    record(
        sample,
        result.proposal,
        method=result.method,
        status="unconfirmed",
        detail="no_pdf",
    )
    label = {str(sample.billing_task.pk): "reject"}
    assert shadow.report(label)["explicit_labels"]["held_rejection"] == 1
    pair = shadow_documents.predict([pdf("Памятка"), pdf(DIRECT)], BODY)
    record(
        sample,
        pair.proposal,
        late=True,
        method=pair.method,
        status="unconfirmed",
        detail="many_pdf",
    )
    report = shadow.report()
    assert report["prediction"] == {"review": 2}
    assert report["candidate"] == {"match": 2}
    assert report["method"] == {"pdf_pair": 1, "doc": 1}
    assert report["reason"] == {"pair_2_review": 1, "doc_review": 1}
    for path in tmp_path.iterdir():
        assert path.stat().st_size <= 1024
        assert all(
            field not in path.read_text() for field in ("demo-19000", "3715000", DIRECT)
        )


def test_no_hints_or_mixed_bundles(sample):
    doc = dict(format="doc", method="legacy", views=[DIRECT])
    for docs in [
        [],
        [pdf(DIRECT)],
        [doc, pdf(DIRECT)],
        [doc, doc],
        [pdf(DIRECT)] * 3,
        [dict(doc, expected=3715000)],
        [dict(doc, method="none")],
        [pdf(DIRECT), pdf(DIRECT, DOC)],
        [dict(doc, views=[DIRECT + "\0"])],
    ]:
        with pytest.raises(Closed):
            shadow_documents.predict(docs, BODY)
