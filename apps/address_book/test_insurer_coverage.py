"""A branch exception only replaces the insurer mailbox for its own task."""
import re

import pytest
from django.utils.html import strip_tags

from apps.insurers.models import Branch
from .test_book import URL, sample
from .test_route_catalog import BOOK, add, choice, get

pytestmark = pytest.mark.django_db


@pytest.fixture
def offices(sample):
    _, insurer, special, other, _, contact = sample
    special.branch_name = "Санкт-Петербург"
    special.save()
    mailbox = contact.channels.get(value="team@example.org")
    return insurer, special, other, mailbox


@pytest.mark.parametrize("purpose", ["request", "quote"])
def test_branch_filter_uses_effective_recipient(client, offices, purpose):
    insurer, special, other, mailbox = offices
    add(insurer, purpose=purpose, keys=(f"channel:{mailbox.pk}",))
    add(insurer, special, purpose=purpose)
    catalog = get(
        client, f"tab=route&filter_insurer={insurer.pk}&filter_purpose={purpose}"
    )
    assert choice(catalog, "branches", None)["count"] == 2
    for branch, recipient in ((special, insurer.email_primary), (other, mailbox.value)):
        option = choice(catalog, "branches", branch)
        assert option["count"] == 1
        filtered = get(client, option["query"])
        assert choice(filtered, "insurers", insurer)["count"] == 1
        assert choice(filtered, "purposes", purpose)["count"] == 1
        (row,) = filtered["rows"]
        assert row["to"] == [recipient]
        lookup = client.get(URL + "?" + filtered["lookup"])
        assert lookup.context["answer"]["to"] == [recipient]


@pytest.mark.parametrize("purpose", ["request", "quote"])
@pytest.mark.parametrize("surface", ["catalog", "contact", "contact_rules"])
def test_common_rule_names_its_exception(client, offices, purpose, surface):
    insurer, special, _, mailbox = offices
    add(insurer, purpose=purpose, keys=(f"channel:{mailbox.pk}",))
    add(insurer, special, purpose=purpose)
    url = {
        "catalog": BOOK,
        "contact": URL + f"?contact={mailbox.contact_id}",
        "contact_rules": BOOK + f"&for_contact={mailbox.contact_id}",
    }[surface]
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    if surface == "contact":
        html = html.split('class="profile-rules"', 1)[1].split("</section>", 1)[0]
    else:
        (html,) = [row for row in html.split("</tr>") if mailbox.value in row]
    text = " ".join(strip_tags(html).split())
    assert re.search(r"Все филиалы\W+кроме\W+Санкт-Петербург", text)


def test_tasks_keep_their_own_exceptions(client, offices):
    insurer, special, other, mailbox = offices
    third = Branch.objects.create(branch_name="Тула")
    for purpose, branch in (("request", special), ("quote", other)):
        add(insurer, purpose=purpose, keys=(f"channel:{mailbox.pk}",))
        add(insurer, branch, purpose=purpose)
    catalog = get(client, f"tab=route&filter_insurer={insurer.pk}")
    for branch, request, quote in (
        (special, insurer.email_primary, mailbox.value),
        (other, mailbox.value, insurer.email_primary),
        (third, mailbox.value, mailbox.value),
    ):
        option = choice(catalog, "branches", branch)
        assert option["count"] == 2
        filtered = get(client, option["query"])
        assert {row["purpose"]: row["to"] for row in filtered["rows"]} == {
            "request": [request],
            "quote": [quote],
        }
    profile = client.get(URL + f"?contact={mailbox.contact_id}").context[
        "profile_rules"
    ]
    assert {row["purpose"]: row["exceptions"] for row in profile["direct"]} == {
        "request": [special.branch_name],
        "quote": [other.branch_name],
    }


@pytest.mark.parametrize("purpose", ["request", "quote"])
def test_common_lookup_explains_branch_exclusion(client, offices, purpose):
    insurer, special, _, mailbox = offices
    add(insurer, purpose=purpose, keys=(f"channel:{mailbox.pk}",))
    add(insurer, special, purpose=purpose)
    result = get(
        client, f"tab=route&filter_insurer={insurer.pk}&filter_purpose={purpose}"
    )
    common = client.get(URL + "?" + result["common_request"])
    assert common.context["purpose"] == purpose
    assert common.context["answer"]["to"] == [mailbox.value]
    html = common.content.decode()
    assert "Все филиалы без своего правила" not in html
    assert "Все филиалы, кроме Санкт-Петербург" in html


def test_quote_block_does_not_inherit_before_deletion(client, offices):
    insurer, special, other, mailbox = offices
    add(insurer, purpose="quote", keys=(f"channel:{mailbox.pk}",))
    add(insurer, special, purpose="quote")
    add(insurer, special, purpose="quote", keys=(), status="blocked", version=2)
    query = f"tab=route&filter_insurer={insurer.pk}&filter_purpose=quote"
    catalog = get(client, query)
    assert choice(catalog, "branches", special)["count"] == 0
    assert choice(catalog, "branches", other)["count"] == 1
    assert not get(client, query + f"&filter_branch={special.pk}")["rows"]
    add(insurer, special, purpose="quote", keys=(), status="deleted", version=3)
    catalog = get(client, query)
    assert choice(catalog, "branches", special)["count"] == 1
    assert catalog["rows"][0]["coverage_label"] == "Все филиалы"
