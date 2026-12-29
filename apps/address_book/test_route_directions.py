"""Direction-specific invoice recipients, tested via the staff UI."""
import pytest

from apps.billing.observer.test_observer import local, make_payment, make_email
from apps.insurers.models import InsuranceType, Insurer
from .models import Channel, Contact, Route
from .test_book import URL
from .test_request_pairs import LIST, manager

pytestmark = pytest.mark.django_db
BOOK = URL + "?tab=route"


def change_type(payment, name):
    policy = payment.policy
    policy.insurance_type = InsuranceType.objects.get_or_create(name=name)[0]
    policy.save(update_fields=["insurance_type"])
    return payment


def payment(number, name="КАСКО"):
    return change_type(make_payment(number, company="Ингосстрах"), name)


def contact(insurer, code):
    person = Contact.objects.create(
        name=code,
        insurer=insurer,
        directions=[code] if code else [],
        territories=["all"],
        status="active",
    )
    channel = Channel.objects.create(
        kind="email",
        status="active",
        contact=person,
        value=(code or "unset") + "@example.org",
    )
    return f"channel:{channel.pk}"


@pytest.fixture
def data(manager):
    p = payment("A")
    insurer = p.policy.insurer
    insurer.email_primary = "default@example.org"
    insurer.save(update_fields=["email_primary"])
    contact(insurer, "")
    car = contact(insurer, "kasko")
    equip = contact(insurer, "equipment")
    url = BOOK + f"&purpose=request&insurer={insurer.pk}&branch={p.policy.branch_id}"
    return p, url, car, equip


def form(manager, url, key):
    return dict(
        signature=manager.get(url).context["signature"], action="active", to=key
    )


def test_split_group_and_signature(manager, data):
    p, url, car, equip = data
    machine = payment("B", "Спецтехника")
    payment("C", "Имущество")
    result = manager.get(LIST)
    groups = {g["direction"]: g for g in result.context["request_list"]["pairs"]}
    assert {k: len(v["deadlines"]) for k, v in groups.items()} == {
        "kasko": 1,
        "equipment": 2,
    }
    assert "Спецтехника и имущество" in result.content.decode()
    quick = URL + "?" + groups["equipment"]["query"]
    page = manager.get(quick)
    assert page.context["single_request"]
    assert len(page.context["request_preview"]["deadlines"]) == 2
    (row,) = page.context["route_rows"]
    assert row["key"] == equip and not row["role"]
    assert 'name="to"' in page.content.decode()
    post = form(manager, quick, equip)
    assert manager.post(quick, {**post, "to": car}).status_code == 400
    assert manager.post(URL + "?" + groups["kasko"]["query"], post).status_code == 409
    change_type(machine, "КАСКО")
    assert manager.post(quick, post).status_code == 409
    change_type(machine, "Спецтехника")
    assert manager.post(quick, post).status_code == 302
    remaining = manager.get(LIST).context["request_list"]
    assert remaining["total"] == 1 and remaining["pairs"][0]["direction"] == "kasko"
    assert Route.objects.get().scope.endswith(":d:equipment")


def test_catalog_and_card(manager, data):
    p, url, car, equip = data
    insurer = p.policy.insurer_id
    card = BOOK + "&for_contact=" + str(Contact.objects.get(name="kasko").pk)
    create = URL + "?" + manager.get(card).context["contact_rules"]["create_query"]
    first = manager.get(create)
    assert (
        not first.context.get("scope")
        and 'name="direction" required' in first.content.decode()
    )
    create += "&direction=kasko"
    (row,) = manager.get(create).context["route_rows"]
    assert row["key"] == car and row["preferred"] and not row["role"]
    common = form(manager, create, car)
    assert manager.post(create, common).status_code == 302
    assert manager.get(create).context["duplicate"]
    assert manager.post(create, common).status_code == 409
    assert (
        "direction=kasko"
        in manager.get(card).context["contact_rules"]["groups"][0][1][0]["query"]
    )
    second = url + "&direction=equipment&new=1"
    post = form(manager, second, equip)
    assert manager.post(second, post).status_code == 302
    cat = BOOK + f"&filter_insurer={insurer}&filter_branch={p.policy.branch_id}"
    initial = manager.get(cat).context["catalog"]
    assert len(initial["rows"]) == 2
    assert [c["count"] for c in initial["directions"]] == [2, 1, 1]
    filtered = manager.get(cat + "&filter_direction=equipment").context["catalog"]
    (row,) = filtered["rows"]
    assert "Спецтехника и имущество" in row["title"]
    assert row["to"] == ["equipment@example.org"]
    edit = URL + "?" + row["query"] + "&edit=1"
    page = manager.get(edit)
    assert page.context["scope"].endswith(":d:equipment")
    assert "filter_direction=equipment" in page.context["catalog_query"]
    assert (
        manager.post(
            edit, dict(action="blocked", signature=page.context["signature"])
        ).status_code
        == 302
    )
    (active,) = manager.get(cat).context["catalog"]["rows"]
    assert active["direction"] == "kasko"
    assert not manager.get(url + "&direction=equipment").context["answer"]["ready"]


def test_direction_guard(manager, data):
    p, url, car, equip = data
    assert not manager.get(url).context.get("signature")
    k = url + "&direction=kasko"
    post = form(manager, k, car)
    assert manager.post(url, post).status_code == 409
    assert manager.post(k, {**post, "direction": "equipment"}).status_code == 409
    assert manager.post(k, {**post, "to": equip}).status_code == 400
    assert manager.post(k + "&direction=kasko", post).status_code == 404
    assert manager.get(url + "&direction=unknown").status_code == 404
    assert (
        manager.get(url.replace("request", "quote") + "&direction=kasko").status_code
        == 404
    )
    assert (
        "direction" not in manager.get(url.replace("request", "quote")).context["scope"]
    )
    other = Insurer.objects.create(insurer_name="Другая")
    assert manager.get(BOOK + f"&insurer={other.pk}&direction=kasko").status_code == 404
    exception = url + f"&payment={p.pk}"
    assert manager.get(exception).context["direction"] == "kasko"
    post = form(manager, exception, car)
    change_type(p, "Имущество")
    assert manager.post(exception, post).status_code == 409
    assert manager.get(exception + "&direction=kasko").context["invalid_payment"]
    change_type(p, "Иное")
    assert manager.get(exception).context["invalid_payment"]
    (group,) = manager.get(LIST).context["request_list"]["pairs"]
    assert not group.get("query") and group["direction"] == "unknown"
    assert not Route.objects.exists()


def test_no_generic_history(manager, data):
    p, url, car, equip = data
    other = payment("old", "Имущество")
    email = make_email(other, "sent", address="kasko@example.org", attempts=("sent",))
    email.subject = "Запрос — ДФА-old — old — Краснодар — Ингосстрах"
    email.save(update_fields=["subject"])
    page = manager.get(url + "&direction=kasko")
    assert "Запросов в Flow — 1" not in page.content.decode()
    assert not any(row.get("sent_count") for row in page.context["route_rows"])
    matched = manager.get(url + "&direction=equipment")
    assert "Запросов в Flow — 1" in matched.content.decode()


def test_branch_coverage_and_inheritance(manager, data):
    p, url, car, equip = data
    insurer = p.policy.insurer_id
    common = BOOK + f"&purpose=request&insurer={insurer}&new=1"
    for code, key in (("equipment", equip), ("kasko", car)):
        target = common + "&direction=" + code
        assert manager.post(target, form(manager, target, key)).status_code == 302
    branch = url + "&direction=equipment"
    create = branch + "&new=1"
    assert not any(row["role"] for row in manager.get(create).context["route_rows"])
    assert manager.post(create, form(manager, create, equip)).status_code == 302
    cat = BOOK + f"&filter_insurer={insurer}&filter_branch={p.policy.branch_id}"

    def coverage():
        return {
            r["direction"]: r["branch"]
            for r in manager.get(cat).context["catalog"]["rows"]
        }

    assert coverage() == {"equipment": p.policy.branch, "kasko": None}
    edit = branch + "&edit=1"
    sig = manager.get(edit).context["signature"]
    assert manager.post(edit, dict(action="blocked", signature=sig)).status_code == 302
    assert coverage() == {"equipment": None, "kasko": None}
    assert manager.get(branch).context["answer"]["to"] == ["equipment@example.org"]
    stopped = manager.get(edit)
    assert stopped.context["can_enable"]
    assert (
        manager.post(
            edit, dict(action="enable", signature=stopped.context["signature"])
        ).status_code
        == 302
    )
    assert coverage()["equipment"] == p.policy.branch


def test_old_links_and_empty_pool(manager, data):
    p, url, car, equip = data
    Contact.objects.filter(name="kasko").update(directions=[])
    body = manager.get(url + "&direction=kasko").content.decode()
    assert "direction=unset" in body and 'id="route-save"' not in body
    assert not manager.get(url + "&edit=1").context.get("signature")
    old = url + "&requests=next&new=1"
    assert manager.get(old).url == LIST
    assert manager.post(old, dict(action="active", to=car)).status_code == 409
    assert not Route.objects.exists()


def test_changed_policy_does_not_hide_new_gap(manager, data):
    p, url, car, equip = data
    exact = url + f"&payment={p.pk}&direction=kasko&new=1"
    assert manager.post(exact, form(manager, exact, car)).status_code == 302
    assert manager.get(LIST).context["request_list"]["total"] == 0
    change_type(p, "Имущество")
    (group,) = manager.get(LIST).context["request_list"]["pairs"]
    assert group["direction"] == "equipment"
    assert "direction=equipment" in group["query"]
