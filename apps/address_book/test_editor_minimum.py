import pytest
from django.urls import reverse

from .models import Channel, Contact
from .test_book import URL, grant, sample

pytestmark = pytest.mark.django_db
NEW = URL + "new/"


def fields(client, url=NEW):
    page = client.get(url)
    form, channels = page.context["form"], page.context["channels"]
    data = {
        "signature": page.context["signature"],
        "name": "Учебный контакт",
        "kind": form["kind"].value(),
        "status": form["status"].value(),
        "channels-TOTAL_FORMS": channels.total_form_count(),
        "channels-INITIAL_FORMS": channels.initial_form_count(),
    }
    for n, channel in enumerate(channels):
        for field in ("id", "kind", "status", "value"):
            data[f"channels-{n}-{field}"] = channel[field].value() or ""
    return data


@pytest.mark.parametrize(
    "kind,value", [("email", "desk@example.org"), ("phone", "+7 000 000-00-00")]
)
def test_minimal_contact_ignores_extra_rows(sample, client, kind, value):
    grant(sample[0])
    data = fields(client)
    assert data["channels-TOTAL_FORMS"] > 1
    data["channels-0-kind"] = kind
    data["channels-0-value"] = value
    assert client.post(NEW, data).status_code == 302
    contact = Contact.objects.get(name=data["name"])
    channel = contact.channels.get()
    assert contact.kind == "person" and contact.status == channel.status == "review"
    assert (channel.kind, channel.value) == (kind, value)


def test_edit_shared_mailbox(sample, client):
    grant(sample[0])
    box = Contact.objects.create(name="Общий ящик", kind="mailbox")
    Channel.objects.create(contact=box, kind="email", value="old@example.org")
    url = reverse("address_book:editor", args=[box.pk])
    data = fields(client, url)
    data["channels-0-value"] = "updated@example.org"
    assert client.post(url, data).status_code == 302
    box.refresh_from_db()
    assert box.kind == "mailbox" and not (box.department or box.position or box.topics)
    assert box.channels.get().value == "updated@example.org"
    assert client.post(url, data).status_code == 409


@pytest.mark.parametrize(
    "name,value,status",
    [
        ("  ", "desk@example.org", "review"),
        ("Отдел", "", "review"),
        ("Отдел", "desk@example.org", "archived"),
        ("Отдел", "invalid", "review"),
    ],
)
def test_name_and_current_channel_required(sample, client, name, value, status):
    grant(sample[0])
    data = fields(client)
    data["name"] = name
    data["channels-0-value"] = value
    data["channels-0-status"] = status
    before = Contact.objects.count()
    response = client.post(NEW, data)
    assert response.status_code == 200
    assert (
        response.context["form"].errors
        or response.context["channels"].total_error_count()
    )
    assert Contact.objects.count() == before
