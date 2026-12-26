from decimal import Decimal

import pytest

from . import shadow
from .test_observer import make_payment

pytestmark = pytest.mark.django_db

HEADER = "Счёт № 18\nПолис DEMO-80121\nОКВЭД: 49.21 ОКВЭД: 10.51\n"
PRICE = "58 241,62"
WORDS = "Пятьдесят восемь тысяч двести сорок один рубль 62 копейки"
TOTAL = f"\n{PRICE} ({WORDS})"
BLOCK = HEADER + "Стоимость руб. " + PRICE + TOTAL
TABLE = HEADER + "Страховая премия 58\nруб. 241,62" + TOTAL


@pytest.fixture(autouse=True)
def reference():
    # The payment stored by Flow is deliberately different.
    make_payment("DEMO-80121", amount=Decimal("102.05"))


def test_activity_codes_are_not_prices():
    second = HEADER + "Общая сумма " + PRICE + TOTAL
    assert shadow.predict([BLOCK, second], "", "ocr").cents == 5824162
    for value in ("49.21", "ОКВЭД: 49,21", "ОКВЭД: 49.21 руб.", "ОКВЭД: 149.21"):
        assert shadow.predict([BLOCK, second + "\n" + value], "", "ocr").cents is None


def test_ocr_table_permutation_requires_corroboration():
    assert shadow.predict([TABLE, BLOCK], "", "ocr").cents == 5824162
    assert shadow.predict([BLOCK, TABLE], "", "ocr").cents == 5824162
    other = HEADER + "Премия " + PRICE + TOTAL
    assert shadow.predict([TABLE, other], "", "ocr").cents is None
    assert shadow.predict([TABLE, TABLE], "", "ocr").cents is None


@pytest.mark.parametrize(
    "alternate",
    [
        TABLE.replace("58\n", "59\n"),
        TABLE.replace("241,62", "241,67", 1),
        TABLE.replace("премия 58", "премия итого: 58"),
        TABLE.replace("премия 58", "премия 58\nруб. 241,62\n58"),
        TABLE + "\n12 500,84",
        TABLE + "\nВосемь тысяч рублей 00 копеек",
        TABLE + "\nИтого 3 005,08 руб.",
        TABLE + "\nПолис № DEMO-11223",
        TABLE + "\n$",
        TABLE + "\nСчёт аннулирован",
        TABLE.replace(WORDS, ""),
    ],
)
def test_ocr_conflicts_and_warnings_remain_blocked(alternate):
    assert shadow.predict([BLOCK, alternate], "", "ocr").cents is None
