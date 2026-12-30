import pytest

from apps.insurers.models import LeasingManager
from .models import Channel, Route
from .services import PURPOSES, options, suggest
from .test_book import URL, grant, sample

pytestmark = pytest.mark.django_db


def save(client, url, **fields):
    form = client.get(url).context
    return client.post(
        url, {"signature": form["signature"], "action": "active", **fields}
    )


def test_first_general_mailbox_and_one_role_per_address(sample, client):
    user, insurer, branch, _, _, contact = sample
    grant(user)
    contact.status = "active"
    contact.save()
    Channel.objects.create(
        contact=contact,
        kind="email",
        status="active",
        value=insurer.email_primary.upper(),
    )
    cc = contact.channels.get(value="team@example.org")
    key = f"channel:{cc.pk}"
    url = f"{URL}?tab=route&insurer={insurer.pk}"
    assert save(client, url, to=["email_primary"], cc=[key]).status_code == 302
    listing = client.get(URL + "?tab=route")
    (row,) = listing.context["catalog"]["rows"]
    assert "#route-editor" in listing.content.decode()
    editor = client.get(URL + "?" + row["query"])
    rows = editor.context["route_rows"]
    assert [(r["key"], r["role"]) for r in rows[:2]] == [
        ("email_primary", "to"),
        (key, "cc"),
    ]
    assert len(rows) == len({r["value"].casefold() for r in rows}) == 3
    html = editor.content.decode()
    assert 'name="role:email_primary" value="to" checked' in html
    assert f'name="role:{key}" value="cc" checked' in html
    assert html.count('type="radio"') == 3 * len(rows)
    assert 'id="route-preview"' in html
    specific = client.get(url + f"&branch={branch.pk}")
    assert (
        specific.context["inherited"]
        and specific.context["route_rows"][0]["role"] == "to"
    )
    payload = {"role:" + r["key"]: "none" for r in rows}
    payload.update(
        {
            "role:" + key: "to",
            "signature": editor.context["signature"],
            "action": "active",
            "replace": "yes",
        }
    )
    assert client.post(url, {**payload, "role:" + key: ["to", "cc"]}).status_code == 400
    assert client.post(url, {**payload, "to": key}).status_code == 400
    assert client.post(url, payload).status_code == 302
    assert client.post(url, payload).status_code == 409
    answer = client.get(url).context["answer"]
    assert answer["to"] == [cc.value] and not answer["cc"]


@pytest.mark.parametrize(
    "changed",
    ["fixed_email", "fixed_branch", "backup_email", "backup_branch", "backup_id"],
)
def test_permanent_addresses_and_revision(sample, client, settings, changed):
    user, _, a, b, m, _ = sample
    grant(user)
    backup = LeasingManager.objects.create(
        name="Куратор", branch=b, email="backup@example.org"
    )
    other = LeasingManager.objects.create(
        name="Другой", branch=b, email="other@example.org"
    )
    invalid = LeasingManager.objects.create(
        name="Без адреса", branch=a, email="invalid"
    )
    settings.ALLIANCE_BACKUP_MANAGER_ID = backup.pk
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {a.pk: ["office@example.org"]}
    url = f"{URL}?tab=route&purpose=forward&branch={a.pk}"
    fixed = f"fixed:{m.pk}"
    pool = options("forward", None, a.pk, m.pk)
    assert pool[fixed]["stamp"] == [m.email, m.pk, a.pk] == pool["manager"]["stamp"]
    assert pool["backup"]["stamp"] == [backup.email, backup.pk, b.pk]
    assert pool["branch:0"]["value"] == "office@example.org"
    assert not {f"fixed:{obj.pk}" for obj in (invalid, other, backup)}.intersection(
        pool
    )
    assert save(client, url, to=["branch:0", fixed], cc=["backup"]).status_code == 302
    args = dict(purpose="forward", branch_id=a.pk)
    for manager in (None, other.pk, m.pk):
        answer = suggest(**args, manager_id=manager)
        assert answer["to"] == ["office@example.org", m.email] and answer["cc"] == [
            backup.email
        ]
    catalog = client.get(URL + "?tab=route").context["catalog"]
    (row,) = catalog["rows"]
    assert "manager=" not in row["query"]
    editor = client.get(URL + "?" + row["query"])
    assert [r["key"] for r in editor.context["route_rows"] if r["role"]] == [
        "branch:0",
        fixed,
        "backup",
    ]
    if changed == "backup_id":
        other.email = backup.email
        other.save()
        settings.ALLIANCE_BACKUP_MANAGER_ID = other.pk
    else:
        person = backup if changed.startswith("backup") else m
        if changed.endswith("email"):
            person.email = "new@example.org"
        else:
            person.branch = a if person == backup else b
        person.save()
    assert not suggest(**args)["ready"]
    assert not client.get(URL + "?tab=route").context["catalog"]["rows"]
    assert (
        client.post(
            url,
            dict(
                signature=editor.context["signature"],
                action="active",
                replace="yes",
                to=[fixed],
                cc=["backup"],
            ),
        ).status_code
        == 409
    )
    assert Route.objects.count() == 1


def test_matching_manager_prefers_permanent_but_preserves_existing(
    sample, client, settings
):
    user, _, a, b, m, _ = sample
    grant(user)
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {a.pk: ["office@example.org"]}
    settings.ALLIANCE_BACKUP_MANAGER_ID = 0
    url = f"{URL}?tab=route&purpose=forward&branch={a.pk}"

    def visible():
        return [
            r["key"]
            for r in client.get(url).context["route_rows"]
            if r["value"] == m.email
        ]

    assert visible() == [f"fixed:{m.pk}"]
    settings.ALLIANCE_BACKUP_MANAGER_ID = m.pk
    assert visible() == ["backup"]
    url += f"&manager={m.pk}"
    assert visible() == ["manager"]
    assert save(client, url, to=["branch:0"], cc=["manager"]).status_code == 302
    assert visible() == ["manager"]
    assert suggest(purpose="forward", branch_id=a.pk, manager_id=m.pk)["ready"]
    assert not suggest(purpose="forward", branch_id=a.pk)["ready"]
    m.email = "changed@example.org"
    m.save()
    assert not suggest(purpose="forward", branch_id=a.pk, manager_id=m.pk)["ready"]


def test_editor_help_and_permissions(sample, client):
    u, i, a, b, m, c = sample
    assert PURPOSES == dict(
        request="Запрос счёта в СК",
        forward="Передача счёта в Альянс",
        quote="Запрос предложения в СК",
    )
    help_html = client.get(URL + "?tab=help").content.decode()
    assert all(name in help_html for name in PURPOSES.values())
    assert (
        "Подставить получателей" in help_html
        and "Подставить в пустое поле" in help_html
    )
    url = f"{URL}?tab=route&purpose=forward&branch={a.pk}"
    html = client.get(url).content.decode()
    assert (
        m.email not in html
        and "route_roles.js" not in html
        and 'name="signature"' not in html
    )
    assert client.post(url, {"role:backup": "cc"}).status_code == 403


@pytest.mark.parametrize("stop", ["revoked", "changed", "missing"])
def test_manager_scopes_and_payment_priority(sample, client, settings, stop):
    from apps.billing.observer.test_observer import make_payment

    user, i, a, b, m, _ = sample
    grant(user)
    p = make_payment("TEST", city=a.branch_name, company=i.insurer_name)
    backup = LeasingManager.objects.create(
        branch=b, name="Куратор", email="copy@example.org"
    )
    other = LeasingManager.objects.create(
        branch=a, name="Второй", email="second@example.org"
    )
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {a.pk: ["branch@example.org"]}
    settings.ALLIANCE_BACKUP_MANAGER_ID = backup.pk
    base = f"{URL}?tab=route&purpose=forward&branch={a.pk}"
    assert save(client, base, to=["branch:0"], cc=["backup"]).status_code == 302
    for person in (m, other):
        url = base + f"&manager={person.pk}"
        ctx = client.get(url).context
        assert ctx["scope"] == f"forward:None:{a.pk}:None:m:{person.pk}"
        assert ctx["inherited"]
        assert (
            save(client, url, to=["manager"], cc=["backup"], replace="yes").status_code
            == 302
        )
    catalog = client.get(URL + "?tab=route").context["catalog"]["rows"]
    assert len(catalog) == 3
    for row in catalog:
        ctx = client.get(URL + "?" + row["query"]).context
        assert ctx["answer"]["to"] == row["to"]
        assert ctx["manager"] == row["manager"] and not ctx["inherited"]

    def resolve(person=None, payment=None):
        return suggest(
            purpose="forward",
            insurer_id=i.pk,
            branch_id=a.pk,
            manager_id=person.pk if person else None,
            payment_id=payment,
        )

    assert resolve()["to"] == ["branch@example.org"]
    assert resolve(other)["to"] == [other.email]
    p.policy.leasing_manager = backup
    p.policy.save()
    inherited = resolve(backup, p.pk)
    assert inherited["ready"] and inherited["to"] == ["branch@example.org"]
    assert inherited["cc"] == [backup.email]
    p.policy.leasing_manager = m
    p.policy.save()
    assert resolve(m, p.pk)["to"] == [m.email]
    if stop == "revoked":
        assert (
            save(client, base + f"&manager={m.pk}", action="revoked").status_code == 302
        )
    else:
        m.email = "" if stop == "missing" else "different@example.org"
        m.save()
    assert not resolve(m, p.pk)["ready"] and not resolve(m)["to"]
    assert resolve(other)["to"] == [other.email]
    url = base + f"&manager={m.pk}&insurer={i.pk}&payment={p.pk}"
    assert (
        save(client, url, to=["branch:0"], cc=["backup"], replace="yes").status_code
        == 302
    )
    assert resolve(m, p.pk)["to"] == ["branch@example.org"]
    assert not resolve(m)["ready"]


def test_legacy_link_preserves_branch_scope(sample, client, settings):
    from .test_route_catalog import add

    u, i, a, b, m, c = sample
    grant(u)
    settings.ALLIANCE_BRANCH_EXTRA_EMAILS = {a.pk: ["office@example.org"]}
    legacy = add(None, a, purpose="forward", manager=m.pk, keys=("branch:0", "manager"))
    (row,) = client.get(URL + "?tab=route").context["catalog"]["rows"]
    link = URL + "?" + row["query"]
    ctx = client.get(link).context
    assert ctx["scope"] == legacy.scope and not ctx["manager_scope"]
    assert [r["key"] for r in ctx["route_rows"] if r["role"]] == ["branch:0", "manager"]
    assert (
        save(client, link, to=["branch:0"], cc=["manager"], replace="yes").status_code
        == 302
    )
    assert Route.objects.get(version=2).scope == legacy.scope
