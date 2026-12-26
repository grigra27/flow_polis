from decimal import Decimal

import pytest

from . import shadow, shadow_documents
from .test_observer import make_payment

pytestmark = pytest.mark.django_db
REGISTERED = "МКА-740/583021"
PRINTED = "MKA-740/583021"
TOTAL = "Итого: 17 028,37 руб."


def invoice(token, label="Полис №"):
    return f"Счёт № 46\n{label}{token}\n{TOTAL}"


@pytest.fixture
def policy():
    # Recognition must not depend on a matching schedule.
    return make_payment(REGISTERED, amount=Decimal("4522.32"))


@pytest.mark.parametrize(
    "token",
    [
        REGISTERED,
        PRINTED,
        "МКA-740/583021",
        "МКА–740/583021",
        "MKA - 740 / 583021",
        "MKA-740/\n583021",
    ],
)
def test_full_printed_policy_is_a_single_candidate(policy, token):
    choice = shadow.predict([invoice(token)], "", "strict")
    assert choice.number == REGISTERED.lower()
    assert choice.cents == 1702837


def test_attached_number_sign_with_amount_in_words(policy):
    content = invoice(REGISTERED).replace(
        TOTAL, "17 028,37\nСемнадцать тысяч двадцать восемь рублей 37 копеек"
    )
    assert shadow.predict([content], "", "layout").kind == "words_and_digits"


@pytest.mark.parametrize(
    "token",
    [
        "0" + PRINTED,
        "X" + PRINTED,
        "1No" + PRINTED,
        PRINTED + "7",
        PRINTED + "A",
        PRINTED + "-2",
        PRINTED + "–М",
        PRINTED + "/5",
        PRINTED + " / 4",
        "3-" + PRINTED,
        "33 / " + PRINTED,
        PRINTED.replace("-", "/"),
        PRINTED.replace("/", ""),
        PRINTED.replace("0", "O"),
    ],
)
def test_no_inside_or_partial_matches(policy, token):
    assert shadow.predict([invoice(token, "Договор ")], "", "strict").cents is None


def test_two_spellings_are_not_a_tie_breaker(policy):
    make_payment(PRINTED, amount=Decimal("1.00"))
    assert shadow.predict([invoice("МKA-740/583021")], "", "strict").cents is None
    exact = shadow.predict([invoice(REGISTERED, "Полис ")], "", "strict")
    assert exact.number == REGISTERED.lower()
    assert shadow.predict([invoice(PRINTED)], "", "strict").cents is None


def test_different_documents_never_supply_a_missing_policy(policy):
    a = invoice(PRINTED)
    b = "Счёт № 46\n" + TOTAL
    assert shadow.predict([a, b], "", "ocr").cents is None
    assert shadow.predict([a, a], "", "ocr").cents is None
    assert shadow.predict([a, invoice(REGISTERED)], "", "ocr").cents == 1702837
    items = [dict(format="pdf", method="strict", views=[x]) for x in (a, b)]
    result = shadow_documents.predict(items, "")
    assert result.proposal.cents is None
    assert not any(p.cents for p in result.parts)


@pytest.mark.parametrize(
    "message",
    [
        "Отменённый счёт",
        "Счёт аннулирован",
        "Полис № ДРУГОЙ-12345678",
        "Стоимость 300 EUR",
        "Итого 100,00 руб.",
    ],
)
def test_original_warnings_are_preserved(policy, message):
    a = invoice(PRINTED)
    assert shadow.predict([a], message, "strict").cents is None
    assert shadow.predict([a + "\n" + message], "", "strict").cents is None


def test_no_branch_relaxes_ocr_veto(policy):
    a = invoice(PRINTED)
    b = invoice(REGISTERED)
    for third in ["Счёт\n8 315,00", "Счёт\nДвадцать рублей 20 копеек"]:
        assert shadow.predict([a, b, third], "", "ocr").cents is None


@pytest.mark.parametrize(
    "label",
    [
        "Счёт №",
        "Счёт на оплату № ",
        "Счёт № 57\nИНН №",
        "Счёт № 57\nИНН: ",
        "Счёт № 45\nплатёж №",
        "Счёт № 45\nПлатёжное поручение № ",
    ],
)
def test_service_number_cannot_identify_a_policy_without_other_evidence(label):
    key = "777123456"
    make_payment(key)
    content = f"{label}{key}\n{TOTAL}"
    assert shadow.predict([content], "", "strict").cents is None
    assert (
        shadow.predict([content + f"\nДоговор страхования №{key}"], "", "strict").number
        == key
    )


def test_an_invoice_label_does_not_hide_a_policy_on_the_same_line(policy):
    text = f"Счёт № 7 Полис №{PRINTED}\n{TOTAL}"
    assert shadow.predict([text], "", "strict").number == REGISTERED.lower()


@pytest.mark.parametrize("suffix", ["–2", "—Б", " / 2", " − 3"])
def test_separate_sign_does_not_allow_a_truncated_policy(policy, suffix):
    text = invoice(REGISTERED + suffix, "Полис № ")
    assert shadow.predict([text], "", "strict").cents is None


@pytest.mark.parametrize("label", ["Полис № ", "Полис №"])
@pytest.mark.parametrize(
    "tail",
    [" — следующий взнос", " – по договору", " — 17 028,37 руб.", ", срок оплаты"],
)
def test_sentence_punctuation_is_not_a_suffix(policy, label, tail):
    result = shadow.predict([invoice(REGISTERED + tail, label)], "", "strict")
    assert result.number == REGISTERED.lower()


def payment_note(tail, header="220/331/772"):
    return (
        f"Счёт № {header} от 20.01.2026\n"
        "Назначение платежа: Оплата страховой премии по договору страхования "
        f"КАСКО № 220/331/772{tail}\n{TOTAL}"
    )


@pytest.mark.parametrize("tail", ["-ALPINE мотор Север", "-станок, модель Настольный"])
def test_standalone_bill_and_full_insurance_payment_reference(tail):
    make_payment("220/331/772")
    assert shadow.predict([payment_note(tail)], "", "strict").cents == 1702837


@pytest.mark.parametrize(
    "tail",
    ["-A", "-123", "-ALPINE", "-ALPINE1 номер заказа", "-продление на год", "/2"],
)
def test_payment_reference_cannot_ignore_a_suffix(tail):
    make_payment("220/331/772")
    assert shadow.predict([payment_note(tail)], "", "strict").cents is None


def test_payment_description_needs_a_separate_complete_id():
    make_payment("220/331/772")
    tail = "-ALPINE автомобиль Север"
    text = payment_note(tail)
    assert shadow.predict([payment_note(tail, "99")], "", "strict").cents is None
    make_payment("220/331/772-ALPINE")
    assert shadow.predict([text], "", "strict").cents is None
