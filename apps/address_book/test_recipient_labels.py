import pytest

from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import make_payment
from apps.insurers.models import LeasingManager
from .models import Channel, Contact
from .test_book import grant, sample
from .test_route_catalog import BOOK, add

pytestmark = pytest.mark.django_db


def test_current_name_of_selected_channel_not_email_match(sample, client):
    user, i, a, _, _, c = sample
    ch = c.channels.get(value="team@example.org")
    c.name = "Поддержка <СК>"
    c.save()
    for private in (False, True):
        other = Contact.objects.create(
            insurer=i, name="Другой контакт", private=private, status="active"
        )
        Channel.objects.create(
            contact=other, kind="email", value=ch.value, status="active"
        )
    rule = add(i, a, keys=(f"channel:{ch.pk}",))
    for editor in (False, True):
        if editor:
            grant(user)
        resp = client.get(BOOK)
        html = resp.content.decode()
        assert "Другой контакт" not in html
        assert "<small>Поддержка &lt;СК&gt;</small>" in html
        assert "<span>team@example.org</span>" in html and "Без копии" in html
        (row,) = resp.context["catalog"]["rows"]
        assert row["recipient_columns"] == (
            ("Кому", [(c.name, ch.value)]),
            ("Копия", []),
        )
    c.name = "Общий ящик"
    c.save()
    assert "<small>Общий ящик</small>" in client.get(BOOK).content.decode()
    ch.private = True
    ch.save()
    assert not client.get(BOOK).context["catalog"]["rows"]
    rule.refresh_from_db()
    assert rule.version == 1


def test_interleaved_recipients_and_manager_names(sample, client, settings):
    _, _, a, b, m, _ = sample
    m.full_name = "Учебный Артём Сергеевич"
    m.save()
    backup = LeasingManager.objects.create(
        branch=b, name="Куратор", email="copy@example.org"
    )
    settings.ALLIANCE_BACKUP_MANAGER_ID = backup.pk
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {a.pk: ["office@example.org"]}
    rule = add(None, a, purpose="forward", keys=("branch:0", "backup", f"fixed:{m.pk}"))
    rule.targets[2]["role"] = "to"
    rule.save()
    (row,) = client.get(BOOK).context["catalog"]["rows"]
    assert row["recipient_columns"] == (
        ("Кому", [(a.branch_name, "office@example.org"), (m.full_name, m.email)]),
        ("Копия", [(backup.name, backup.email)]),
    )
    assert row["to"] == ["office@example.org", m.email]
    assert row["cc"] == [backup.email]


def test_shared_history_shows_only_active_linked_names(sample, client):
    _, c, ch, rule = history_rule(make_payment())
    c.name = "Первый отдел"
    c.status = ch.status = "active"
    c.save()
    ch.save()
    for name, state in [("Второй отдел", "active"), ("Скрытый отдел", "review")]:
        other = Contact.objects.create(
            insurer=c.insurer, branch=c.branch, name=name, status=state
        )
        channel = Channel.objects.create(
            contact=other, kind="email", value=ch.value.strip(), status=state
        )
        rule.targets[0]["stamp"][4].append([channel.pk, 1, other.pk, 1])
    rule.save()
    response = client.get(BOOK)
    (row,) = response.context["catalog"]["rows"]
    assert row["recipient_columns"][0][1] == [
        ("Первый отдел · Второй отдел", "request@example.org")
    ]
    assert "Скрытый отдел" not in response.content.decode()
