"""Отвязка полиса от свода и предупреждения при повторной привязке."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.policies.flow_api import statuses
from apps.policies.models import (
    FlowPolicyLink,
    FlowPolicySource,
    FlowPolicyUnlinkEvent,
    Policy,
    PaymentSchedule,
)
from apps.policies.services import flow_import
from apps.policies.services.flow_client import FlowError
from apps.policies.services.flow_link_warnings import (
    EARLY_START,
    ENDED_BEFORE_ACCEPTANCE,
    OTHER_SUMMARY,
    TERMINATED_BEFORE_ACCEPTANCE,
    assess,
)
from apps.policies.tests.test_flow_ui import open_review

pytestmark = pytest.mark.django_db


def _grant(user, *codes):
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="policies", codename__in=codes
        )
    )
    user = type(user).objects.get(pk=user.pk)
    return user


def _staff(django_user_model, name, *codes, active=True, staff=True):
    user = django_user_model.objects.create_user(
        username=name, is_staff=staff, is_active=active
    )
    if codes:
        user = _grant(user, *codes)
    return user


def _source(summary_id=77, *, mode="common", total=1, groups=None):
    return FlowPolicySource.objects.create(
        summary_id=summary_id, mode=mode, total=total, groups=groups or []
    )


def _link(
    source, policy, slot=0, *, user=None, created_from_summary=False, revision="rev-1"
):
    return FlowPolicyLink.objects.create(
        source=source,
        slot=slot,
        policy=policy,
        revision=revision,
        created_by=user,
        created_from_summary=created_from_summary,
    )


def _url(policy, link):
    return reverse("policies:unlink-flow", args=[policy.pk, link.pk])


def _post(client, policy, link, reason="Ошибочно привязан прошлогодний полис"):
    return client.post(_url(policy, link), {"reason": reason})


@pytest.fixture
def polis(policy_factory, payment_schedule_factory):
    policy = policy_factory(policy_number="POL-2024", dfa_number="ДФА-77")
    payment_schedule_factory(policy=policy, amount="1000.00", kv_rub="100.00")
    return policy


def test_superuser_unlinks_and_writes_audit(admin_client, admin_user, polis):
    source = _source()
    link = _link(source, polis, user=admin_user, created_from_summary=True)
    before = Policy.objects.values().get(pk=polis.pk)
    payments = list(PaymentSchedule.objects.filter(policy=polis).values())
    page = admin_client.get(_url(polis, link))
    assert page.status_code == 200
    assert "Отвязать от свода" in page.content.decode()
    assert "POL-2024" in page.content.decode()
    response = _post(admin_client, polis, link)
    assert response.status_code == 302
    assert response.url == reverse("policies:detail", args=[polis.pk])
    assert not FlowPolicyLink.objects.exists()
    assert not FlowPolicySource.objects.exists()
    assert Policy.objects.values().get(pk=polis.pk) == before
    assert list(PaymentSchedule.objects.filter(policy=polis).values()) == payments
    event = FlowPolicyUnlinkEvent.objects.get()
    assert event.link_id == link.pk
    assert event.policy_id == polis.pk
    assert event.policy_number == "POL-2024"
    assert event.summary_id == 77
    assert event.dfa_number == "ДФА-77"
    assert event.slot == 0
    assert event.mode == "common"
    assert event.revision == "rev-1"
    assert event.created_from_summary is True
    assert event.linked_by_id == admin_user.pk
    assert event.unlinked_by_id == admin_user.pk
    assert event.reason == "Ошибочно привязан прошлогодний полис"
    card = admin_client.get(response.url)
    assert "Связь со сделкой не установлена" in card.content.decode()


def test_staff_with_permission_unlinks(client, django_user_model, polis):
    user = _staff(django_user_model, "unlinker", "unlink_flow_policy")
    client.force_login(user)
    link = _link(_source(), polis, user=user)
    assert (
        _post(client, polis, link, reason="  Исправление привязки  ").status_code == 302
    )
    event = FlowPolicyUnlinkEvent.objects.get()
    assert event.reason == "Исправление привязки"
    assert event.unlinked_by_username == "unlinker"


@pytest.mark.parametrize(
    "staff,codes",
    [
        (True, ["view_policy"]),
        (True, ["change_policy", "delete_policy"]),
        (False, ["unlink_flow_policy"]),
        (False, ["link_flow_policy"]),
        (False, []),
    ],
)
def test_unlink_forbidden_without_link_or_unlink_right(
    client, django_user_model, polis, staff, codes
):
    user = _staff(
        django_user_model, f"u-{staff}-{'-'.join(codes) or 'none'}", *codes, staff=staff
    )
    client.force_login(user)
    link = _link(_source(), polis)
    response = _post(client, polis, link)
    assert response.status_code == 403
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


def test_link_right_allows_unlink_of_someone_elses_link(
    client, django_user_model, admin_user, polis
):
    linker = _staff(django_user_model, "linker", "link_flow_policy")
    client.force_login(linker)
    link = _link(_source(), polis, user=admin_user)
    assert (
        _post(client, polis, link, reason="исправляю чужую привязку").status_code == 302
    )
    event = FlowPolicyUnlinkEvent.objects.get()
    assert event.unlinked_by_id == linker.pk
    assert event.linked_by_id == admin_user.pk
    assert not FlowPolicyLink.objects.exists()


def test_create_and_change_combination_allows_unlink(client, django_user_model, polis):
    editor = _staff(
        django_user_model,
        "combo",
        "add_policy",
        "add_paymentschedule",
        "change_policy",
    )
    from apps.policies.flow_permissions import can_link, can_unlink

    editor = type(editor).objects.get(pk=editor.pk)
    assert can_link(editor) and can_unlink(editor)
    assert not editor.has_perm("policies.link_flow_policy")
    client.force_login(editor)
    link = _link(_source(summary_id=81), polis)
    assert _post(client, polis, link).status_code == 302


def test_group_membership_allows_unlink(client, django_user_model, polis):
    from django.contrib.auth.models import Group

    user = _staff(django_user_model, "grouped")
    group = Group.objects.create(name="Привязка ЗС")
    group.permissions.add(Permission.objects.get(codename="link_flow_policy"))
    user.groups.add(group)
    client.force_login(type(user).objects.get(pk=user.pk))
    link = _link(_source(summary_id=82), polis)
    assert _post(client, polis, link).status_code == 302
    assert FlowPolicyUnlinkEvent.objects.get().unlinked_by_username == "grouped"


def test_grant_and_revoke_change_unlink_access(client, django_user_model, polis):
    from apps.policies.flow_permissions import can_unlink

    user = _staff(django_user_model, "switch")
    client.force_login(user)
    first = _link(_source(summary_id=83), polis)
    assert _post(client, polis, first).status_code == 403
    user.user_permissions.add(Permission.objects.get(codename="link_flow_policy"))
    user = type(user).objects.get(pk=user.pk)
    assert can_unlink(user)
    client.force_login(user)
    assert _post(client, polis, first).status_code == 302
    user.user_permissions.clear()
    user = type(user).objects.get(pk=user.pk)
    assert not can_unlink(user)
    client.force_login(user)
    second = _link(_source(summary_id=84), polis)
    assert _post(client, polis, second).status_code == 403
    assert FlowPolicyLink.objects.filter(pk=second.pk).exists()


def test_anonymous_and_inactive_cannot_unlink(client, django_user_model, polis):
    link = _link(_source(), polis)
    anonymous = client.post(_url(polis, link), {"reason": "нет"})
    assert anonymous.status_code == 302 and "login" in anonymous.url
    inactive = _staff(django_user_model, "inactive", "unlink_flow_policy", active=False)
    client.force_login(inactive)
    # Неактивная сессия не проходит стандартную аутентификацию Django.
    rejected = _post(client, polis, link)
    assert rejected.status_code == 302 and "login" in rejected.url
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


def _another(policy_factory, polis, number):
    return policy_factory(
        policy_number=number,
        insurer=polis.insurer,
        branch=polis.branch,
        insurance_type=polis.insurance_type,
        client=polis.client,
    )


def test_get_and_bad_csrf_do_not_unlink(admin_user, polis):
    link = _link(_source(), polis)
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(admin_user)
    assert csrf_client.get(_url(polis, link)).status_code == 200
    assert csrf_client.post(_url(polis, link), {"reason": "причина"}).status_code == 403
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
def test_blank_reason_is_rejected(admin_client, polis, reason):
    link = _link(_source(), polis)
    response = _post(admin_client, polis, link, reason=reason)
    assert response.status_code == 400
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


def test_too_long_reason_is_rejected(admin_client, polis):
    link = _link(_source(), polis)
    response = _post(admin_client, polis, link, reason="я" * 1001)
    assert response.status_code == 400
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()


def test_substituted_ids_do_not_remove_another_link(
    admin_client, polis, policy_factory
):
    other = _another(policy_factory, polis, "OTHER")
    source = _source()
    kept = _link(source, other, slot=0)
    own_source = _source(summary_id=78)
    own = _link(own_source, polis, slot=0)
    response = admin_client.post(_url(polis, kept), {"reason": "чужая связь"})
    assert response.status_code == 302
    assert FlowPolicyLink.objects.filter(pk=kept.pk).exists()
    assert FlowPolicyLink.objects.filter(pk=own.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


def test_repeat_does_not_remove_a_new_link(admin_client, admin_user, polis):
    source = _source()
    link = _link(source, polis, user=admin_user)
    assert _post(admin_client, polis, link).status_code == 302
    source = _source()
    fresh = _link(source, polis, user=admin_user, revision="rev-2")
    again = admin_client.post(_url(polis, link), {"reason": "повтор старой формы"})
    assert again.status_code == 302
    assert FlowPolicyLink.objects.get().pk == fresh.pk
    assert FlowPolicyUnlinkEvent.objects.count() == 1


def test_only_selected_link_is_removed(admin_client, polis, policy_factory):
    source = _source(mode="separate", total=2)
    other = _another(policy_factory, polis, "KEEP")
    gone = _link(source, polis, slot=1)
    kept = _link(source, other, slot=2)
    assert _post(admin_client, polis, gone).status_code == 302
    assert list(FlowPolicyLink.objects.values_list("pk", flat=True)) == [kept.pk]
    assert FlowPolicySource.objects.filter(pk=source.pk).exists()


def test_audit_failure_rolls_back_unlink(admin_user, polis):
    link = _link(_source(groups=[{"first_slot": 1, "last_slot": 1}]), polis)
    with patch(
        "apps.policies.services.flow_unlink.FlowPolicyUnlinkEvent.objects.create",
        side_effect=RuntimeError("audit down"),
    ):
        with pytest.raises(RuntimeError):
            from apps.policies.services.flow_unlink import unlink_policy_from_summary

            unlink_policy_from_summary(
                policy_id=polis.pk, link_id=link.pk, user=admin_user, reason="причина"
            )
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


def test_delete_failure_rolls_back_template_reset(admin_user, polis):
    group = {
        "first_slot": 1,
        "last_slot": 2,
        "dfa": "ДФА-77",
        "revision": "rev-1",
        "version": "old",
        "template_policy_id": polis.pk,
        "template_policy_number": polis.policy_number,
        "template": {"policy": {"franchise": "1"}, "payments": []},
    }
    source = _source(mode="separate", total=2, groups=[group])
    link = _link(source, polis, slot=1)
    with patch(
        "apps.policies.services.flow_unlink.FlowPolicyLink.delete",
        side_effect=RuntimeError("delete failed"),
    ):
        with pytest.raises(RuntimeError):
            from apps.policies.services.flow_unlink import unlink_policy_from_summary

            unlink_policy_from_summary(
                policy_id=polis.pk, link_id=link.pk, user=admin_user, reason="причина"
            )
    source.refresh_from_db()
    assert source.groups[0]["template_policy_id"] == polis.pk
    assert source.groups[0]["version"] == "old"
    assert FlowPolicyLink.objects.filter(pk=link.pk).exists()
    assert not FlowPolicyUnlinkEvent.objects.exists()


def test_unlink_does_not_call_requests(admin_client, polis):
    link = _link(_source(), polis)
    with patch(
        "apps.policies.services.flow_client.requests.request",
        side_effect=AssertionError("ЗС не должен вызываться"),
    ):
        assert _post(admin_client, polis, link).status_code == 302
    assert not FlowPolicyLink.objects.exists()


def test_relink_after_unlink(admin_user, polis):
    source_snapshot = {
        "summary_id": 77,
        "revision": "rev-2",
        "dfa_number": polis.dfa_number,
        "source_object_count": 1,
        "offers": [],
        "variant": None,
    }
    link = _link(_source(), polis)
    from apps.policies.services.flow_unlink import unlink_policy_from_summary

    unlink_policy_from_summary(
        policy_id=polis.pk, link_id=link.pk, user=admin_user, reason="ошибочная связь"
    )
    policy, created = flow_import.save_linked_policy(
        source_snapshot,
        0,
        admin_user,
        existing_policy=polis,
        dfa_number=polis.dfa_number,
    )
    assert created is True and policy.pk == polis.pk
    assert FlowPolicyLink.objects.get().revision == "rev-2"
    assert FlowPolicyUnlinkEvent.objects.count() == 1


def test_common_policy_unlink_clears_registry(admin_client, polis):
    link = _link(_source(total=4), polis)
    assert _post(admin_client, polis, link).status_code == 302
    assert statuses([77])[77] == {"mode": None, "links": [], "total": 0}


def test_one_separate_slot_stays_available(admin_client, polis, policy_factory):
    source = _source(mode="separate", total=3)
    other = _another(policy_factory, polis, "SECOND")
    first = _link(source, polis, slot=1)
    _link(source, other, slot=2)
    assert _post(admin_client, polis, first).status_code == 302
    state = statuses([source.pk])[source.pk]
    assert state["mode"] == "separate"
    assert state["total"] == 3
    assert state["links"] == [
        {
            "position": 2,
            "policy_id": other.pk,
            "policy_number": "SECOND",
            "in_force": True,
        }
    ]


def test_last_separate_without_groups_removes_source(admin_client, polis):
    source = _source(mode="separate", total=2)
    link = _link(source, polis, slot=1)
    assert _post(admin_client, polis, link).status_code == 302
    assert not FlowPolicySource.objects.exists()
    assert statuses([77])[77]["links"] == []


def test_groups_survive_last_unlink_and_template_is_reset(
    admin_client, admin_user, polis, policy_factory
):
    other = _another(policy_factory, polis, "SAMPLE-2")
    other.dfa_number = "ДРУГОЙ"
    other.save(update_fields=["dfa_number"])
    groups = [
        {
            "first_slot": 1,
            "last_slot": 2,
            "dfa": "ДФА-77",
            "revision": "rev-1",
            "version": "keep-me",
            "template_policy_id": polis.pk,
            "template_policy_number": polis.policy_number,
            "template": {"policy": {}, "payments": [{"amount": "1"}]},
        },
        {
            "first_slot": 3,
            "last_slot": 4,
            "dfa": "ДРУГОЙ",
            "revision": "rev-1",
            "version": "other",
            "template_policy_id": other.pk,
            "template_policy_number": other.policy_number,
            "template": {"policy": {"franchise": "5"}, "payments": []},
        },
    ]
    source = _source(mode="separate", total=4, groups=groups)
    link = _link(source, polis, slot=1)
    _link(source, other, slot=3)
    assert _post(admin_client, polis, link).status_code == 302
    source.refresh_from_db()
    first, second = source.groups
    assert (
        first["first_slot"] == 1
        and first["last_slot"] == 2
        and first["dfa"] == "ДФА-77"
    )
    assert first["revision"] == "rev-1"
    assert first["version"] != "keep-me"
    assert "template" not in first
    assert "template_policy_id" not in first
    assert "template_policy_number" not in first
    assert second["template_policy_id"] == other.pk
    assert second["version"] == "other"
    assert second["template"]["policy"]["franchise"] == "5"
    assert FlowPolicyLink.objects.get().policy_id == other.pk
    event = FlowPolicyUnlinkEvent.objects.get()
    assert event.reset_groups == [
        {
            "first_slot": 1,
            "last_slot": 2,
            "dfa": "ДФА-77",
            "template_policy_id": polis.pk,
            "template_policy_number": "POL-2024",
        }
    ]
    with pytest.raises(FlowError):
        flow_import.save_linked_policy(
            {
                "summary_id": source.pk,
                "revision": "rev-1",
                "dfa_number": "ДФА-77",
                "source_object_count": 4,
                "offers": [],
                "variant": None,
            },
            2,
            admin_user,
            existing_policy=polis,
            dfa_number="ДФА-77",
            group_version="keep-me",
        )


def test_same_policy_resets_every_affected_group(admin_user, polis):
    groups = [
        {
            "first_slot": 1,
            "last_slot": 1,
            "dfa": "ДФА-77",
            "revision": "rev-1",
            "version": "a",
            "template_policy_id": polis.pk,
            "template_policy_number": polis.policy_number,
            "template": {"payments": [1]},
        },
        {
            "first_slot": 2,
            "last_slot": 2,
            "dfa": "ДФА-77",
            "revision": "rev-1",
            "version": "b",
            "template_policy_id": polis.pk,
            "template_policy_number": polis.policy_number,
            "template": {"payments": [2]},
        },
    ]
    source = _source(mode="separate", total=2, groups=groups)
    link = _link(source, polis, slot=1)
    from apps.policies.services.flow_unlink import unlink_policy_from_summary

    unlink_policy_from_summary(
        policy_id=polis.pk, link_id=link.pk, user=admin_user, reason="образец снят"
    )
    source.refresh_from_db()
    assert all("template" not in group for group in source.groups)
    assert [group["version"] for group in source.groups] != ["a", "b"]
    assert source.groups[0]["dfa"] == source.groups[1]["dfa"] == "ДФА-77"


def test_admin_journal_is_read_only(
    admin_client, admin_user, polis, client, django_user_model
):
    link = _link(_source(), polis, user=admin_user)
    _post(admin_client, polis, link)
    event = FlowPolicyUnlinkEvent.objects.get()
    changelist = reverse("admin:policies_flowpolicyunlinkevent_changelist")
    change = reverse("admin:policies_flowpolicyunlinkevent_change", args=[event.pk])
    add = reverse("admin:policies_flowpolicyunlinkevent_add")
    found = admin_client.get(changelist, {"q": "POL-2024"})
    assert found.status_code == 200 and "POL-2024" in found.content.decode()
    assert admin_client.get(changelist, {"q": "77"}).status_code == 200
    detail = admin_client.get(change)
    assert detail.status_code == 200
    assert "Ошибочно привязан прошлогодний полис" in detail.content.decode()
    assert admin_client.get(add).status_code == 403
    admin_client.post(change, {"reason": "подмена"})
    event.refresh_from_db()
    assert event.reason == "Ошибочно привязан прошлогодний полис"
    reader = _staff(django_user_model, "reader", "link_flow_policy")
    client.force_login(reader)
    assert client.get(changelist).status_code == 403
    operator = _staff(django_user_model, "unlink-only", "unlink_flow_policy")
    client.force_login(operator)
    assert client.get(changelist).status_code == 403
    viewer = _staff(django_user_model, "auditor", "view_flowpolicyunlinkevent")
    client.force_login(viewer)
    assert client.get(changelist).status_code == 200
    assert client.get(add).status_code == 403


def test_early_start_warning_is_conservative(policy_factory):
    today = timezone.localdate()
    policy = policy_factory(
        start_date=today - timedelta(days=90), end_date=today + timedelta(days=30)
    )
    snapshot = {"summary_id": 1, "accepted_at": timezone.now().isoformat()}
    assert EARLY_START in assess(policy, snapshot).warnings
    policy.start_date = today - timedelta(days=89)
    policy.save(update_fields=["start_date"])
    assert EARLY_START not in assess(policy, snapshot).warnings
    policy.start_date = today - timedelta(days=400)
    policy.end_date = today - timedelta(days=1)
    policy.save(update_fields=["start_date", "end_date"])
    warnings = assess(policy, snapshot).warnings
    assert ENDED_BEFORE_ACCEPTANCE in warnings and EARLY_START not in warnings
    snapshot["accepted_at"] = None
    assert assess(policy, snapshot).warnings == []
    policy.termination_date = today - timedelta(days=2)
    policy.end_date = today + timedelta(days=60)
    policy.start_date = today - timedelta(days=10)
    policy.save(update_fields=["termination_date", "end_date", "start_date"])
    snapshot["accepted_at"] = timezone.now().isoformat()
    warnings = assess(policy, snapshot).warnings
    assert TERMINATED_BEFORE_ACCEPTANCE in warnings
    assert ENDED_BEFORE_ACCEPTANCE not in warnings


def test_terminated_before_acceptance_needs_confirmation_both_ways(
    admin_client, policy_factory, settings
):
    settings.FLOW_HANDOFF_ENABLED = True
    settings.FLOW_ZS_BASE_URL = "https://zs.example"
    today = timezone.localdate()
    policy = policy_factory(
        policy_number="CLOSED",
        dfa_number="001-Ф",
        start_date=today - timedelta(days=15),
        end_date=today + timedelta(days=200),
        termination_date=today - timedelta(days=1),
    )
    source = {
        "schema_version": 1,
        "source": "zs",
        "revision": "original",
        "summary_id": 15,
        "request_id": 5,
        "dfa_number": "001-Ф",
        "client_name": policy.client.client_name,
        "client_inn": policy.client.client_inn,
        "insured_party": "lessee",
        "branch": policy.branch.branch_name,
        "selected_company": policy.insurer.insurer_name,
        "insurance_type": policy.insurance_type.name,
        "manager_name": "",
        "property_description": policy.property_description,
        "source_object_count": 1,
        "variant": None,
        "offers": [],
        "accepted_at": timezone.now().isoformat(),
    }
    review = open_review(admin_client, source)
    with patch(
        "apps.policies.flow_views.flow_client.fetch_snapshot", return_value=source
    ):
        page = admin_client.get(review)
        assert TERMINATED_BEFORE_ACCEPTANCE in page.content.decode()
        token = page.context["link_review_token"]
        assert (
            admin_client.post(
                review,
                {
                    "slot": 0,
                    "action": "link",
                    "policy_id": policy.pk,
                    "candidates": str(policy.pk),
                    "link_review_token": token,
                },
            ).status_code
            == 409
        )
        policy.termination_date = None
        policy.save(update_fields=["termination_date"])
        assert (
            admin_client.post(
                review,
                {
                    "slot": 0,
                    "action": "link",
                    "policy_id": policy.pk,
                    "candidates": str(policy.pk),
                    "acknowledge": "yes",
                    "link_review_token": token,
                },
            ).status_code
            == 409
        )
    snapshot = dict(source, summary_id=16, revision="r-term")
    url = reverse("policies:link-zs-confirm", args=[policy.pk, 16])
    policy.termination_date = today - timedelta(days=1)
    policy.save(update_fields=["termination_date"])
    with patch(
        "apps.policies.reverse_flow_views.flow_client.fetch_snapshot",
        return_value=snapshot,
    ):
        page = admin_client.get(url)
        assert TERMINATED_BEFORE_ACCEPTANCE in page.content.decode()
        assert (
            admin_client.post(
                url,
                {
                    "confirmation_token": page.context["confirmation_token"],
                    "slot": "0",
                    "confirm": "yes",
                },
            ).status_code
            == 409
        )


def test_new_staff_does_not_receive_unlink_permission(django_user_model):
    user = django_user_model.objects.create_user("fresh", is_staff=True)
    assert not user.has_perm("policies.unlink_flow_policy")
    assert Permission.objects.filter(codename="unlink_flow_policy").exists()


def test_forward_and_reverse_warnings(admin_client, policy_factory, settings):
    settings.FLOW_HANDOFF_ENABLED = True
    settings.FLOW_ZS_BASE_URL = "https://zs.example"
    today = timezone.localdate()
    old = policy_factory(
        policy_number="OLD",
        dfa_number="001-Ф",
        start_date=today - timedelta(days=400),
        end_date=today - timedelta(days=30),
    )
    source = {
        "schema_version": 1,
        "source": "zs",
        "revision": "original",
        "summary_id": 7,
        "request_id": 5,
        "dfa_number": "001-Ф",
        "client_name": old.client.client_name,
        "client_inn": old.client.client_inn,
        "insured_party": "lessee",
        "branch": old.branch.branch_name,
        "selected_company": old.insurer.insurer_name,
        "insurance_type": old.insurance_type.name,
        "manager_name": "",
        "property_year": None,
        "property_description": old.property_description,
        "source_object_count": 1,
        "variant": None,
        "offers": [],
        "accepted_at": timezone.now().isoformat(),
        "lease_start_date": "2024-01-01",
        "lease_end_date": "2027-01-01",
    }
    review = open_review(admin_client, source)
    with patch(
        "apps.policies.flow_views.flow_client.fetch_snapshot", return_value=source
    ):
        page = admin_client.get(review)
        assert ENDED_BEFORE_ACCEPTANCE in page.content.decode()
        assert "Дата акцепта:" in page.content.decode()
        denied = admin_client.post(
            review,
            {
                "slot": 0,
                "action": "link",
                "policy_id": old.pk,
                "candidates": str(old.pk),
                "acknowledge": "yes",
            },
        )
        assert denied.status_code == 409
        assert not FlowPolicyLink.objects.exists()
        saved = admin_client.post(
            review,
            {
                "slot": 0,
                "action": "link",
                "policy_id": old.pk,
                "candidates": str(old.pk),
                "acknowledge": "yes",
                "link_review_token": page.context["link_review_token"],
            },
        )
    assert saved.status_code == 302
    assert FlowPolicyLink.objects.get().policy_id == old.pk


def test_forward_without_acceptance_date_has_no_false_period_warning(
    admin_client, policy_factory, settings
):
    settings.FLOW_HANDOFF_ENABLED = True
    settings.FLOW_ZS_BASE_URL = "https://zs.example"
    today = timezone.localdate()
    policy = policy_factory(
        dfa_number="001-Ф",
        start_date=today - timedelta(days=400),
        end_date=today - timedelta(days=30),
    )
    source = {
        "schema_version": 1,
        "source": "zs",
        "revision": "original",
        "summary_id": 9,
        "request_id": 5,
        "dfa_number": "001-Ф",
        "client_name": policy.client.client_name,
        "client_inn": policy.client.client_inn,
        "insured_party": "lessee",
        "branch": policy.branch.branch_name,
        "selected_company": policy.insurer.insurer_name,
        "insurance_type": policy.insurance_type.name,
        "manager_name": "",
        "property_description": policy.property_description,
        "source_object_count": 1,
        "variant": None,
        "offers": [],
        "accepted_at": None,
    }
    review = open_review(admin_client, source)
    with patch(
        "apps.policies.flow_views.flow_client.fetch_snapshot", return_value=source
    ):
        page = admin_client.get(review)
        assert ENDED_BEFORE_ACCEPTANCE not in page.content.decode()
        assert (
            admin_client.post(
                review,
                {
                    "slot": 0,
                    "action": "link",
                    "policy_id": policy.pk,
                    "candidates": str(policy.pk),
                },
            ).status_code
            == 409
        )
        response = admin_client.post(
            review,
            {
                "slot": 0,
                "action": "link",
                "policy_id": policy.pk,
                "candidates": str(policy.pk),
                "link_review_token": page.context["link_review_token"],
            },
        )
    assert response.status_code == 302
    assert FlowPolicyLink.objects.filter(policy=policy).exists()


def test_forward_other_link_warning_and_stale_token(
    admin_client, policy_factory, settings
):
    settings.FLOW_HANDOFF_ENABLED = True
    settings.FLOW_ZS_BASE_URL = "https://zs.example"
    today = timezone.localdate()
    policy = policy_factory(
        dfa_number="001-Ф", start_date=today, end_date=today + timedelta(days=360)
    )
    elsewhere = _source(summary_id=55)
    _link(elsewhere, policy, slot=0)
    source = {
        "schema_version": 1,
        "source": "zs",
        "revision": "original",
        "summary_id": 8,
        "request_id": 5,
        "dfa_number": "001-Ф",
        "client_name": policy.client.client_name,
        "client_inn": policy.client.client_inn,
        "insured_party": "lessee",
        "branch": policy.branch.branch_name,
        "selected_company": policy.insurer.insurer_name,
        "insurance_type": policy.insurance_type.name,
        "manager_name": "",
        "property_description": policy.property_description,
        "source_object_count": 1,
        "variant": None,
        "offers": [],
        "accepted_at": timezone.now().isoformat(),
    }
    review = open_review(admin_client, source)
    with patch(
        "apps.policies.flow_views.flow_client.fetch_snapshot", return_value=source
    ):
        page = admin_client.get(review)
        assert OTHER_SUMMARY in page.content.decode()
        token = page.context["link_review_token"]
        policy.end_date = today + timedelta(days=10)
        policy.save(update_fields=["end_date"])
        stale = admin_client.post(
            review,
            {
                "slot": 0,
                "action": "link",
                "policy_id": policy.pk,
                "candidates": str(policy.pk),
                "acknowledge": "yes",
                "link_review_token": token,
            },
        )
    assert stale.status_code == 409
    assert FlowPolicyLink.objects.get().source_id == 55


def test_reverse_period_and_other_link_warnings(admin_client, policy_factory, settings):
    settings.FLOW_HANDOFF_ENABLED = True
    settings.FLOW_ZS_BASE_URL = "https://zs.example"
    today = timezone.localdate()
    policy = policy_factory(
        policy_number="HIST",
        dfa_number="12345-1",
        start_date=today - timedelta(days=400),
        end_date=today - timedelta(days=20),
    )
    other = _link(_source(summary_id=90), policy)
    snapshot = {
        "schema_version": 1,
        "source": "zs",
        "summary_id": 91,
        "request_id": 31,
        "revision": "r1",
        "dfa_number": policy.dfa_number,
        "client_name": policy.client.client_name,
        "client_inn": policy.client.client_inn,
        "selected_company": policy.insurer.insurer_name,
        "insurance_type": policy.insurance_type.name,
        "property_description": policy.property_description,
        "source_object_count": 1,
        "variant": None,
        "offers": [],
        "available_variants": [],
        "accepted_at": timezone.now().isoformat(),
        "lease_start_date": "2020-01-01",
        "lease_end_date": "2028-01-01",
        "branch": policy.branch.branch_name,
        "insured_party": "lessee",
        "manager_name": "",
    }
    url = reverse("policies:link-zs-confirm", args=[policy.pk, 91])
    with patch(
        "apps.policies.reverse_flow_views.flow_client.fetch_snapshot",
        return_value=snapshot,
    ):
        page = admin_client.get(url)
        body = page.content.decode()
        assert page.status_code == 200
        assert ENDED_BEFORE_ACCEPTANCE in body
        assert "Свод № 90" in body
        assert "Срок лизинга" in body
        assert "Не срок страхования" in body
        data = {
            "confirmation_token": page.context["confirmation_token"],
            "slot": "0",
            "confirm": "yes",
        }
        assert admin_client.post(url, data).status_code == 409
        data["acknowledge"] = "yes"
        policy.end_date = today - timedelta(days=5)
        policy.save(update_fields=["end_date"])
        assert admin_client.post(url, data).status_code == 409
        page = admin_client.get(url)
        data["confirmation_token"] = page.context["confirmation_token"]
        assert admin_client.post(url, data).status_code == 302
    assert FlowPolicyLink.objects.filter(policy=policy, source_id=91).exists()
    assert FlowPolicyLink.objects.filter(pk=other.pk).exists()


def test_reverse_unknown_acceptance_does_not_invent_period_warning(
    admin_client, policy_factory, settings
):
    settings.FLOW_HANDOFF_ENABLED = True
    settings.FLOW_ZS_BASE_URL = "https://zs.example"
    today = timezone.localdate()
    policy = policy_factory(
        dfa_number="555",
        start_date=today - timedelta(days=500),
        end_date=today - timedelta(days=10),
    )
    snapshot = {
        "schema_version": 1,
        "source": "zs",
        "summary_id": 92,
        "request_id": 1,
        "revision": "r",
        "dfa_number": "555",
        "client_name": policy.client.client_name,
        "client_inn": policy.client.client_inn,
        "selected_company": policy.insurer.insurer_name,
        "insurance_type": policy.insurance_type.name,
        "property_description": policy.property_description,
        "source_object_count": 1,
        "variant": None,
        "offers": [],
        "accepted_at": None,
        "branch": policy.branch.branch_name,
        "insured_party": "lessee",
        "manager_name": "",
    }
    url = reverse("policies:link-zs-confirm", args=[policy.pk, 92])
    with patch(
        "apps.policies.reverse_flow_views.flow_client.fetch_snapshot",
        return_value=snapshot,
    ):
        page = admin_client.get(url)
        assert ENDED_BEFORE_ACCEPTANCE not in page.content.decode()
        response = admin_client.post(
            url,
            {
                "confirmation_token": page.context["confirmation_token"],
                "slot": "0",
                "confirm": "yes",
            },
        )
    assert response.status_code == 302
    assert FlowPolicyLink.objects.filter(source_id=92, policy=policy).exists()
