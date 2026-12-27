import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import one_case as case, one_invoice as invoice
from .invoice_list import label
from .one_contract import fingerprint, sha
from .one_reply import Book
from .test_observer import (
    MONTH,
    REQUEST,
    User,
    index,
    local,
    make_payment,
    make_email,
    read_only,
    OutboundEmailRecipient,
    OutboundEmailAttachment,
)

pytestmark = pytest.mark.django_db


def signed_payment(user, number, ledger, *, second=None, waiting=False):
    p = make_payment(number, status="requested")
    task = p.billing_task
    task.requested_at = timezone.now()
    task.save()
    insurer = p.policy.insurer
    address = "only@training.example"
    insurer.email_primary = address
    if second:
        insurer.email_secondary = second
    insurer.save()
    m = make_email(p, "sent", attempts=("sent",), author=user, address=address)
    sent = [address]
    if second:
        OutboundEmailRecipient.objects.create(
            email=m, recipient_type="to", address=second
        )
        sent.append(second)
    payload = case.build_insurer_request_email_payload(task, sent)
    code = case.build_technical_code(m.content_type, task.pk)
    m.message_id = f"<demo.{code.lower()}@training.example>"
    m.headers = case.build_headers(m.content_type, task.pk, REQUEST, m.message_id)
    m.subject = payload["subject"]
    m.metadata = payload["metadata"]
    m.body_text = case.append_technical_code_to_text(payload["body_text"], code)
    m.body_html = case.append_technical_code_to_html(payload["body_html"], code)
    m.save()
    OutboundEmailRecipient.objects.create(
        email=m, recipient_type="bcc", address="private@training.example"
    )
    parent = sha(m.message_id)
    cfg = dict(
        owner=user.pk,
        payment=p.pk,
        policy=p.policy_id,
        branch=p.policy.branch_id,
        insurer=insurer.pk,
        task=task.pk,
        mail=m.pk,
        recipient=case.recipient_digest(sent) if second else sha(address),
        period=MONTH["period"],
        ledger=ledger,
        rule=dict(parent=parent, source="a" * 64),
    )
    revision = case.snapshot(cfg)[0]
    book = Book(cfg)
    book.prefix = "invoice_batch_"
    previous = parent
    for step in ("start", "probe", "callback", "result"):
        data = dict(
            actor="billy-delegated",
            order="b" * 64,
            source="a" * 64,
            revision=revision,
            audience=invoice.signature(
                [user.pk, "testserver", p.pk, cfg["period"], parent]
            ),
            binding="c" * 64,
            step=step,
            previous=previous,
            at=1,
        )
        if step == "result":
            if waiting:
                data.update(
                    status="absent", detail="absent", pdf="none", plan=None, bill=None
                )
            else:
                data.update(
                    status="preliminary",
                    detail="clear",
                    pdf="ocr",
                    bill=2940000,
                    plan=2940000,
                )
        data["signature"] = invoice.signature(data)
        book.save(step, data)
        previous = fingerprint(data)
    return m


def test_signed_list(client, monkeypatch, tmp_path):
    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(case.ENV, "synthetic")
    monkeypatch.setattr(invoice, "LEDGER", ledger)
    owner = User.objects.create_superuser("test-owner")
    client.force_login(owner)
    m = signed_payment(owner, "first", ledger)

    def measure(count):
        with read_only(monkeypatch), CaptureQueriesContext(connection) as queries:
            response = client.get(index(), MONTH | {"scope": "all"}, secure=True)
        text = response.content.decode()
        assert text.count("Предварительно совпадает") == count
        assert "private@training.example" not in text
        return len(queries), text

    measure(1)
    single = measure(1)[0]
    for i in range(3):
        signed_payment(owner, str(i), ledger)
    assert single == measure(4)[0]
    OutboundEmailAttachment.objects.create(
        email=m, file="test.pdf", original_filename="private.pdf"
    )
    assert "Ручная проверка" in measure(3)[1]
    unchecked = make_payment("unchecked", status="requested")
    make_email(unchecked, "sent", attempts=("sent",), author=owner)
    assert "Нет проверки" in measure(3)[1]
    client.force_login(User.objects.create_superuser("other"))
    assert "Сверка ·" not in measure(0)[1]


@pytest.mark.parametrize(
    "status, detail, expected",
    [
        ("preliminary", "clear", "Расхождение"),
        ("absent", "absent", "Прямого ответа пока нет"),
        ("unconfirmed", "uncertain", "Не завершена"),
        ("withdrawal", "withdrawal", "Ручная проверка"),
    ],
)
def test_labels(status, detail, expected):
    assert label(dict(status=status, detail=detail, equal=False))[0] == expected
