"""Only synthetic Flow mail and private ledgers. No mail backend or AMS."""
import pytest
from django.utils import timezone

from ..contact_book import freeze_request
from . import one_case as case
from .one_contract import Closed, sha
from .test_observer import (
    MONTH,
    REQUEST,
    User,
    OutboundEmailRecipient,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db
TO = "Owner@Insurer.example"
COPIES = ["first@insurer.example", "second@insurer.example"]


def sent(*, copies=True, historical=False, number="ROUTED"):
    owner = User.objects.create_superuser("training-" + number)
    p = make_payment(number, status="requested")
    task = p.billing_task
    task.requested_at = timezone.now()
    task.save()
    mail = make_email(p, "sent", attempts=("sent",), author=owner, address=TO)
    payload = case.build_insurer_request_email_payload(task, [TO])
    payload["cc"] = COPIES.copy() if copies else []
    for address in payload["cc"]:
        OutboundEmailRecipient.objects.create(
            email=mail, recipient_type="cc", address=address
        )
    freeze_request(
        task, payload, dict(to=[TO], cc=payload["cc"], rule_id=11, version=7)
    )
    mail.metadata = payload["metadata"]
    if historical:
        mail.metadata.pop("billing_request_v1")
        mail.metadata["address_book"].pop("evidence")
    code = case.build_technical_code(mail.content_type, task.pk)
    mail.message_id = f"<training.{code.lower()}@training.example>"
    mail.headers = case.build_headers(
        mail.content_type, task.pk, REQUEST, mail.message_id
    )
    mail.subject = payload["subject"]
    mail.body_text = case.append_technical_code_to_text(payload["body_text"], code)
    mail.body_html = case.append_technical_code_to_html(payload["body_html"], code)
    mail.save()
    cfg = dict(
        owner=owner.pk,
        payment=p.pk,
        policy=p.policy_id,
        branch=p.policy.branch_id,
        insurer=p.policy.insurer_id,
        task=task.pk,
        mail=mail.pk,
        recipient=case.recipient_binding(mail),
        period=MONTH["period"],
        ledger="unused",
        rule=dict(parent=sha(mail.message_id), source="a" * 64),
    )
    return mail, cfg


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("copies", [False, True])
def test_sent_book_roles_ignore_new_directory(monkeypatch, copies, historical):
    mail, cfg = sent(copies=copies, historical=historical)
    revision, parent, author = case.snapshot(cfg, with_sender=True)
    assert parent == mail.message_id and author == sha(TO.lower())
    assert (cfg["recipient"] != sha(TO)) == copies
    cfg["rule"]["revision"] = revision
    insurer = mail.content_object.payment_schedule.policy.insurer
    insurer.email_primary = "different@example.org"
    insurer.email_secondary = COPIES[0]
    insurer.save()
    from apps.address_book import services

    monkeypatch.setattr(
        services, "suggest", lambda **kw: pytest.fail("no live rule lookup")
    )
    with read_only(monkeypatch):
        assert case.snapshot(cfg, details=True, with_sender=True)[-1] == author
        assert case.snapshot(cfg) == (revision, parent)


@pytest.mark.parametrize(
    "change",
    [
        "version",
        "role",
        "copy",
        "amount",
        "subject",
        "task",
        "removed",
        "manual",
        "duplicate",
        "other_parent",
        "no_smtp",
        "paid",
        "header",
        "no_evidence",
        "other_type",
    ],
)
def test_invalid_or_ambiguous_request_never_opens(change):
    mail, cfg = sent()
    p = mail.content_object.payment_schedule
    book = mail.metadata["address_book"]
    if change == "version":
        book["version"] += 1
    elif change == "role":
        mail.recipients.filter(address=COPIES[0]).update(recipient_type="to")
    elif change == "copy":
        mail.recipients.filter(address=COPIES[0]).update(
            address="third@insurer.example"
        )
    elif change == "amount":
        mail.metadata["billing_request_v1"]["amount"] = "0.00"
    elif change == "subject":
        mail.subject += " invalid"
    elif change == "task":
        book["task"] += 1
    elif change == "removed":
        mail.metadata.pop("address_book")
    elif change == "manual":
        book["mode"] = "manual"
    elif change == "duplicate":
        another = make_email(make_payment("other"), "sent", attempts=("sent",))
        another.message_id = mail.message_id
        another.save()
    elif change == "other_parent":
        cfg["rule"]["parent"] = "f" * 64
    elif change == "no_smtp":
        mail.delivery_attempts.update(provider_response="")
    elif change == "paid":
        p.paid_date = p.due_date
        p.save()
    elif change == "header":
        mail.headers["Message-ID"] = "<conflict@training.example>"
    elif change == "other_type":
        book["payment_id"] = str(book["payment_id"])
    else:
        mail.metadata.pop("billing_request_v1")
    mail.save()
    with pytest.raises(Closed):
        case.snapshot(cfg)


def test_missing_or_duplicate_role_not_a_supported_route():
    rule = dict(rule_id=1, version=1, to=[TO], cc=COPIES)
    assert case.valid_book_route(rule)
    for change in (
        dict(cc=[TO.upper()]),
        dict(cc=[COPIES[0]] * 2),
        dict(cc=["bad"]),
        dict(to=[TO, COPIES[1]]),
        dict(to=[]),
        dict(version=None),
        dict(to=["unsafe\r\n@training.example"]),
        dict(rule_id=True),
    ):
        assert not case.valid_book_route({**rule, **change})


def test_legacy_single_receipt_survives_directory_edit(client, monkeypatch, tmp_path):
    from . import one_invoice
    from .test_invoice_list import signed_payment
    from .test_observer import detail

    ledger = str(tmp_path.resolve())
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    monkeypatch.setenv(case.ENV, "synthetic")
    owner = User.objects.create_superuser("owner-existing")
    client.force_login(owner)
    mail = signed_payment(owner, "FIRST", ledger)
    p = mail.content_object.payment_schedule
    insurer = p.policy.insurer
    insurer.email_primary = "changed@training.example"
    insurer.save()
    with read_only(monkeypatch):
        result = client.get(detail(p), MONTH, secure=True).context
        assert result["one_reply"]["equal"]


@pytest.mark.parametrize(
    "change", ["unconfirmed", "removed", "bad_version", "conflicting_scope"]
)
def test_outside_without_old_book_evidence_requires_review(change):
    mail, cfg = sent(copies=False, historical=True)
    book = mail.metadata["address_book"]
    if change == "unconfirmed":
        book.update(mode="manual", rule_id=None, version=None)
    elif change == "removed":
        del mail.metadata["address_book"]
    elif change == "bad_version":
        book["version"] = None
    else:
        book["branch_id"] += 1
    mail.save(update_fields=["metadata"])
    with pytest.raises(Closed):
        case.snapshot(cfg)


def test_consent_probe_with_no_author_check_stays_closed(monkeypatch):
    mail, cfg = sent()
    cfg["rule"]["revision"] = case.snapshot(cfg)[0]
    monkeypatch.setattr(case, "config", lambda: cfg)
    monkeypatch.setattr(case, "identity", lambda request, config: None)
    with pytest.raises(Closed):
        case.checked(None, cfg)
