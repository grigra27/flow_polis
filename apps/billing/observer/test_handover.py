from datetime import datetime
import pytest
from . import one_case as case, one_invoice as invoice
from .handover import MSK, next_check
from .test_invoice_list import signed_payment
from .test_observer import MONTH, User, read_only, detail, local, PaymentSchedule


def test_schedule_boundary():
    assert next_check(datetime(2027, 1, 31, 17, tzinfo=MSK)).hour == 18
    assert next_check(datetime(2027, 1, 31, 18, tzinfo=MSK)) == datetime(
        2027, 2, 1, 10, tzinfo=MSK
    )


@pytest.mark.django_db
def test_project_only_for_signed_owner(client, monkeypatch, tmp_path):
    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(case.ENV, "synthetic")
    monkeypatch.setattr(invoice, "LEDGER", ledger)
    user = User.objects.create_superuser("observer-owner")
    client.force_login(user)
    signed_payment(user, "first", ledger)
    payment = PaymentSchedule.objects.get()

    def show():
        with read_only(monkeypatch):
            card = client.get(detail(payment), MONTH, secure=True)
            assert card.status_code == 200
            return card.context["handover"]

    draft = show()
    assert draft and draft["body"] == payment.billing_task.build_alliance_letter_text()
    assert "attachment" not in draft
    monkeypatch.setenv("BILLY_HANDOVER_ENABLED", "0")
    assert not show()
    monkeypatch.delenv("BILLY_HANDOVER_ENABLED")
    client.force_login(User.objects.create_superuser("another-owner"))
    assert not show()
