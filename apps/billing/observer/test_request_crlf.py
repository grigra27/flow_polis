"""The project shown for approval and the pilot reservation must use the same text."""
import pytest
from django.utils.html import escape

from .test_confirmation import submit, url
from .test_scheduled_drafts import OutboundEmail, local, queue

pytestmark = pytest.mark.django_db


def test_crlf_visible_approved_and_reserved_without_changing_policy(queue, client):
    q = queue
    client.force_login(q.owner)
    policy = q.a.policy
    source = "Объект <А>\r\nЭтаж: второй & третий\r\n\r\nСклад"
    policy.property_description = source
    policy.save()
    expected = q.a.billing_task.build_letter_text().replace("\r\n", "\n")
    q.save()
    page = client.get(url(q.a), secure=True)
    letter = page.context.get("confirmation")
    assert letter and letter["status"] == "new"
    assert letter["body"] == expected and escape(expected) in page.content.decode()
    assert letter["body_html"] == q.a.billing_task._wrap_letter_html(expected)
    assert not q.run("draft_list")["ready"]
    assert submit(client, q.a, letter["token"]).status_code == 302
    (candidate,) = q.run("draft_list")["ready"]
    draft = q.run("draft_reserve", candidate)
    assert draft["subject"] == letter["subject"]
    assert draft["body"] == expected and draft["body_html"] == letter["body_html"]
    assert "\r" not in draft["body"] + draft["body_html"]
    assert q.run("draft_reserve", candidate) == {}
    policy.refresh_from_db()
    assert policy.property_description == source
    assert source in q.a.billing_task.build_letter_text()
    assert not OutboundEmail.objects.exists()


@pytest.mark.parametrize(
    "field, value",
    [
        ("property_description", "Строка\rобъект"),
        ("property_description", "Объект\r"),
        ("property_description", "Объект\r\n\tтабуляция"),
        ("property_description", "Объект\r\n\u202eподмена"),
        ("policy_number", "Полис\r\nдругая строка"),
    ],
)
def test_only_crlf_in_request_body_may_be_normalized(queue, client, field, value):
    q = queue
    client.force_login(q.owner)
    policy = q.a.policy
    setattr(policy, field, value)
    policy.save()
    q.save()
    assert not client.get(url(q.a), secure=True).context.get("confirmation")
    assert not q.run("draft_list")["ready"]
    assert not OutboundEmail.objects.exists()
