import json
import time
from decimal import Decimal
from uuid import uuid4

import pytest
from django.template.loader import render_to_string

from . import grok_advice as advice
from .one_contract import Closed
from .one_reply import Book

PDF = "Счёт № 88\nПолис № DEMO-12\nИтого к оплате 24 900 руб."
BODY = "Предыдущий счёт аннулирован. Новый счёт действует?"
PLAN = Decimal("24900")


def test_exceptions():
    def pick(status, body=BODY, pdf=PDF):
        return advice.fragments(status, body, pdf, "DEMO-12", PLAN)

    assert pick("conflict", "По прежнему счёту к оплате 25 100 руб.")
    for kind in ("amount", "absent", "document", "policy", "preliminary", "conflict"):
        assert not pick(kind)
    assert not pick("withdrawal", "Счёт аннулирован.")
    assert not pick("withdrawal", BODY + " пароль скрыт")
    assert not pick("withdrawal", pdf=PDF.replace("DEMO-12", "DEMO-99"))
    assert not pick("withdrawal", pdf=PDF.split("Итого")[0])


def test_verified_advice(tmp_path):
    book = Book(dict(ledger=str(tmp_path.resolve()), rule=dict(parent="a" * 64)))
    now = int(time.time())
    record = dict(
        step="result",
        pdf="strict",
        detail="withdrawal",
        status="withdrawal",
        revision="b" * 64,
        at=now,
    )

    def begin():
        return advice.reserve(
            book,
            record,
            dict(body=BODY + "\nprivate@example.test", invoice=PDF),
            "DEMO-12",
            PLAN,
            now + 300,
        )

    record["pdf"] = "ocr"
    assert begin() is None
    record["pdf"] = "strict"
    request = begin()
    assert "DEMO" not in json.dumps(request) and "private" not in json.dumps(request)
    assert advice.display(book, record)["waiting"]
    with pytest.raises(FileExistsError):
        begin()
    uid = request["task"]["id"]
    ack = dict(
        accepted=True, receipt=str(uuid4()), origin="remote_mcp", id=uid, version=1
    )
    answer = dict(
        id=uid,
        version=1,
        classification="invoice",
        amount_rub=24900,
        mismatch=False,
        human_review=True,
        reason="Сверьте замену счёта.",
    )

    def submit(**changes):
        advice.accept(
            book,
            record,
            dict(ack=ack, binding=request["binding"], result={**answer, **changes}),
        )

    for changes in [
        dict(version=2),
        dict(id=str(uuid4())),
        dict(amount_rub=1),
        dict(mismatch=True),
        dict(human_review=False),
        dict(reason="https://example.test"),
    ]:
        with pytest.raises(Closed):
            submit(**changes)
    submit()
    with pytest.raises(FileExistsError):
        submit()
    view = advice.display(book, record)
    html = render_to_string("billing/observer/grok_advice.html", {"advice": view})
    assert view["receipt"] == ack["receipt"]
    assert answer["reason"] in html and ack["receipt"] not in html
    assert advice.display(book, dict(record, revision="c" * 64)) == {"stopped": True}
