from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from apps.insurers.models import CommissionRate

from .test_osago_admin import _form_errors, _management

pytestmark = [pytest.mark.admin, pytest.mark.django_db]


@pytest.fixture
def change_case(
    policy_factory, insurer_factory, commission_rate_factory, payment_schedule_factory
):
    start = timezone.localdate() + timedelta(days=10)
    old = commission_rate_factory(kv_percent=12)
    policy = policy_factory(
        insurer=old.insurer, insurance_type=old.insurance_type, start_date=start
    )
    target = insurer_factory(insurer_name="Новая компания")
    for offset, percent in ((None, 15), (0, 18), (1, 23)):
        rate = commission_rate_factory(
            insurer=target,
            insurance_type=old.insurance_type,
            kv_percent=percent,
            effective_from=start + timedelta(days=offset)
            if offset is not None
            else None,
        )
        if offset == 0:
            proposed = rate
    for i, flags in enumerate(
        (
            {"paid_date": start},
            {"insurer_date": start},
            {"alliance_paid": True},
            {},
            {},
        ),
        1,
    ):
        row = payment_schedule_factory(
            policy=policy,
            installment_number=i,
            due_date=start + timedelta(days=i),
            **flags,
        )
        row.kv_rub = Decimal("123.45") if i != 5 else Decimal(0)
        row.save()
    return policy, proposed


def prepare(client, policy, target, choice="apply"):
    section = "osagopolicy" if policy.is_osago else "policy"
    url = reverse(f"admin:policies_{section}_change", args=[policy.pk])
    response = client.get(url)
    form = response.context["adminform"].form
    data = {k: v for k, v in form.initial.items() if k in form.fields and v is not None}
    data.update(insurer=target.insurer_id, insurance_type=target.insurance_type_id)
    data.update(_management("info_tags", 0))
    rows = list(policy.payment_schedule.all())
    data.update(_management("payment_schedule", len(rows), len(rows)))
    for i, row in enumerate(rows):
        for name in (
            "id",
            "policy_id",
            "year_number",
            "installment_number",
            "due_date",
            "amount",
            "insurance_sum",
            "kv_rub",
            "paid_date",
            "insurer_date",
            "alliance_paid",
            "payment_info",
        ):
            value = getattr(row, name)
            if value is not None and value is not False:
                data[f"payment_schedule-{i}-{name.removesuffix('_id')}"] = value
    preview = client.get(
        reverse("insurers:api_commission_rate"),
        {
            "insurer_id": target.insurer_id,
            "insurance_type_id": target.insurance_type_id,
            "start_date": policy.start_date.isoformat(),
        },
    ).json()
    data.update(
        _rate_snapshot=form.review_stamp,
        _rate_choice=choice,
        _rate_offer=preview["selection"],
    )
    return url, data


def schedule(policy):
    return list(
        policy.payment_schedule.values_list(
            "pk",
            "amount",
            "kv_rub",
            "paid_date",
            "insurer_date",
            "alliance_paid",
            "due_date",
        )
    )


@pytest.mark.parametrize("repair", [False, True])
def test_confirm_only_open_links(admin_client, change_case, repair):
    policy, target = change_case
    old = policy.commission_rate_id
    if repair:
        policy.insurer = target.insurer
        policy.commission_rate = None
        policy.save()
    before = schedule(policy)
    url, data = prepare(admin_client, policy, target)
    response = admin_client.post(url, data)
    assert response.status_code == 302, _form_errors(response)
    policy.refresh_from_db()
    assert policy.default_commission_rate == target
    assert policy.commission_rate_origin == "date"
    assert (
        list(policy.payment_schedule.values_list("commission_rate_id", flat=True))
        == [old] * 3 + [target.pk] * 2
    )
    assert schedule(policy) == before
    assert not admin_client.get(url).context["rate_review"].mismatch


@pytest.mark.parametrize("missing", [True, False])
def test_keep_preserves_links_without_inheriting_foreign_rate(
    admin_client, change_case, missing
):
    policy, target = change_case
    if missing:
        CommissionRate.objects.filter(insurer=target.insurer).delete()
    old = policy.commission_rate_id
    before = schedule(policy)
    url, data = prepare(admin_client, policy, target, "keep")
    data.pop("commission_rate")
    if missing:
        assert (
            admin_client.post(url, {**data, "_rate_choice": "apply"}).status_code == 200
        )
        policy.refresh_from_db()
        assert policy.insurer_id != target.insurer_id
    response = admin_client.post(url, data)
    assert response.status_code == 302, _form_errors(response)
    policy.refresh_from_db()
    assert policy.insurer_id == target.insurer_id
    assert policy.commission_rate_id == old and policy.default_commission_rate is None
    assert not policy.payment_schedule.exclude(commission_rate_id=old).exists()
    assert schedule(policy) == before
    field = str(admin_client.get(url).context["adminform"].form["commission_rate"])
    selected = next(line for line in field.splitlines() if " selected" in line)
    assert "не применяется" in selected and "data-percent" not in selected


@pytest.mark.parametrize(
    "case",
    [
        "rate",
        "paid",
        "start",
        "choice",
        "closed",
        "terminated",
        "inline",
        "mark_paid",
        "delete",
    ],
)
def test_refuse_stale_or_ineligible(admin_client, change_case, case):
    policy, target = change_case
    if case == "closed":
        policy.end_date = timezone.localdate() - timedelta(days=1)
        policy.save()
    if case == "terminated":
        policy.termination_date = timezone.localdate()
        policy.save()
    url, data = prepare(admin_client, policy, target)
    if case == "rate":
        target.kv_percent = 25
        target.save()
    if case == "paid":
        policy.payment_schedule.filter(installment_number=4).update(
            paid_date=policy.start_date
        )
    if case == "start":
        data["start_date"] = policy.start_date + timedelta(days=1)
    if case == "choice":
        del data["_rate_choice"]
    if case == "mark_paid":
        data["payment_schedule-4-paid_date"] = policy.start_date + timedelta(days=6)
    if case == "delete":
        data["payment_schedule-4-DELETE"] = "on"
    if case == "inline":
        data["payment_schedule-4-kv_rub"] = "456"
    before = schedule(policy)
    response = admin_client.post(url, data)
    assert response.status_code == 200
    assert any(_form_errors(response))
    policy.refresh_from_db()
    assert policy.insurer_id != target.insurer_id
    assert not policy.payment_schedule.filter(commission_rate=target).exists()
    assert schedule(policy) == before


def test_change_kind_and_check_permissions(
    admin_client,
    client,
    django_user_model,
    change_case,
    insurance_type_factory,
    commission_rate_factory,
):
    policy, _ = change_case
    target = commission_rate_factory(
        insurer=policy.insurer, insurance_type=insurance_type_factory(name="Новый вид")
    )
    url, data = prepare(admin_client, policy, target)
    editor = django_user_model.objects.create_user(username="editor", is_staff=True)
    editor.user_permissions.add(Permission.objects.get(codename="change_policy"))
    client.force_login(editor)
    refused = client.post(url, data)
    assert refused.status_code == 200
    assert "права на изменение платежей" in refused.content.decode()
    policy.refresh_from_db()
    assert policy.insurance_type != target.insurance_type
    admin_client.force_login(django_user_model.objects.get(is_superuser=True))
    response = admin_client.post(url, data)
    assert response.status_code == 302, _form_errors(response)
    assert policy.payment_schedule.get(installment_number=4).commission_rate == target


def test_regular_save_never_repairs_mismatch(admin_client, change_case):
    policy, target = change_case
    policy.insurer = target.insurer
    policy.save()
    url, data = prepare(admin_client, policy, target)
    del data["_rate_choice"]
    response = admin_client.post(url, data)
    assert response.status_code == 302, _form_errors(response)
    policy.refresh_from_db()
    assert policy.default_commission_rate is None
    assert not policy.payment_schedule.filter(commission_rate=target).exists()


@pytest.fixture
def osago_change(
    policy_factory,
    insurance_type_factory,
    insurer_factory,
    commission_rate_factory,
    payment_schedule_factory,
):
    kind = insurance_type_factory(name="ОСАГО", is_osago=True)
    old = commission_rate_factory(insurance_type=kind, kv_percent=7)
    target = commission_rate_factory(
        insurance_type=kind,
        insurer=insurer_factory(insurer_name="Вторая компания"),
        kv_percent=9,
    )
    start = timezone.localdate()
    policy = policy_factory(
        insurer=old.insurer,
        insurance_type=kind,
        start_date=start,
        end_date=start + timedelta(days=300),
        franchise=0,
    )
    payment_schedule_factory(policy=policy, insurance_sum=None, due_date=start)
    return policy, target


def test_osago_uses_fixed_kind_and_keeps_amount(admin_client, osago_change):
    policy, target = osago_change
    before = schedule(policy)
    url, data = prepare(admin_client, policy, target)
    data.pop("insurance_type")
    response = admin_client.post(url, data)
    assert response.status_code == 302, _form_errors(response)
    assert policy.payment_schedule.get().commission_rate == target
    assert schedule(policy) == before
