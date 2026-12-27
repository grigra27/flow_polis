from copy import deepcopy
import secrets
import sys
from types import SimpleNamespace

import pytest
from . import pilot_letters as pilot
from .one_contract import Closed, sha
from .test_invoice_list import signed_payment
from .test_observer import local, make_payment, read_only, User, OutboundEmailRecipient

pytestmark = pytest.mark.django_db


@pytest.fixture
def sample(monkeypatch, tmp_path, settings):
    directory = tmp_path.resolve()
    directory.chmod(0o700)
    ledger = directory / "ledger"
    ledger.mkdir(mode=0o700)
    owner = User.objects.create_superuser("owner-demo")
    mail = signed_payment(owner, "DEMO-F", str(directory))
    pending = make_payment("DEMO-R", company="Учебная СК")
    insurer = pending.policy.insurer
    insurer.email_primary = "first@training.example"
    insurer.email_secondary = "second@training.example"
    insurer.save()
    gmail = secrets.token_hex(18) + "@" + "gmail.com"
    settings.COMMUNICATIONS_BCC_EMAILS = gmail
    sender = pilot.SENDER
    now = int(pilot.time.time())
    cfg = dict(
        owner=owner.pk,
        since=now - 5,
        until=now + 600,
        profile=pilot.PROFILE,
        request=pending.pk,
        forward=mail.content_object.payment_schedule_id,
        gmail_sha256=sha(gmail),
        sender_sha256=sha(sender),
    )
    controls = {"policy.json": cfg}
    doc = dict(
        payment_id=cfg["forward"],
        request_id=mail.pk,
        verified=True,
        filename="invoice.pdf",
        size=20,
        sha256="a" * 64,
        attachment_id="A" * 24,
    )

    def original(*, payment_id, request_id):
        assert (payment_id, request_id) == (cfg["forward"], mail.pk)
        return deepcopy(doc)

    monkeypatch.setitem(
        sys.modules,
        __package__ + ".pilot_original",
        SimpleNamespace(verified_original=original),
    )
    monkeypatch.setattr(pilot, "LEDGER", str(ledger))
    monkeypatch.setattr(pilot, "control", lambda name: deepcopy(controls.get(name)))
    return SimpleNamespace(
        directory=directory,
        ledger=ledger,
        owner=owner,
        mail=mail,
        gmail=gmail,
        sender=sender,
        now=now,
        cfg=cfg,
        controls=controls,
        doc=doc,
        settings=settings,
    )


def params(s, kind="forward"):
    return dict(kind=kind)


def returned(s, kind="forward"):
    data = params(s, kind)
    content = pilot.exchange("prepare", data)["arguments"]["content"]
    op = "e" * 32
    delivery = dict(
        subject=content["subject"],
        to=[s.gmail],
        cc=[],
        bcc=[],
        sensitive=False,
        content_expired=False,
        accepted_at=s.now,
    )
    status = dict(
        operation_id=op,
        version=1,
        state="draft",
        profile=pilot.PROFILE,
        message_id="<" + op + "@on-linebroker.ru>",
        sent_copy=None,
        acceptance_uncertain=False,
        recipient_details_pruned=False,
        continuation_of=None,
        reconciliation_required=False,
        delivery=delivery,
    )
    for group in ("accepted", "refused", "unknown", "unspecified"):
        status["smtp_" + group] = []
        status["smtp_" + group + "_count"] = 0
    content.pop("attachment_ids")
    draft = dict(deepcopy(status), **content)
    draft.update(
        {
            "from": s.sender,
            "mode": "new",
            "published": False,
            "source": None,
            "sent_folder": "Sent",
            "drafts_folder": "Drafts",
            "attachments": []
            if kind == "request"
            else [pilot.original(s.cfg["forward"], s.mail.pk)],
        }
    )
    return dict(**data, created=status, draft=draft)


def approve(s, data):
    review = pilot.exchange("review", data)
    s.controls[data["kind"] + ".approved.json"] = {
        k: review[k] for k in ("kind", "seal")
    }


def test_both_slots(sample, monkeypatch):
    s = sample
    bcc = OutboundEmailRecipient.objects.filter(recipient_type="bcc")
    assert bcc.count() == 1
    with read_only(monkeypatch):
        for kind in pilot.KINDS:
            data = returned(s, kind)
            draft = data["draft"]
            assert draft["to"] == [s.gmail] and not draft["cc"] and not draft["bcc"]
            assert (
                draft["subject"].startswith("СТРАХОВАНИЕ — Счет — ")
                and "@" not in draft["body"]
            )
            assert len(draft["attachments"]) == int(kind == "forward")
            with pytest.raises(Closed):
                pilot.exchange("release", data)
            approve(s, data)
            assert pilot.exchange("release", data) == dict(
                tool="send_assistant_draft",
                arguments=dict(operation_id="e" * 32, version=1),
            )
            with pytest.raises(Closed):
                pilot.exchange("release", data)
            with pytest.raises(Closed):
                pilot.exchange("prepare", params(s, kind))
    assert bcc.count() == 1
    assert all(
        s.gmail not in p.read_text() and "DEMO" not in p.read_text()
        for p in s.ledger.iterdir()
    )


@pytest.mark.parametrize(
    "field",
    [
        "cc",
        "bcc",
        "to",
        "duplicate",
        "delivery",
        "reply_to",
        "resent",
        "extra",
        "profile",
        "mode",
        "sender",
        "subject",
        "body",
        "signature",
        "body_html",
        "old_signature",
        "id",
        "hash",
        "size",
        "name",
        "pdf",
        "next_offset",
        "edited",
        "published",
        "unknown",
        "operation",
        "replaced",
        "expired",
        "pin",
        "source",
        "approval",
        "absent",
        "history",
        "role",
    ],
)
def test_tamper(sample, field):
    s = sample
    data = returned(s)
    approve(s, data)
    d = data["draft"]
    other = "extra@training.example"
    if field in ("cc", "bcc", "to"):
        d[field] = [other]
    elif field == "duplicate":
        d["to"] *= 2
    elif field == "delivery":
        d["delivery"]["bcc"] = [other]
    elif field in ("reply_to", "resent", "extra", "next_offset"):
        d[field] = other
    elif field == "profile":
        data["created"]["profile"] = d["profile"] = "read_only"
    elif field == "mode":
        d["mode"] = "reply_all"
    elif field == "sender":
        d["from"] = other
    elif field in ("body", "subject", "body_html"):
        d[field] = "altered"
    elif field == "old_signature":
        d["body"] += "\n\nУчебная подпись"
    elif field == "signature":
        d["body"] += "!"
    elif field in ("id", "size", "name"):
        d["attachments"][0][field] = "changed"
    elif field == "hash":
        d["attachments"][0]["sha256"] = "d" * 64
    elif field == "pdf":
        d["attachments"].clear()
    elif field == "edited":
        d["version"] = 2
    elif field == "published":
        d["published"] = True
    elif field == "unknown":
        d["state"] = "delivery_unknown"
    elif field == "operation":
        d["operation_id"] = "d" * 32
    elif field == "replaced":
        s.doc["sha256"] = "e" * 64
    elif field == "expired":
        s.cfg["until"] = s.now - 2
    elif field == "pin":
        s.settings.COMMUNICATIONS_BCC_EMAILS = "x" + s.gmail
    elif field == "source":
        s.doc["request_id"] += 1
    elif field == "approval":
        s.controls["forward.approved.json"]["seal"] = "d" * 64
    elif field == "absent":
        del s.controls["forward.approved.json"]
    elif field == "history":
        s.mail.status = "failed"
        s.mail.save()
    elif field == "role":
        s.owner.is_active = False
        s.owner.save()
    with pytest.raises(Closed):
        pilot.exchange("release", data)
    assert not list(s.ledger.glob("*.result"))


@pytest.mark.parametrize(
    "bad",
    [
        "attachment_id",
        "verified",
        "missing",
        "address",
        "extra",
        "cfg",
        "task",
        "double",
    ],
)
def test_prepare_closed(sample, bad):
    s = sample
    data = params(s)
    if bad == "attachment_id":
        s.doc["attachment_id"] = None
    elif bad == "verified":
        s.doc["verified"] = False
    elif bad == "missing":
        s.doc.clear()
    elif bad == "address":
        s.settings.COMMUNICATIONS_BCC_EMAILS += "\r\nBcc: extra@training.example"
    elif bad == "extra":
        data["cc"] = []
    elif bad == "cfg":
        s.cfg["profile"] = "read_only"
    elif bad == "task":
        task = s.mail.content_object
        task.comment = "manual"
        task.save()
    else:
        pilot.exchange("prepare", data)
    with pytest.raises((Closed, TypeError, FileExistsError)):
        pilot.exchange("prepare", data)


@pytest.mark.parametrize(
    "mode", ["empty", "two", "duplicate", "wrong", "external", "injected", "no_pin"]
)
def test_no_address_override(sample, mode):
    s = sample
    data = params(s, "request")
    if mode == "injected":
        data["gmail"] = s.gmail
    elif mode == "no_pin":
        s.cfg["gmail_sha256"] = ""
    else:
        s.settings.COMMUNICATIONS_BCC_EMAILS = {
            "empty": "",
            "two": s.gmail + ";x@training.example",
            "duplicate": s.gmail + "," + s.gmail,
            "wrong": "y" + s.gmail,
            "external": "only@training.example",
        }[mode]
    with pytest.raises(Closed):
        pilot.exchange("prepare", data)
    assert not list(s.ledger.iterdir())


def test_preview(sample):
    for kind in pilot.KINDS:
        preview = pilot.exchange("preview", params(sample, kind))
        assert (
            preview["recipient_verified"] and not preview["cc"] and not preview["bcc"]
        )
        assert "Рабочий маршрут не подтверждён" not in preview["body"]
        assert preview["body"].endswith(pilot.SIGN_OFF)
        assert "<strong>" in preview["body_html"]
        assert "@" not in str(preview)
    assert not list(sample.ledger.iterdir())


def test_only_one_payment_enabled(sample):
    sample.cfg["forward"] = None
    assert pilot.exchange("preview", params(sample, "request"))["recipient_verified"]
    with pytest.raises(Closed):
        pilot.exchange("preview", params(sample))


def test_unchanged_staff_bcc_after_both(sample):
    initial = sample.settings.COMMUNICATIONS_BCC_EMAILS
    for kind in pilot.KINDS:
        data = returned(sample, kind)
        approve(sample, data)
        assert sample.settings.COMMUNICATIONS_BCC_EMAILS == initial
        sample.settings.COMMUNICATIONS_BCC_EMAILS = "x" + initial
        with pytest.raises(Closed):
            pilot.exchange("release", data)
        sample.settings.COMMUNICATIONS_BCC_EMAILS = initial
    assert not list(sample.ledger.glob("*.result"))


def test_atomic_release(sample, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    data = returned(sample)
    approve(sample, data)
    project = pilot.project(sample.cfg, "forward")
    ready = Barrier(2)

    def snapshot(*args):
        ready.wait(timeout=5)
        return project

    monkeypatch.setattr(pilot, "project", snapshot)

    def click(_):
        try:
            return pilot.exchange("release", data)["tool"]
        except (FileExistsError, Closed):
            return "blocked"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(click, range(2))) == ["blocked", "send_assistant_draft"]
