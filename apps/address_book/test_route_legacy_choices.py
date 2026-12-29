import pytest

from .models import Channel
from .services import suggest
from .test_book import URL, grant, sample

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("purpose", ["request", "quote"])
def test_empty_picker_and_matching_contact(sample, client, purpose):
    user, insurer, *_, contact = sample
    grant(user)
    contact.status = "review"
    contact.save()
    insurer.email_secondary = "second@example.org"
    insurer.save()
    url = f"{URL}?tab=route&new=1&purpose={purpose}&insurer={insurer.pk}"
    page = client.get(url)
    html = page.content.decode()
    assert not page.context["route_rows"]
    assert insurer.email_primary not in html and insurer.email_secondary not in html
    assert "Нет доступных адресов" in html
    assert 'id="route-save"' not in html and 'id="route-preview"' not in html

    contact.status = "active"
    contact.save()
    ch = Channel.objects.create(
        contact=contact,
        kind="email",
        status="active",
        value=insurer.email_primary.upper(),
    )
    page = client.get(url)
    rows = page.context["route_rows"]
    key = f"channel:{ch.pk}"
    assert key in {row["key"] for row in rows}
    html = page.content.decode()
    assert "role:email_" not in html and insurer.email_secondary not in html
    fields = {"role:" + r["key"]: "to" if r["key"] == key else "none" for r in rows}
    fields.update(signature=page.context["signature"], action="active")
    assert client.post(url, fields).status_code == 302
    assert suggest(purpose=purpose, insurer_id=insurer.pk)["to"] == [ch.value]


def test_saved_mailbox_survives_disable_and_native_enable(sample, client):
    user, insurer, *_, contact = sample
    grant(user)
    contact.status = "review"
    contact.save()
    insurer.email_secondary = "second@example.org"
    insurer.save()
    url = f"{URL}?tab=route&insurer={insurer.pk}"

    def submit(action, **fields):
        signature = client.get(url).context["signature"]
        return client.post(url, dict(signature=signature, action=action, **fields))

    assert submit("active", to="email_secondary").status_code == 302
    assert submit("blocked").status_code == 302
    page = client.get(url)
    assert page.context["can_enable"]
    assert [r["key"] for r in page.context["route_rows"]] == ["email_secondary"]
    assert 'name="role:email_secondary" value="to" checked' in page.content.decode()
    assert "role:email_primary" not in page.content.decode()
    assert submit("enable", **{"role:email_secondary": "to"}).status_code == 302
    assert suggest(purpose="request", insurer_id=insurer.pk)["to"] == [
        insurer.email_secondary
    ]
