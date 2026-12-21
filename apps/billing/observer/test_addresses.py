import pytest
from django.urls import reverse

from ..models import BillyAddressDecision as Decision, BillingPeriod
from .test_observer import (
    MONTH,
    User,
    OutboundEmail,
    detail,
    index,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def reviewer(client, monkeypatch):
    monkeypatch.setenv("BILLY_ADDRESS_REVIEW", "1")
    client.force_login(User.objects.create_superuser("reviewer"))
    return client


def group(client):
    response = client.get(index(), MONTH, secure=True)
    assert response.status_code == 200
    return response.context["address_groups"][0]


def test_exact_members_and_revoke(reviewer, monkeypatch):
    p = make_payment("A")
    q = make_payment("B")
    insurer = p.policy.insurer
    insurer.email_primary = "a@example.org"
    insurer.email_secondary = "b@example.org"
    insurer.save()
    with read_only(monkeypatch):
        g = group(reviewer)
        assert len(g["items"]) == 2
        assert (
            g["items"][0]["project"]["body_text"] == p.billing_task.build_letter_text()
        )
        assert not g["items"][0].get("suggestion")
    url = reverse("digital_employees:addresses")
    data = dict(
        token=g["token"],
        action="confirm",
        address=insurer.email_secondary,
        members=[p.pk],
    )
    assert (
        reviewer.post(url, {**data, "members": [999]}, secure=True).status_code == 400
    )
    assert reviewer.post(url, data, secure=True).status_code == 302
    assert reviewer.post(url, data, secure=True).status_code == 409
    current = group(reviewer)
    assert current["decision"].excluded == [q.pk]
    card = reviewer.get(detail(p), MONTH, secure=True)
    assert (
        card.context["address_groups"][0]["decision"].address == insurer.email_secondary
    )
    assert (
        reviewer.post(
            url, dict(action="revoke", token=current["token"]), secure=True
        ).status_code
        == 302
    )
    assert "decision" not in group(reviewer)
    assert Decision.objects.count() == 2
    assert not OutboundEmail.objects.exists()
    p.billing_task.refresh_from_db()
    assert p.billing_task.status == "to_request"


def test_used_distinct_and_stale(reviewer):
    p = make_payment("A", status="requested")
    make_email(p, "sent", attempts=("sent",), address="outside@example.org")
    g = group(reviewer)
    assert g["purpose"] == "used" and not g["items"][0]["project"]
    url = reverse("digital_employees:addresses")
    data = dict(
        token=g["token"],
        action="confirm",
        address="outside@example.org",
        members=[p.pk],
    )
    assert reviewer.post(url, data, secure=True).status_code == 302
    q = make_payment("B")
    groups = reviewer.get(index(), MONTH, secure=True).context["address_groups"]
    fresh = next(x for x in groups if x["purpose"] == "new")
    assert "decision" not in fresh and not fresh["options"]
    make_email(q, "queued")
    assert (
        reviewer.post(
            url, {**data, "token": fresh["token"], "members": [q.pk]}, secure=True
        ).status_code
        == 409
    )
    assert OutboundEmail.objects.count() == 2


def test_unauthorized_and_archived(reviewer):
    make_payment()
    token = group(reviewer)["token"]
    BillingPeriod.objects.update(status="archived")
    url = reverse("digital_employees:addresses")
    assert reviewer.post(url, dict(token=token), secure=True).status_code == 409
    reviewer.force_login(User.objects.create_user("reader", is_staff=True))
    assert reviewer.post(url, dict(token=token), secure=True).status_code == 403
    assert not Decision.objects.exists()
