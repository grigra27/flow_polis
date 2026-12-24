import json
import time

import pytest

from . import one_invoice as invoice, pilot_original as original
from .one_contract import Closed, fingerprint, sha
from .test_invoice_list import signed_payment
from .test_observer import User, local

pytestmark = pytest.mark.django_db


@pytest.fixture
def binding(monkeypatch, tmp_path):
    base = tmp_path.resolve()
    base.chmod(0o700)
    owner = User.objects.create_superuser("pilot-case")
    mail = signed_payment(owner, "DEMO-F", str(base))
    parent = sha(mail.message_id)
    payment = mail.content_object.payment_schedule_id
    audience = invoice.signature(
        [owner.pk, "polis.insflow.ru", payment, "2027-01", parent]
    )
    previous = parent
    for step in ("start", "probe", "callback", "result"):
        path = base / (parent + ".invoice_batch_" + step)
        rec = json.loads(path.read_bytes())
        rec.pop("signature")
        rec.update(previous=previous, audience=audience)
        rec["signature"] = invoice.signature(rec)
        path.write_text(json.dumps(rec, separators=(",", ":")))
        previous = fingerprint(rec)
    monkeypatch.setattr(invoice, "LEDGER", str(base))
    monkeypatch.setattr(original, "RECEIPT", base / "test-receipt")
    monkeypatch.setattr(original, "active_policy", lambda identity: "f" * 64)
    src = "a" * 64
    ref = dict(payment_id=payment, request_id=mail.pk)
    identity = dict(
        **ref,
        owner_id=owner.pk,
        source=src,
        owner_tag=invoice.signature(["DE12B", owner.pk, src]),
    )
    target, *_ = original.current(**identity)
    now = int(time.time())
    meta = dict(
        filename="invoice.pdf",
        attachment_id="F" * 24,
        profile=original.PROFILE,
        expires_at=now + 500,
        size=48,
        sha256="c" * 64,
    )
    envelope = original.seal(identity, target, meta, now + 300, evidence="e" * 64)
    original.receipt_path(**ref).write_text(json.dumps(envelope))
    original.receipt_path(**ref).chmod(0o600)
    return ref, envelope, path


def test_signed_original(binding, monkeypatch):
    ref, envelope, path = binding
    assert original.verified_original(**ref)["attachment_id"] == "F" * 24
    for key in ref:
        assert original.verified_original(**dict(ref, **{key: ref[key] + 1})) is None
    modified = json.loads(path.read_text())
    modified["bill"] += 1
    path.write_text(json.dumps(modified))
    assert original.verified_original(**ref) is None


def test_file_swap_policy_expiry(binding, monkeypatch):
    ref, envelope, path = binding
    with monkeypatch.context() as m:
        m.setattr(original, "active_policy", lambda identity: "0" * 64)
        assert original.verified_original(**ref) is None
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: envelope["data"]["until"])
        assert original.verified_original(**ref) is None
    envelope["data"]["file"]["attachment_id"] = "M" * 24
    original.receipt_path(**ref).write_text(json.dumps(envelope))
    assert original.verified_original(**ref) is None
    with pytest.raises(Closed):
        original.validate_file(dict(envelope["data"]["file"], profile="personal_grok"))


def test_payment_window_and_slot(monkeypatch):
    from datetime import date
    from . import pilot_letters
    from .test_observer import make_payment

    first = make_payment("NEXT", due=date(2027, 2, 15))
    second = make_payment("OTHER", due=date(2027, 2, 17))
    with pytest.raises(Closed):
        pilot_letters.forward_month(first.pk)
    monkeypatch.setattr(pilot_letters.timezone, "localdate", lambda: date(2027, 1, 18))
    assert pilot_letters.forward_month(first.pk) == date(2027, 2, 1)
    key = pilot_letters.slot({"forward": first.pk}, "forward")
    assert key == pilot_letters.slot({"forward": first.pk, "since": 2}, "forward")
    assert key != pilot_letters.slot({"forward": second.pk}, "forward")


def test_modified_forward_closes_receipt(binding, monkeypatch):
    from . import pilot_letters

    ref, envelope, _ = binding
    assert original.verified_original(**ref)
    monkeypatch.setattr(
        pilot_letters.handover, "resolve", lambda *args: {"ready": True, "version": 99}
    )
    assert original.verified_original(**ref) is None
    with pytest.raises(Closed):
        original.seal(
            envelope["data"]["identity"],
            envelope["data"]["target"],
            envelope["data"]["file"],
            int(time.time()) + 10,
            evidence=None,
        )
