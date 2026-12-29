from html import unescape
import re

from django.urls import reverse
import pytest

from .models import Route
from .test_book import URL, grant, sample
from .test_route_catalog import BOOK, add

pytestmark = pytest.mark.django_db


def profile(client, card):
    response = client.get(URL, {"contact": card.pk})
    assert response.status_code == 200
    return (
        response.content.decode()
        .split('class="profile-rules"', 1)[1]
        .split("</section>")[0]
    )


@pytest.mark.parametrize("editor", [False, True])
def test_tab_action_is_unique_and_matches_tab(sample, client, editor):
    if editor:
        grant(sample[0])
    for url, label in (
        (URL, "Добавить контакт"),
        (BOOK, "Создать правило"),
        (URL + "?tab=help", ""),
    ):
        html = client.get(url).content.decode()
        head = html.split('class="ins-page-header book-line"')[1].split("</header>")[0]
        actions = re.findall(r'<a class="btn-mgr-edit" href="([^"]+)"', head)
        if editor and label:
            assert len(actions) == 1 and label in head
            assert html.count(label) == 1
            destination = client.get(unescape(actions[0]))
            assert destination.status_code == 200
            if url == BOOK:
                assert destination.context["creating"]
            else:
                assert destination.context["tab"] == "editor"
        else:
            assert not actions


def test_role_by_address_in_card_and_editor(sample, client):
    user, company, a, b, _, card = sample
    one, two = card.channels.filter(kind="email").order_by("pk")
    add(company, a, keys=(f"channel:{one.pk}", f"channel:{two.pk}"))
    add(company, b, purpose="quote", keys=(f"channel:{two.pk}",))
    first = profile(client, card)
    assert first.count('class="profile-rule"') == 2
    assert first.count(">Кому<") == 2 and first.count(">Копия<") == 1
    assert 'class="profile-matches"' not in first
    assert all(ch.value in first for ch in (one, two))
    grant(user)
    edit = reverse("address_book:editor", args=[card.pk])
    detail = client.get(edit)
    by_channel = {
        f.instance.pk: [label for label, row in f.rule_uses]
        for f in detail.context["channels"].initial_forms
    }
    assert by_channel[one.pk] == ["Кому"]
    assert sorted(by_channel[two.pk]) == ["Кому", "Копия"]
    assert detail.content.count(b'class="profile-warning"') == 2
    assert Route.objects.count() == 2
    add(company, a, keys=(f"channel:{one.pk}",), version=2, status="blocked")
    two.private = True
    two.save()
    assert 'class="profile-rule"' not in profile(client, card)
    assert b'class="profile-warning"' not in client.get(edit).content


def test_same_email_is_not_an_assignment(sample, client):
    user, insurer, a, _, _, card = sample
    insurer.email_primary = card.channels.filter(kind="email").first().value
    insurer.save()
    add(insurer, a)
    normal, matches = profile(client, card).split('class="profile-matches"')
    assert 'class="profile-rule"' not in normal
    assert "Совпадение по адресу" in matches and insurer.email_primary in matches
    grant(user)
    edit = reverse("address_book:editor", args=[card.pk])
    assert b'class="profile-warning"' not in client.get(edit).content
    card.private = True
    card.save()
    assert "Совпадение по адресу" not in profile(client, card)
