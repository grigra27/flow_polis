import pytest

from . import one_case, one_invoice
from .one_contract import Closed, sha
from .test_invoice_list import signed_payment
from .test_observer import (
    MONTH,
    OutboundEmailRecipient,
    User,
    detail,
    index,
    local,
    read_only,
)

pytestmark = pytest.mark.django_db
MAIN = "only@training.example"
SECOND = "another@training.example"


def test_recipient_identity():
    digest = one_case.recipient_digest
    assert digest([MAIN]) == sha(MAIN)
    pair = digest([MAIN, SECOND])
    assert pair not in (sha(MAIN), sha(SECOND), digest([SECOND, MAIN]))
    for invalid in (
        [],
        [MAIN, MAIN.upper()],
        [MAIN, "bad"],
        [MAIN, SECOND, "x@y.test"],
    ):
        with pytest.raises(Closed):
            digest(invalid)


@pytest.fixture
def pair(tmp_path, client, monkeypatch):
    ledger = str(tmp_path.resolve())
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    owner = User.objects.create_superuser("pair-owner")
    client.force_login(owner)
    return signed_payment(owner, "PAIR", ledger, second=SECOND)


def test_one_pair_one_receipt(pair, client, monkeypatch, tmp_path):
    card = detail(pair.content_object.payment_schedule)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert len(before) == 4
    assert one_case.recipient_binding(pair) == one_case.recipient_digest([MAIN, SECOND])
    monkeypatch.delenv(one_case.ENV, raising=False)
    with read_only(monkeypatch):
        for url, params in ((index(), MONTH | {"scope": "all"}), (card, MONTH)):
            text = client.get(url, params, secure=True).content.decode()
            assert "Один запрос на два адреса" in text
            assert "private@training.example" not in text
    monkeypatch.setenv(one_case.ENV, "synthetic")
    with read_only(monkeypatch):
        text = client.get(
            index(), MONTH | {"scope": "all"}, secure=True
        ).content.decode()
        assert text.count("Предварительно совпадает") == 1
        result = client.get(card, MONTH, secure=True).context
        assert result["one_reply"]["equal"] and result["handover"]
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize(
    "change", ["cc", "drop", "replace", "duplicate", "snapshot", "directory", "extra"]
)
def test_pair_changed_requires_review(pair, client, monkeypatch, change):
    monkeypatch.setenv(one_case.ENV, "synthetic")
    recipient = pair.recipients.get(address=SECOND)
    if change == "cc":
        recipient.recipient_type = "cc"
        recipient.save()
    elif change == "drop":
        recipient.delete()
    elif change == "replace":
        recipient.delete()
        OutboundEmailRecipient.objects.create(email=pair, address=SECOND)
    elif change == "duplicate":
        recipient.address = MAIN.upper()
        recipient.save()
    elif change == "snapshot":
        pair.metadata["insurer_emails_snapshot"] = [MAIN]
        pair.save(update_fields=["metadata"])
    elif change == "directory":
        company = pair.content_object.payment_schedule.policy.insurer
        company.email_secondary = "other@training.example"
        company.save()
    else:
        OutboundEmailRecipient.objects.create(
            email=pair, address="other@training.example"
        )
    card = detail(pair.content_object.payment_schedule)
    with read_only(monkeypatch):
        result = client.get(card, MONTH, secure=True).context
        assert result["one_reply"]["status"] == "stale" and not result["handover"]
        assert (
            "Ручная проверка"
            in client.get(
                index(), MONTH | {"scope": "all"}, secure=True
            ).content.decode()
        )


def test_waiting_pair_display_keeps_signed_binding(client, tmp_path, monkeypatch):
    # An existing signed waiting result for one request with two recipients.
    ledger = str(tmp_path.resolve())
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    monkeypatch.setenv(one_case.ENV, "synthetic")
    owner = User.objects.create_superuser("waiting-owner")
    client.force_login(owner)
    pair = signed_payment(owner, "WAIT", ledger, second=SECOND, waiting=True)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with read_only(monkeypatch):
        listing = client.get(index(), MONTH | {"scope": "all"}, secure=True)
        card = client.get(
            detail(pair.content_object.payment_schedule), MONTH, secure=True
        )
        assert card.context["one_reply"]["status"] == "absent"
        assert not card.context["handover"]
        for page in (listing, card):
            html = page.content.decode()
            assert "Прямого ответа пока нет" in html
            assert "Не отправляйте запрос повторно" in html
            assert "private@training.example" not in html
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
