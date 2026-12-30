"""One PDF, no sends. All documents, identities and signatures are synthetic."""
from hashlib import sha256
from types import SimpleNamespace
import time

import pytest

from . import forward_original as private, pilot_letters as letters, pilot_original
from .one_contract import Closed, fingerprint, sha
from .test_forward_projects import case, binding, local, OutboundEmail, forward_rule
from ..models import BillyQuestionEvent
from .test_confirmation import approve

pytestmark = pytest.mark.django_db
active_policy = pilot_original.active_policy


@pytest.fixture
def transfer(case, binding, monkeypatch, tmp_path):
    c = case
    ref, envelope, _ = binding
    pilot_original.receipt_path(**ref).unlink()
    identity = envelope["data"]["identity"]
    ledger = tmp_path / "pilot"
    ledger.mkdir(mode=0o700)
    now = int(time.time())
    sender = letters.SENDER
    cfg = dict(
        owner=c.owner.pk,
        forward=c.p.pk,
        request=None,
        since=now - 2,
        until=now + 1100,
        profile=letters.PROFILE,
        gmail_sha256=c.policy["gmail_sha256"],
        sender_sha256=sha(sender),
    )
    monkeypatch.setattr(letters, "LEDGER", str(ledger))
    monkeypatch.setattr(
        letters, "control", lambda name: cfg if name == "policy.json" else None
    )
    monkeypatch.setattr(pilot_original, "active_policy", active_policy)
    rule = forward_rule(c.p)
    c.independent()

    def snap(**kw):
        return private.snapshot(identity, cfg, c.policy, "f" * 40, **kw)

    def info(ticket, pdf=b"%PDF-1.7\nDEMO-F\n%%EOF"):
        return dict(
            case=fingerprint(ticket),
            proof="b" * 64,
            size=len(pdf),
            sha256=sha256(pdf).hexdigest(),
            until=now + 900,
            ready_draft=True,
        )

    return SimpleNamespace(
        **vars(c),
        snap=snap,
        cfg=cfg,
        info=info,
        rule=rule,
        identity=identity,
        ref=ref,
        sender=sender,
    )


def test_requires_prepared_unchanged_project_and_approved_target(transfer, client):
    c = transfer
    with pytest.raises(Closed):
        c.snap()
    assert c.run()["created"] == 1
    with pytest.raises(Closed):
        c.snap()
    from django.urls import reverse

    url = reverse(
        "policies:installments",
        query={"period": c.p.due_date.strftime("%Y-%m"), "scope": "confirmation"},
    )
    assert client.get(url, secure=True).context["confirmation_count"] == 1
    approve(client, c.p, "forward")
    assert client.get(url, secure=True).context["confirmation_count"] == 0
    ticket, _, _, _ = c.snap()
    assert c.card()["handover"]["original_state"] == "missing"
    with pytest.raises(Closed):
        private.reserve(c.snap(), dict(c.info(ticket), case="0" * 64))
    c.policy["exclude"] = [c.p.pk]
    with pytest.raises(Closed):
        c.snap()
    c.policy["exclude"] = []
    c.policy["gmail_sha256"] = "e" * 64
    with pytest.raises(Closed):
        c.snap()
    c.policy["gmail_sha256"] = c.cfg["gmail_sha256"]
    c.rule.version += 1
    c.rule.save(update_fields=["version"])
    with pytest.raises(Closed):
        c.snap()
    assert c.run()["created"] == 1
    with pytest.raises(Closed):
        private.reserve(c.snap(), c.info(ticket))
    assert private.status(c.p.pk) == "missing"
    BillyQuestionEvent.objects.create(
        payment_id=c.p.pk,
        period_code="2027-01",
        version=1,
        reason="forward_rule",
        title="Сверьте.",
        owner_id=c.owner.pk,
        owner_name="Демо",
        open=True,
        since=c.p.updated_at,
        private=False,
    )
    with pytest.raises(Closed):
        c.snap()


def test_lost_response_wrong_pdf_no_second_attempt(transfer, client):
    c = transfer
    c.run()
    approve(client, c.p, "forward")
    snapshot = c.snap()
    ticket, text, book, legacy = snapshot
    info = c.info(ticket)
    permit = private.reserve(snapshot, info)
    assert permit["text"] == text and "@" not in str(permit)
    assert not legacy.unused()
    assert c.card()["handover"]["original_state"] == "unconfirmed"
    with pytest.raises(Closed):
        private.reserve(snapshot, info)
    with pytest.raises(Closed):
        c.snap()
    bad = dict(
        end=True,
        case=info["case"],
        evidence=fingerprint(info),
        file=dict(sha256="d" * 64, size=info["size"]),
        created={},
        draft={},
    )
    with pytest.raises(Closed):
        private.finish(c.snap(final=True), c.cfg, c.identity, info, bad)
    assert private.status(c.p.pk) == "unconfirmed" and book.read("result") is None
    assert not pilot_original.receipt_path(**c.ref).exists()
    assert not c.run()["created"] and OutboundEmail.objects.count() == 1


def test_legacy_slot_and_changed_amount_stop_before_import(transfer, client):
    c = transfer
    c.run()
    approve(client, c.p, "forward")
    *_, legacy = c.snap()
    legacy.save("start", {"plan": "b" * 64})
    with pytest.raises(Closed):
        c.snap()
    c.p.amount += 1
    c.p.save(update_fields=["amount"])
    with pytest.raises(Closed):
        c.snap(final=True)
    assert private.status(c.p.pk) == "missing"


def test_confirmed_result_and_stale_marker(transfer, monkeypatch, client):
    c = transfer
    c.run()
    approve(client, c.p, "forward")
    snapshot = c.snap()
    ticket, text, book, legacy = snapshot
    info = c.info(ticket)
    private.reserve(snapshot, info)
    meta = dict(
        filename="invoice.pdf",
        attachment_id="F" * 24,
        profile=letters.PROFILE,
        expires_at=info["until"],
        size=info["size"],
        sha256=info["sha256"],
    )
    op = "f" * 32
    gmail = letters.validate(c.cfg)
    delivery = dict(
        subject=text["subject"],
        to=[gmail],
        cc=[],
        bcc=[],
        sensitive=False,
        content_expired=False,
        accepted_at=int(time.time()),
    )
    created = dict(
        operation_id=op,
        version=1,
        state="draft",
        profile=letters.PROFILE,
        message_id=f"<{op}@on-linebroker.ru>",
        sent_copy=None,
        acceptance_uncertain=False,
        recipient_details_pruned=False,
        continuation_of=None,
        reconciliation_required=False,
        delivery=delivery,
        published=False,
        can_send_via_mcp=False,
        draft_mode="private",
        send_block_reason="interactive_send_disabled",
    )
    for status in ("accepted", "refused", "unknown", "unspecified"):
        created["smtp_" + status] = []
        created["smtp_" + status + "_count"] = 0
    attachment = dict(
        id=meta["attachment_id"],
        name="invoice.pdf",
        mime="application/pdf",
        size=info["size"],
        sha256=info["sha256"],
        source_folder=None,
    )
    draft = dict(
        created,
        mode="new",
        source=None,
        sent_folder="Sent",
        drafts_folder="Drafts",
        body=text["body"],
        body_html=text["body_html"],
        subject=text["subject"],
        attachments=[attachment],
        to=[gmail],
        cc=[],
        bcc=[],
        sensitive=False,
        body_format="flow",
        reason="DE-50 · forward",
    )
    draft["from"] = c.sender
    result = dict(
        end=True,
        case=info["case"],
        evidence=fingerprint(info),
        file=meta,
        created=created,
        draft=draft,
    )
    final = c.snap(final=True)
    assert private.finish(final, c.cfg, c.identity, info, result) == dict(
        confirmed=True
    )
    assert c.card()["handover"]["original_state"] == "draft"
    assert not c.run()["created"] and OutboundEmail.objects.count() == 1
    assert legacy.read("probe") is None and legacy.read("result") is None
    for step in ("start", "result"):
        raw = book.path(step).read_bytes()
        assert len(raw) <= 1024 and b"@" not in raw and op.encode() not in raw
    with pytest.raises(Closed):
        private.finish(final, c.cfg, c.identity, info, result)
    c.rule.version += 1
    c.rule.save(update_fields=["version"])
    assert c.run()["created"] == 1 and c.card()["handover"]["original_state"] == "stale"
    with pytest.raises(Closed):
        c.snap()
    book.path("result").write_text("{}")
    assert c.card()["handover"]["original_state"] == "unconfirmed"
