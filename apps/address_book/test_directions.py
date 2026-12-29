"""Invoice rules are independent by direction, including retirement and fallback."""
import pytest

from apps.billing.observer.test_book_rules import history_rule, pair
from apps.billing.observer.test_observer import make_payment
from apps.insurers.models import Branch, InsuranceType, Insurer
from apps.policies.models import Policy

from . import directions
from .models import Contact, Channel, RequestSplit, Route
from .route_continuity import matches_target
from .route_state import checked_saved
from .services import matches_payment, options, suggest
from .yonote_import import mark, digest

pytestmark = pytest.mark.django_db


@pytest.fixture
def payment():
    return make_payment(company="Ингосстрах")


def contact(p, name, lines, *, common=False):
    c = Contact.objects.create(
        insurer=p.policy.insurer,
        name=name,
        status="active",
        directions=lines,
        territories=[" All "] if common else [],
    )
    if not common:
        c.branches.add(p.policy.branch)
    ch = Channel.objects.create(
        contact=c, kind="email", status="active", value=name + "@example.org"
    )
    return ch


def rule(
    p, direction, ch=None, *, common=False, once=False, version=1, status="active"
):
    i = p.policy.insurer_id
    b = None if common else p.policy.branch_id
    pk = p.pk if once else None
    targets = []
    if ch:
        key = f"channel:{ch.pk}"
        targets = [
            dict(
                role="to",
                key=key,
                stamp=options("request", i, b, direction=direction)[key]["stamp"],
            )
        ]
    return Route.objects.create(
        purpose="request",
        scope=directions.scope(f"request:{i}:{b}:{pk}", direction),
        insurer_id=i,
        branch_id=b,
        payment_id=pk,
        author_id=1,
        version=version,
        status=status,
        targets=targets,
    )


def resolve(p, **kwargs):
    return suggest(
        purpose="request",
        insurer_id=p.policy.insurer_id,
        branch_id=p.policy.branch_id,
        payment_id=p.pk,
        **kwargs,
    )


def test_id_pin_exact_name_and_types(payment):
    p = payment.policy
    company = p.insurer
    other = Insurer.objects.create(insurer_name="Ингосстрах другой")
    assert directions.split(company) and directions.split(company.pk)
    assert not directions.split(None) and not directions.split(other)
    assert directions.for_policy(p) == "kasko"
    RequestSplit.objects.create(insurer=company)
    company.insurer_name = "Новое название"
    company.save()
    assert directions.split(company) and directions.split_ids() == {company.pk}
    for name, expected in [
        ("Спецтехника", "equipment"),
        (" Имущество ", "equipment"),
        ("КАСКО и имущество", "unknown"),
        ("", "unknown"),
    ]:
        p.insurance_type = InsuranceType(name=name)
        assert directions.for_policy(p, split_ids=directions.split_ids()) == expected
    p.insurer = other
    assert directions.for_policy(p) == ""


def test_candidates_require_declared_coverage_and_verified_mail(payment):
    i = pair(payment)
    b = payment.policy.branch_id
    _, _, _, legacy = history_rule(payment)
    home = contact(payment, "home", ["kasko"])
    home.contact.branches.clear()
    Contact.objects.filter(pk=home.contact_id).update(branch_id=b)
    wrong = contact(payment, "wrong", ["kasko"])
    wrong.contact.branches.set([Branch.objects.create(branch_name="Другой филиал")])
    contact(payment, "unspecified", [])
    contact(payment, "other", ["equipment"])
    both = contact(payment, "both", ["equipment", "kasko"], common=True)
    local = contact(payment, "local", ["kasko"])
    for name, model, fields in [
        ("closed", Contact, dict(private=True)),
        ("hidden", Channel, dict(private=True)),
        ("retired", Contact, dict(status="archived")),
        ("pending", Channel, dict(status="review")),
    ]:
        ch = contact(payment, name, ["kasko"])
        model.objects.filter(pk=ch.pk if model == Channel else ch.contact_id).update(
            **fields
        )
    pool = options("request", i.pk, b, direction="kasko")
    assert set(pool) == {f"channel:{ch.pk}" for ch in (local, both)}
    assert set(options("request", i.pk, None, direction="kasko")) == {
        f"channel:{both.pk}"
    }
    assert not checked_saved(legacy, pool)
    assert not resolve(payment)["ready"]
    assert "email_primary" in options("quote", i.pk, b)
    for code in ["", "unknown", "other"]:
        assert not options("request", i.pk, b, direction=code)
        assert not suggest(
            purpose="request", insurer_id=i.pk, branch_id=b, direction=code
        )["ready"]


def test_live_policy_change_and_shared_equipment_rule(payment):
    p = payment.policy
    common = contact(payment, "technical", ["equipment"], common=True)
    technical = rule(payment, "equipment", common, common=True)
    assert not resolve(payment)["ready"]
    kasko = contact(payment, "auto", ["kasko"])
    rule(payment, "kasko", kasko, once=True)
    assert resolve(payment)["to"] == [kasko.value]
    for name in ["Спецтехника", "Имущество"]:
        kind = InsuranceType.objects.get_or_create(name=name)[0]
        Policy.objects.filter(pk=p.pk).update(insurance_type=kind)
        assert not resolve(payment, direction="kasko")["ready"]
        assert not matches_payment(
            payment.pk, p.insurer_id, p.branch_id, None, direction="kasko"
        )
        assert resolve(payment)["rule_id"] == technical.pk
    Policy.objects.filter(pk=p.pk).update(
        insurance_type=InsuranceType.objects.create(name="Неизвестный")
    )
    assert not resolve(payment)["ready"]


def test_independent_stop_delete_and_inheritance(payment):
    all_branches = contact(payment, "all", ["kasko"], common=True)
    city = contact(payment, "city", ["kasko"])
    direct = contact(payment, "once", ["kasko"])
    rule(payment, "equipment", contact(payment, "other", ["equipment"]))
    shared = rule(payment, "kasko", all_branches, common=True)
    branch = rule(payment, "kasko", city)
    assert resolve(payment)["rule_id"] == branch.pk
    rule(payment, "kasko", direct, once=True)
    assert resolve(payment)["to"] == [direct.value]
    rule(payment, "kasko", once=True, status="blocked", version=2)
    assert not resolve(payment)["ready"]
    rule(payment, "kasko", once=True, status="deleted", version=3)
    assert resolve(payment)["to"] == [city.value]
    stopped = rule(payment, "kasko", status="blocked", version=2)
    assert resolve(payment, changed=stopped)["rule_id"] == shared.pk
    rule(payment, "kasko", city, version=3)
    assert resolve(payment)["to"] == [city.value]
    rule(payment, "kasko", status="revoked", version=4)
    assert not resolve(payment)["ready"]
    rule(payment, "kasko", status="deleted", version=5)
    assert resolve(payment)["to"] == [all_branches.value]
    all_branches.contact.territories = []
    all_branches.contact.save()
    all_branches.contact.branches.add(payment.policy.branch)
    assert not resolve(payment)["ready"]


def test_recipient_stamp_rejects_another_direction_and_legacy_lookup(payment):
    c = contact(payment, "multi", ["kasko", "equipment"])
    saved = rule(payment, "kasko", c)
    target = saved.targets[0]
    assert len(target["stamp"]) == 7 and target["stamp"][-1] == "kasko"
    for purpose, code in [("request", "equipment"), ("quote", "")]:
        other = options(purpose, saved.insurer_id, saved.branch_id, direction=code)
        assert not matches_target(target, other[target["key"]])
        assert not checked_saved(saved, other)
    assert resolve(payment)["ready"]
    Contact.objects.filter(pk=c.contact_id).update(directions=["equipment"])
    assert not resolve(payment)["ready"]


def test_import_rollback_preserves_pre_split_fingerprint():
    card = Contact.objects.create(name="Тест")
    old = digest(
        [
            {
                f.attname: str(getattr(card, f.attname))
                for f in card._meta.concrete_fields
                if f.name != "directions"
            },
            [],
            [],
        ]
    )
    assert mark(card) == old
    card.directions = ["kasko"]
    assert mark(card) != old


def test_audited_change_of_direction_only_affects_invoice_request(payment):
    from .models import SourceRecord
    from .views import snapshot

    mail = contact(payment, "demo", ["kasko"])
    card = mail.contact
    saved = rule(payment, "kasko", mail)
    key = saved.targets[0]["key"]
    quote = ("quote", saved.insurer_id, saved.branch_id)
    proposal = options(*quote)[key]

    def revise(**changes):
        before = snapshot(card)
        for field, value in changes.items():
            setattr(card, field, value)
        card.version += 1
        card.save()
        SourceRecord.objects.create(
            source="audit",
            key=f"edit:{card.version}",
            status="accepted",
            contact=card,
            raw=dict(before=before, after=snapshot(card)),
            data={"action": "Изменение"},
        )

    revise(note="Уточнение")
    assert resolve(payment)["ready"]
    revise(directions=[])
    assert not resolve(payment)["ready"]
    revise(directions=["kasko"])
    assert not resolve(payment)["ready"]
    assert matches_target(proposal, options(*quote)[key])
