"""Два ответственных, те же группы филиалов, что в старом разделе."""
import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from . import approval, reviewers
from .test_confirmation import approve, submit, url, Event
from .test_scheduled_drafts import queue, local, User, OutboundEmail
from .test_forward_original import transfer, case, binding

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def production_permissions(settings):
    settings.COMMUNICATIONS_RESTRICT_TO_SUPERUSER = False


def employee(number, name="reviewer"):
    user = User.objects.create_user(name)
    group, _ = Group.objects.get_or_create(name=list(reviewers.GROUPS)[number - 1])
    user.groups.add(group)
    return user


def test_own_cluster_only_and_scheduler_revalidates(client, queue):
    q = queue
    mine = employee(1)
    other = employee(2, "other")
    q.save()
    listing = reverse("policies:installments")
    client.force_login(mine)
    assert "cluster=1" in client.get(listing, secure=True).url
    view = client.get(listing, {"period": "2027-01"}, secure=True)
    assert view.context["confirmation_count"] == 1
    page = client.get(url(q.a), secure=True)
    assert page.context["confirmation"]["rule"]["to"] == ["one@example.org"]
    assert "address" not in page.context["address_groups"][0]
    token = page.context["confirmation"]["token"]
    client.force_login(other)
    assert "cluster=2" in client.get(listing, secure=True).url
    assert (
        client.get(listing, {"period": "2027-01", "cluster": 1}, secure=True).context[
            "confirmation_count"
        ]
        == 0
    )
    page = client.get(url(q.a) + "&cluster=2", secure=True)
    assert page.status_code == 200 and not page.context.get("confirmation")
    assert "one@example.org" not in page.content.decode()
    assert submit(client, q.a, token).status_code == 403
    assert not Event.objects.exists()
    client.force_login(mine)
    approve(client, q.a)
    event = Event.objects.get()
    assert event.author_id == mine.pk and approval.accepted(
        q.a.pk, "request", event.digest
    )
    (candidate,) = q.run("draft_list")["ready"]
    mine.groups.clear()
    assert not approval.accepted(q.a.pk, "request", event.digest)
    assert not q.run("draft_reserve", candidate)
    assert not OutboundEmail.objects.exists()


def test_moved_branch_and_ambiguous_assignment(client, queue):
    q = queue
    mine = employee(1)
    client.force_login(mine)
    token = client.get(url(q.a), secure=True).context["confirmation"]["token"]
    q.a.policy.branch.branch_name = "Казань"
    q.a.policy.branch.save()
    assert submit(client, q.a, token).status_code == 403
    new = employee(2, "second")
    client.force_login(new)
    assert client.get(url(q.a), secure=True).context["confirmation"]["token"]
    employee(2, "also")
    assert not client.get(url(q.a), secure=True).context.get("confirmation")
    assert not Event.objects.exists()


def test_cluster_forward_needs_current_published_project(client, transfer):
    c = transfer
    from .service import observe_month

    _, (row,) = observe_month(c.p.due_date.replace(day=1), payment_id=c.p.pk)
    mine = employee(row.cluster)
    client.force_login(mine)
    assert not client.get(url(c.p), secure=True).context.get("confirmation")
    assert c.run()["created"] == 1
    view = client.get(url(c.p), secure=True)
    assert not view.context["one_reply"] and not view.context["handover"]
    assert view.context["confirmation"]["kind"] == "forward"
    assert not view.context["show_files"]
    listing = reverse("policies:installments")
    params = {"period": c.p.due_date.strftime("%Y-%m"), "scope": "confirmation"}
    assert client.get(listing, params, secure=True).context["confirmation_count"] == 1
    approve(client, c.p, kind="forward")
    assert c.snap()
    c.p.amount += 1
    c.p.save()
    assert not client.get(url(c.p), secure=True).context.get("confirmation")
    assert OutboundEmail.objects.count() == 1
