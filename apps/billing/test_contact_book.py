import json
from types import SimpleNamespace
import pytest
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from apps.address_book.models import SourceRecord
from apps.address_book import services
from apps.communications.models import OutboundEmailRecipient
from .contact_history import sync_history
from .contact_book import lookup, snapshot
from .mail_builders import build_insurer_request_email_payload
from .observer.test_observer import make_payment, make_email, User

pytestmark = pytest.mark.django_db


def test_review_distinct_addresses_recount_preserves_choice():
    p = make_payment()
    sent = make_email(p, "sent", attempts=["sent"])
    OutboundEmailRecipient.objects.create(
        email=sent, recipient_type="bcc", address="hidden@example.org"
    )
    make_email(p, "failed", attempts=["failed"], address="failed@example.org")
    plan = sync_history()
    assert plan["additional"] == 1 and not SourceRecord.objects.exists()
    sync_history(apply=True, expected=plan["plan"])
    row = SourceRecord.objects.get()
    assert row.status == "review" and row.contact_id is None
    assert row.data["task_ids"] == [p.billing_task.pk]
    assert "hidden" not in json.dumps(row.raw) and "hidden" not in json.dumps(row.data)
    before = dict(row.raw["deliveries"])
    make_email(p, "sent", attempts=["sent"])
    assert sync_history(apply=True)["updated"] == 1
    row.refresh_from_db()
    assert row.data["count"] == 2 and all(
        row.raw["deliveries"][k] == v for k, v in before.items()
    )
    assert sync_history()["additional"] == sync_history()["updated"] == 0
    row.status = "accepted"
    row.save()
    make_email(p, "sent", attempts=["sent"])
    sync_history(apply=True)
    row.refresh_from_db()
    assert row.status == "accepted" and row.data["count"] == 2


def test_directory_choice_stops_on_change_cc_or_prior_attempt(monkeypatch):
    p = make_payment()
    task = p.billing_task
    user = User.objects.create_user("book-reviewer")
    result = dict(
        ready=True,
        rule_id=5,
        version=1,
        to=["demo@example.org"],
        cc=[],
        reason="Проверено",
    )
    monkeypatch.setattr(services, "suggest", lambda **kwargs: result)
    pick = lookup(task, "request", user)
    request = SimpleNamespace(user=user, POST={"address_pick": pick["ticket"]})
    payload = build_insurer_request_email_payload(task, result["to"])
    snapshot(request, task, payload)
    assert payload["metadata"]["address_book"]["version"] == 1
    result["version"] = 2
    with pytest.raises(ValidationError):
        snapshot(request, task, payload)
    result["cc"] = ["cc@example.org"]
    assert "ticket" not in lookup(task, "request", user)
    result["cc"] = []
    make_email(p, "failed", attempts=["failed"])
    assert "ticket" not in lookup(task, "request", user)
    request.POST = {}
    snapshot(request, task, payload)
    assert payload["metadata"]["address_book"]["mode"] == "manual"
    fragment = render_to_string(
        "billing/contact_pick.html",
        dict(task=task, policy=p.policy, purpose="request", pick=pick),
    )
    assert result["to"][0] in fragment and "data-book-input" not in fragment
