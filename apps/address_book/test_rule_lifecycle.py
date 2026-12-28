from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import IntegrityError
from django.template.loader import render_to_string
from django.utils import timezone

from apps.billing.observer.test_book_rules import history_rule
from apps.billing.observer.test_observer import make_payment
from .models import Channel, Route
from .services import suggest
from .test_book import URL, grant, sample
from .test_route_catalog import BOOK, add

pytestmark = pytest.mark.django_db


def submit(client, url, *, signed=None, action="active", **kwargs):
    if signed is None:
        signed = client.get(url).context["signature"]
    return client.post(url, {"action": action, "signature": signed, **kwargs})


def test_create_never_overwrites_and_binds_mode(sample, client, settings):
    user, company, a, b, manager, _ = sample
    grant(user)
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
        a.pk: ["office@example.org", "cc@example.org", "other@example.org"]
    }
    base = BOOK + f"&purpose=forward&branch={a.pk}"
    new = base + "&new=1"
    page = client.get(new)
    assert 'name="new" value="1"' in page.content.decode()
    assert all("new=1" in link for _, _, link in page.context["route_choices"])
    assert "new=1" in page.context["reset_query"]
    signature = page.context["signature"]
    data = dict(to=["branch:0"], cc=["branch:1"])
    for wrong in [base, new + f"&manager={manager.pk}", new + f"&insurer={company.pk}"]:
        assert submit(client, wrong, signed=signature, **data).status_code == 409
    assert (
        submit(client, new, signed=signature, scope="bogus", **data).status_code == 409
    )
    assert submit(client, new, signed=signature, **data).status_code == 302
    assert submit(client, new, signed=signature, **data).status_code == 409
    duplicate = client.get(new + f"&insurer={company.pk}")
    html = duplicate.content.decode()
    assert (
        "уже существует" in html
        and "Изменить правило" in html
        and "конкретного менеджера" in html
    )
    assert 'id="route-save"' not in html and 'name="signature"' not in html
    edit = URL + "?" + duplicate.context["edit_query"]
    editor = client.get(edit)
    assert 'id="route-filter"' not in editor.content.decode()
    assert "Все страховщики" in editor.content.decode()
    assert (
        'type="date"' not in editor.content.decode()
        and 'type="checkbox"' not in editor.content.decode()
    )
    sig = editor.context["signature"]
    for wrong in [base, new, edit + f"&insurer={company.pk}"]:
        assert (
            submit(
                client, wrong, signed=sig, to="branch:2", cc="branch:1", replace="yes"
            ).status_code
            == 409
        )
    assert client.get(edit + "&new=1").status_code == 404
    assert client.get(new + "&new=1").status_code == 404
    assert Route.objects.count() == 1
    assert (
        submit(client, edit, signed=sig, to="branch:2", cc="branch:1").status_code
        == 302
    )
    assert submit(client, edit, signed=sig, **data).status_code == 409
    exception = new + f"&manager={manager.pk}"
    assert client.get(exception).context["inherited"]
    assert submit(client, exception, to="manager", cc="branch:1").status_code == 302
    assert suggest(purpose="forward", branch_id=a.pk, manager_id=manager.pk)["to"] == [
        manager.email
    ]
    assert suggest(purpose="forward", branch_id=a.pk)["to"] == ["other@example.org"]
    assert client.get(exception).context["duplicate"]
    assert Route.objects.count() == 3


def test_disabled_restore_and_correction(sample, client):
    user, i, a, b, m, c = sample
    grant(user)
    i.email_secondary = "cc@example.org"
    i.save()
    common = add(i)
    rule = add(i, a, keys=("email_secondary", "email_primary"))
    url = (
        BOOK
        + f"&purpose=request&insurer={i.pk}&branch={a.pk}&edit=1&back_purpose=request&back_branch={a.pk}"
    )
    args = dict(purpose="request", insurer_id=i.pk, branch_id=a.pk)
    response = submit(client, url, action="blocked")
    assert response.url == BOOK + f"&filter_purpose=request&filter_branch={a.pk}"
    assert suggest(**args)["rule_id"] == common.pk
    catalog = client.get(response.url).context["catalog"]
    (shared,) = catalog["rows"]
    assert shared["branch"] is None and shared["to"] == [i.email_primary]
    assert len(catalog["disabled"]) == 1
    partial = render_to_string(
        "address_book/route_disabled.html",
        dict(book=URL, catalog=catalog, confirm=True),
    )
    assert (
        "Отключённые правила" in partial
        and "edit=1#route-editor" in partial
        and "@" not in partial
    )
    assert not client.get(BOOK + f"&filter_branch={b.pk}").context["catalog"][
        "disabled"
    ]
    assert client.get(url.replace("edit=1", "new=1")).context["duplicate"]
    edit = URL + "?" + catalog["disabled"][0]["query"] + "&edit=1"
    page = client.get(edit)
    assert page.context["can_enable"] and "Включить правило" in page.content.decode()
    assert submit(client, edit, action="enable", to="email_primary").status_code == 409
    assert suggest(**args)["rule_id"] == common.pk
    assert (
        submit(
            client, edit, action="enable", to="email_secondary", cc="email_primary"
        ).status_code
        == 302
    )
    assert Route.objects.get(scope=rule.scope, version=3).targets == rule.targets
    assert submit(client, edit, action="blocked").status_code == 302
    assert submit(client, edit, to="email_primary").status_code == 302
    assert suggest(**args)["to"] == [i.email_primary] and not suggest(**args)["cc"]
    history = (
        client.get(edit)
        .content.decode()
        .split("<summary>История изменений</summary>")[1]
    )
    assert (
        i.email_primary in history
        and i.email_secondary in history
        and "Копия" in history
    )


def test_private_stale_and_reader(sample, client):
    user, i, a, b, m, c = sample
    grant(user)
    c.status = "active"
    c.save()
    ch = c.channels.get(value="team@example.org")
    key = f"channel:{ch.pk}"
    add(i, a, keys=(key,))
    url = BOOK + f"&insurer={i.pk}&branch={a.pk}&edit=1"
    assert submit(client, url, action="blocked").status_code == 302
    before = client.get(url).context["signature"]
    ch.private = True
    ch.save()
    html = client.get(url).content.decode()
    assert ch.value not in html and "Адрес изменён или недоступен" in html
    assert "Включить правило" not in html
    assert submit(client, url, signed=before, action="enable").status_code == 409
    assert submit(client, url, action="enable").status_code == 409
    assert submit(client, url, to=key).status_code == 400
    assert (
        submit(client, url, to=["email_primary"], cc=["email_primary"]).status_code
        == 400
    )
    assert submit(client, url).status_code == 400
    user.is_staff = False
    user.save()
    assert client.get(url).status_code == 403
    assert not client.get(BOOK).context["catalog"]["disabled"]
    reader = client.get(url.replace("&edit=1", "")).content.decode()
    assert "История изменений" not in reader and ch.value not in reader
    assert client.post(url, {}).status_code == 403
    assert Route.objects.count() == 2


def test_until_and_conflicting_insert(sample, client):
    user, i, a, b, m, c = sample
    grant(user)
    today = timezone.localdate()
    rule = add(i, a, until=today)
    url = BOOK + f"&insurer={i.pk}&branch={a.pk}&edit=1"
    assert submit(client, url, to="email_primary", until="").status_code == 400
    assert submit(client, url, to="email_primary").status_code == 302
    assert submit(client, url, action="blocked").status_code == 302
    assert submit(client, url, action="enable").status_code == 302
    assert set(
        Route.objects.filter(scope=rule.scope).values_list("until", flat=True)
    ) == {today}
    add(i, b, until=today - timedelta(days=1))
    past = BOOK + f"&insurer={i.pk}&branch={b.pk}&edit=1"
    assert submit(client, past, to="email_primary").status_code == 409
    assert client.get(past.replace("edit=1", "new=1")).context["duplicate"]
    create = BOOK + f"&purpose=quote&insurer={i.pk}&new=1"
    assert (
        submit(client, create, to="email_primary", until=str(today)).status_code == 400
    )
    with patch.object(Route.objects, "create", side_effect=IntegrityError("conflict")):
        assert submit(client, create, to="email_primary").status_code == 409
    assert submit(client, create, to="email_primary").status_code == 302
    assert Route.objects.get(purpose="quote").until is None


def test_history_channel_is_revalidated(sample, client):
    grant(sample[0])
    payment = make_payment("TRAINING")
    source, contact, channel, rule = history_rule(payment)
    url = BOOK + f"&insurer={rule.insurer_id}&branch={rule.branch_id}&edit=1"
    assert submit(client, url, action="blocked").status_code == 302
    assert submit(client, url, action="enable").status_code == 302
    assert submit(client, url, action="blocked").status_code == 302
    source.status = "review"
    source.save()
    assert submit(client, url, action="enable").status_code == 409
    assert "request@example.org" not in client.get(url).content.decode()


def test_keep_payment_exception_and_reject_scope_switch(sample, client, settings):
    user, insurer, branch, _, manager, _ = sample
    grant(user)
    payment = make_payment(
        "SYNTHETIC", city=branch.branch_name, company=insurer.insurer_name
    )
    payment.policy.leasing_manager = manager
    payment.policy.save()
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {
        branch.pk: ["one@example.org", "copy@example.org"]
    }
    base = BOOK + f"&purpose=forward&branch={branch.pk}&manager={manager.pk}"
    create = base + f"&insurer={insurer.pk}&payment={payment.pk}&new=1"
    assert (
        submit(client, base + "&new=1", to="manager", cc="branch:1").status_code == 302
    )
    signature = client.get(create).context["signature"]
    assert (
        submit(
            client, base + "&edit=1", signed=signature, to="branch:0", cc="branch:1"
        ).status_code
        == 409
    )
    assert (
        submit(
            client, create, signed=signature, to="branch:0", cc="branch:1"
        ).status_code
        == 302
    )
    assert client.get(create).context["duplicate"]
    edit = create.replace("new=1", "edit=1")
    assert submit(client, edit, action="blocked").status_code == 302
    params = dict(
        purpose="forward",
        branch_id=branch.pk,
        manager_id=manager.pk,
        insurer_id=insurer.pk,
    )
    assert not suggest(**params, payment_id=payment.pk)["ready"]
    assert suggest(**params)["to"] == [manager.email]
    assert submit(client, edit, action="enable").status_code == 302
    assert suggest(**params, payment_id=payment.pk)["to"] == ["one@example.org"]
    assert (
        Route.objects.filter(payment_id=payment.pk).values("scope").distinct().count()
        == 1
    )
