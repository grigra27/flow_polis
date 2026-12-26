import json
import sys
from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from . import one_invoice, shadow
from .one_contract import fingerprint
from .test_observer import FORWARD, REQUEST, User, local, make_email, make_payment

pytestmark = pytest.mark.django_db
BODY = "Счёт во вложении"
DOC = "Счёт № 19\nПолис DEMO-19000\n37 150,00\nТридцать семь тысяч сто пятьдесят рублей 00 копеек"
DIRECT = "Счёт № 19\nПолис DEMO-19000\nИтого: 37 150,00 руб."


@pytest.fixture
def sample(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(one_invoice, "LEDGER", str(tmp_path))
    return make_payment("DEMO-19000", amount=Decimal("37150.00"))


def record(
    sample, obs=None, late=False, status="preliminary", detail="clear", method="strict"
):
    cfg = {"rule": {"parent": "b" * 64}, "task": sample.billing_task.pk}
    shadow.remember(
        cfg,
        late,
        obs,
        method,
        status,
        detail,
        sample.policy.policy_number,
        sample.amount,
    )


def test_independent_ambiguity_and_conflicts(sample):
    assert shadow.predict([DOC], BODY, "strict").kind == "words_and_digits"
    assert shadow.predict([DIRECT], BODY, "layout").kind == "baseline"
    assert shadow.predict([DIRECT, DOC], BODY, "ocr").cents == 3715000
    for views, body, method in [
        ([DOC], "Счёт аннулирован", "strict"),
        ([DOC], "Отправляю дополнительное соглашение", "strict"),
        ([DOC], "Итого: 125,00 руб.", "strict"),
        ([DOC], "Полис № DEMO-772200", "strict"),
        ([DIRECT + "\nСумма прописью пять тысяч рублей 00 копеек"], BODY, "strict"),
        ([DOC.replace("DEMO-19000", "DEMO-190009")], BODY, "strict"),
        ([DOC.replace("37 150,00", "37 150,01")], BODY, "layout"),
        ([DOC, DIRECT.replace("37 150", "17 150")], BODY, "ocr"),
        ([DOC, DIRECT + "\nНе оплачивайте счет"], BODY, "ocr"),
        ([DOC], BODY, "partial"),
        (["Письмо без вложения"], BODY, "strict"),
    ]:
        assert shadow.predict(views, body, method).cents is None
    other = make_payment("DEMO-11111")
    obs = shadow.predict(
        [DIRECT.replace("DEMO-19000", other.policy.policy_number)], BODY, "strict"
    )
    assert obs.number == "demo-11111"
    record(sample, obs)
    assert shadow.report()["prediction"] == {"policy_differs": 1}


def test_receipts_are_private_immutable_and_not_claims(sample, tmp_path):
    record(sample, status="absent", detail="absent", method="none")
    assert not list(tmp_path.iterdir())
    obs = shadow.predict([DOC], BODY, "strict")
    record(sample, obs)
    (p,) = list(tmp_path.iterdir())
    parent = fingerprint(["billy-shadow-v1", "b" * 64, False])
    assert p.name == parent + ".invoice_shadow_result"
    assert p.stat().st_size <= 1024 and p.stat().st_mode & 0o777 == 0o600
    for value in ("DEMO-19000", "demo-19000", DOC, BODY, "3715000", "b" * 64):
        assert value not in p.read_text()
    with pytest.raises(FileExistsError):
        record(sample, obs)
    record(
        sample, None, late=True, status="unconfirmed", detail="no_pdf", method="none"
    )
    output = shadow.report()
    assert output["reason"] == {"words_and_digits": 1, "no_pdf": 1}
    assert output["totals"]["late"] == 1
    assert output["subsequent_actions"] == {
        "match/no_later_send": 1,
        "review/no_later_send": 1,
    }
    p.write_text(p.read_text().replace("words_and_digits", "baseline"))
    assert shadow.report()["totals"]["invalid_receipt"] == 1


@pytest.mark.parametrize(
    ("kind", "accepted", "delta", "expected"),
    [
        (FORWARD, True, 1, "forwarded_same_fields"),
        (FORWARD, False, 1, "not_confirmed"),
        (FORWARD, True, -1, "no_later_send"),
        (REQUEST, True, 1, "requested_again"),
    ],
)
def test_later_actions_not_truth(sample, monkeypatch, kind, accepted, delta, expected):
    record(sample, shadow.predict([DIRECT], BODY, "strict"))
    when = timezone.now() + timedelta(minutes=delta)
    monkeypatch.setattr(timezone, "now", lambda: when)
    e = make_email(
        sample,
        "sent",
        kind=kind,
        attempts=["sent"] if accepted else [],
        author=User.objects.create_user("demo"),
    )
    e.body_text = sample.billing_task.build_alliance_letter_text()
    e.save(update_fields=["body_text"])
    output = shadow.report()
    assert output["subsequent_actions"] == {"match/" + expected: 1}
    assert output["explicit_labels"] == {"unmatched_or_ambiguous": 0}
    if expected == "forwarded_same_fields":
        e.body_text = e.body_text.replace("37 150,00", "37 160,00")
        e.save(update_fields=["body_text"])
        assert shadow.report()["subsequent_actions"] == {
            "match/forwarded_different_fields": 1
        }


def test_explicit_negative_and_unknown(sample, monkeypatch):
    data = StringIO()
    call_command("billy_shadow_report", stdout=data)
    assert json.loads(data.getvalue())["totals"] == {}
    record(sample, shadow.predict([DOC], BODY, "strict"))
    data = StringIO()
    explicit = json.dumps({str(sample.billing_task.pk): "reject", "1000": "accept"})
    monkeypatch.setattr(sys, "stdin", StringIO(explicit))
    call_command("billy_shadow_report", "--labels-stdin", stdout=data)
    result = json.loads(data.getvalue())
    assert result["explicit_labels"] == {"false_pass": 1, "unmatched_or_ambiguous": 1}
    assert "DEMO" not in data.getvalue()
    monkeypatch.setattr(sys, "stdin", StringIO('{"1":"reject","1":"accept"}'))
    with pytest.raises(CommandError):
        call_command("billy_shadow_report", "--labels-stdin", stdout=StringIO())


def test_no_pdf_is_an_abstention(sample):
    record(sample, None, status="unconfirmed", detail="no_pdf", method="none")
    key = str(sample.billing_task.pk)
    assert shadow.report({key: "accept"})["explicit_labels"]["missed_approval"] == 1
    assert shadow.report({key: "reject"})["explicit_labels"]["held_rejection"] == 1


def test_unavailable_prediction_is_not_a_success(sample):
    record(sample)
    assert shadow.report()["reason"] == {"shadow_error": 1}
    assert shadow.report()["prediction"] == {"review": 1}


def test_ocr_guards_all_presentations(sample):
    assert shadow.predict([DIRECT], BODY, "ocr").kind == "single_ocr"
    assert shadow.predict([DIRECT, DIRECT], BODY, "ocr").kind == "single_ocr"
    for suspicious in [
        "Счёт\nНоль пять тысяч рублей 00 копеек\n5 000,00",
        "Счёт\nПять тысяч рублей 00 копеек",
        "Счёт\n5 000,00",
        "Счёт\nПолис № DEMO-66555",
        DIRECT + "\nВосемь тысяч рублей 00 копеек",
    ]:
        assert shadow.predict([DIRECT, DOC, suspicious], BODY, "ocr").cents is None


def test_failed_save_cleans_own_file_only(sample, tmp_path, monkeypatch):
    current = shadow.predict([DOC], BODY, "strict")
    record(sample, current)
    (p,) = list(tmp_path.iterdir())
    initial = p.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(shadow.os, "write", lambda fd, raw: 0)
        with pytest.raises(Exception):
            record(sample, current, late=True)
    assert list(tmp_path.iterdir()) == [p] and p.read_bytes() == initial
