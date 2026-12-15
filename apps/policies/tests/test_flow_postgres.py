"""Блокировки отвязки и привязки на PostgreSQL.

SQLite эти проверки не выполняет. Набор включается переменной
FLOW_POSTGRES_TESTS=1 и настройками config.postgres_test_settings.
"""
import os
import threading
from datetime import timedelta

import pytest
from django.db import close_old_connections, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

if os.environ.get("FLOW_POSTGRES_TESTS") == "1":
    pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]
else:
    pytestmark = pytest.mark.skip(
        reason="Проверка блокировок запускается на PostgreSQL с FLOW_POSTGRES_TESTS=1"
    )

from apps.policies.models import (  # noqa: E402
    FlowPolicyLink,
    FlowPolicySource,
    FlowPolicyUnlinkEvent,
    PaymentSchedule,
    Policy,
)
from apps.policies.services.flow_client import FlowError  # noqa: E402
from apps.policies.services.flow_import import save_linked_policy  # noqa: E402
from apps.policies.services.flow_link_warnings import assess  # noqa: E402
from apps.policies.services.flow_unlink import (  # noqa: E402
    UnlinkConflict,
    unlink_policy_from_summary,
)


def _snapshot(policy, summary_id):
    return {
        "summary_id": summary_id,
        "revision": "rev-pg",
        "dfa_number": policy.dfa_number,
        "source_object_count": 1,
        "offers": [],
        "variant": None,
        "accepted_at": None,
    }


def _source(summary_id, **kwargs):
    defaults = {"mode": "common", "total": 1, "groups": []}
    defaults.update(kwargs)
    return FlowPolicySource.objects.create(summary_id=summary_id, **defaults)


def _link(source, policy, user=None):
    return FlowPolicyLink.objects.create(
        source=source,
        slot=0,
        policy=policy,
        revision="rev-pg",
        created_by=user,
        created_from_summary=False,
    )


def _run(target):
    box = {}

    def wrapped():
        close_old_connections()
        try:
            box["value"] = target()
        except Exception as exc:  # noqa: BLE001 — поток возвращает исходное исключение
            box["error"] = exc
        finally:
            close_old_connections()

    thread = threading.Thread(target=wrapped, daemon=True)
    thread.start()
    thread.join(30)
    assert not thread.is_alive()
    return box


def test_postgres_unlink_locks_only_the_link_row(
    admin_user, policy_factory, payment_schedule_factory
):
    assert connection.vendor == "postgresql"
    with_author = policy_factory(policy_number="PG-AUTHOR", dfa_number="PG-1")
    without_author = policy_factory(
        policy_number="PG-EMPTY",
        dfa_number="PG-2",
        insurer=with_author.insurer,
        branch=with_author.branch,
        insurance_type=with_author.insurance_type,
        client=with_author.client,
    )
    payment_schedule_factory(policy=with_author, amount="1500.00", kv_rub="150.00")
    payment_schedule_factory(policy=without_author, amount="800.00", kv_rub="80.00")
    before = {
        policy.pk: (
            Policy.objects.values().get(pk=policy.pk),
            list(PaymentSchedule.objects.filter(policy=policy).values()),
        )
        for policy in (with_author, without_author)
    }
    other = policy_factory(
        policy_number="PG-KEEP",
        dfa_number="PG-3",
        insurer=with_author.insurer,
        branch=with_author.branch,
        insurance_type=with_author.insurance_type,
        client=with_author.client,
    )
    groups = [
        {
            "first_slot": 1,
            "last_slot": 1,
            "dfa": "PG-1",
            "revision": "rev-pg",
            "version": "old",
            "template_policy_id": with_author.pk,
            "template_policy_number": with_author.policy_number,
            "template": {"payments": [{"amount": "1"}]},
        },
        {
            "first_slot": 2,
            "last_slot": 2,
            "dfa": "PG-3",
            "revision": "rev-pg",
            "version": "keep",
            "template_policy_id": other.pk,
            "template_policy_number": other.policy_number,
            "template": {"payments": [{"amount": "2"}]},
        },
    ]
    authored = _source(701, mode="separate", total=2, groups=groups)
    anonymous = _source(702)
    authored_link = _link(authored, with_author, admin_user)
    anonymous_link = _link(anonymous, without_author, None)
    _link(_source(703, mode="separate", total=2), other)
    with CaptureQueriesContext(connection) as queries:
        unlink_policy_from_summary(
            policy_id=with_author.pk,
            link_id=authored_link.pk,
            user=admin_user,
            reason="проверка PostgreSQL",
        )
    locked = [
        query["sql"]
        for query in queries.captured_queries
        if "FOR UPDATE" in query["sql"] and "flowpolicylink" in query["sql"]
    ]
    assert locked
    assert all(
        "OF" in sql and "auth_user" not in sql.split("FOR UPDATE", 1)[1]
        for sql in locked
    )
    unlink_policy_from_summary(
        policy_id=without_author.pk,
        link_id=anonymous_link.pk,
        user=admin_user,
        reason="связь без автора",
    )
    for policy in (with_author, without_author):
        assert Policy.objects.values().get(pk=policy.pk) == before[policy.pk][0]
        assert (
            list(PaymentSchedule.objects.filter(policy=policy).values())
            == before[policy.pk][1]
        )
    assert not FlowPolicyLink.objects.filter(
        pk__in=[authored_link.pk, anonymous_link.pk]
    ).exists()
    assert FlowPolicyUnlinkEvent.objects.count() == 2
    assert FlowPolicySource.objects.filter(pk=702).exists() is False
    authored.refresh_from_db()
    assert "template" not in authored.groups[0]
    assert authored.groups[0]["version"] != "old"
    assert authored.groups[0]["dfa"] == "PG-1"
    assert authored.groups[1]["template_policy_id"] == other.pk
    assert authored.groups[1]["version"] == "keep"
    assert FlowPolicyLink.objects.get().policy_id == other.pk


def test_concurrent_links_recheck_the_review_mark(admin_user, policy_factory):
    policy = policy_factory(policy_number="PG-RACE", dfa_number="PG-R")
    mark = assess(policy, _snapshot(policy, 801)).mark
    barrier = threading.Barrier(2)
    done = []
    failed = []

    def link(summary_id):
        close_old_connections()
        try:
            barrier.wait(10)
            save_linked_policy(
                _snapshot(policy, summary_id),
                0,
                admin_user,
                existing_policy=policy,
                dfa_number=policy.dfa_number,
                review_mark=mark,
            )
            done.append(summary_id)
        except FlowError:
            failed.append(summary_id)
        finally:
            close_old_connections()

    threads = [
        threading.Thread(target=link, args=(summary,), daemon=True)
        for summary in (801, 802)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    assert len(done) == 1 and len(failed) == 1
    assert FlowPolicyLink.objects.count() == 1
    policy.refresh_from_db()
    assert policy.dfa_number == "PG-R"


def test_policy_change_under_lock_invalidates_the_mark(admin_user, policy_factory):
    policy = policy_factory(policy_number="PG-EDIT", dfa_number="PG-E")
    mark = assess(policy, _snapshot(policy, 810)).mark
    started = threading.Event()
    release = threading.Event()

    def change():
        close_old_connections()
        try:
            from django.db import transaction

            with transaction.atomic():
                Policy.objects.select_for_update().get(pk=policy.pk)
                started.set()
                assert release.wait(10)
                Policy.objects.filter(pk=policy.pk).update(
                    termination_date=timezone.localdate() - timedelta(days=1)
                )
        finally:
            close_old_connections()

    changer = threading.Thread(target=change, daemon=True)
    changer.start()
    assert started.wait(10)
    result = {}

    def link():
        close_old_connections()
        try:
            save_linked_policy(
                _snapshot(policy, 810),
                0,
                admin_user,
                existing_policy=policy,
                dfa_number=policy.dfa_number,
                review_mark=mark,
            )
            result["saved"] = True
        except FlowError:
            result["stale"] = True
        finally:
            close_old_connections()

    linker = threading.Thread(target=link, daemon=True)
    linker.start()
    release.set()
    changer.join(30)
    linker.join(30)
    assert not changer.is_alive() and not linker.is_alive()
    assert result.get("stale") is True
    assert not FlowPolicyLink.objects.exists()


def test_concurrent_unlink_and_second_link_finish_without_deadlock(
    admin_user, policy_factory
):
    policy = policy_factory(policy_number="PG-BOTH", dfa_number="PG-B")
    existing = _link(_source(820), policy, admin_user)
    mark = assess(policy, _snapshot(policy, 821)).mark
    barrier = threading.Barrier(2)
    outcome = []

    def unlink():
        close_old_connections()
        try:
            barrier.wait(10)
            unlink_policy_from_summary(
                policy_id=policy.pk,
                link_id=existing.pk,
                user=admin_user,
                reason="параллельная отвязка",
            )
            outcome.append("unlinked")
        except UnlinkConflict:
            outcome.append("unlink-conflict")
        finally:
            close_old_connections()

    def link():
        close_old_connections()
        try:
            barrier.wait(10)
            save_linked_policy(
                _snapshot(policy, 821),
                0,
                admin_user,
                existing_policy=policy,
                dfa_number=policy.dfa_number,
                review_mark=mark,
            )
            outcome.append("linked")
        except FlowError:
            outcome.append("link-stale")
        finally:
            close_old_connections()

    threads = [
        threading.Thread(target=unlink, daemon=True),
        threading.Thread(target=link, daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    assert sorted(item for item in outcome if item.startswith("unlink")) == ["unlinked"]
    assert any(item in outcome for item in ("linked", "link-stale"))
    policy.refresh_from_db()
    assert policy.policy_number == "PG-BOTH"
    assert not FlowPolicyLink.objects.filter(pk=existing.pk).exists()
    assert FlowPolicyUnlinkEvent.objects.filter(link_id=existing.pk).count() == 1


def test_two_unlinks_of_one_link_remove_it_once(admin_user, policy_factory):
    policy = policy_factory(policy_number="PG-ONCE", dfa_number="PG-O")
    link = _link(_source(830), policy, None)
    barrier = threading.Barrier(2)
    outcome = []

    def unlink():
        close_old_connections()
        try:
            barrier.wait(10)
            unlink_policy_from_summary(
                policy_id=policy.pk,
                link_id=link.pk,
                user=admin_user,
                reason="повтор двух сотрудников",
            )
            outcome.append("ok")
        except UnlinkConflict:
            outcome.append("conflict")
        finally:
            close_old_connections()

    threads = [threading.Thread(target=unlink, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    assert sorted(outcome) == ["conflict", "ok"]
    assert not FlowPolicyLink.objects.exists()
    assert FlowPolicyUnlinkEvent.objects.count() == 1


def test_postgres_settlement_waits_for_link_transaction(
    policy_factory, admin_user, monkeypatch, settings
):
    from django.test import Client
    from apps.policies.services import flow_client

    assert connection.vendor == "postgresql"
    settings.FLOW_SERVICE_TOKEN = "pg-test-service"
    policy = policy_factory()
    summary = dict(
        _snapshot(policy, 802),
        schema_version=2,
        property_kind="ordinary",
        property_kind_version=0,
    )
    started, resume, received = threading.Event(), threading.Event(), threading.Event()
    box = {}

    def reserve(snapshot, operation):
        box["operation"] = operation
        started.set()
        assert resume.wait(10)

    def write():
        box["link"] = _run(
            lambda: save_linked_policy(summary, 0, admin_user, existing_policy=policy)
        )

    def settle():
        box["result"] = _run(
            lambda: Client()
            .post(
                f"/internal/flow/v1/link-operations/{box['operation']}/settle/",
                headers={"authorization": "Bearer pg-test-service"},
            )
            .json()
        )
        received.set()

    monkeypatch.setattr(flow_client, "reserve_link", reserve)
    monkeypatch.setattr(flow_client, "finish_link", lambda _: None)
    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    assert started.wait(10)
    reader = threading.Thread(target=settle, daemon=True)
    reader.start()
    try:
        assert not received.wait(
            0.25
        ), "Сверка не должна принять незавершённую запись за отказ"
    finally:
        resume.set()
        writer.join(15)
        reader.join(15)
    assert not writer.is_alive() and not reader.is_alive()
    assert box["link"]["value"] == (policy, True)
    assert box["result"]["value"] == {"state": "committed"}


def test_property_kind_migration_preserves_history(
    policy_factory, payment_schedule_factory, admin_user
):
    from django.db.migrations.executor import MigrationExecutor

    policy = policy_factory(dfa_number="QA-5 Изъятое", info3="Архив")
    payment_schedule_factory(policy=policy, amount="1500.00", kv_rub="150.00")
    link = _link(_source(804), policy, admin_user)
    policy_fields = (
        "dfa_number",
        "client_id",
        "policyholder_id",
        "insurance_type_id",
        "franchise",
    )
    payment = policy.payment_schedule.values().get()
    terms = Policy.objects.filter(pk=policy.pk).values(*policy_fields).get()
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("policies", "0027_flow_policy_unlink")])
    finally:
        MigrationExecutor(connection).migrate(latest)
    current = Policy.objects.filter(pk=policy.pk)
    assert current.values(*policy_fields).get() == terms
    assert current.get().property_kind == "unknown"
    assert policy.payment_schedule.values().get() == payment
    assert FlowPolicyLink.objects.get(pk=link.pk).property_kind == ""
    new_policy = policy_factory(
        client=policy.client,
        branch=policy.branch,
        insurer=policy.insurer,
        insurance_type=policy.insurance_type,
    )
    assert new_policy.property_kind == "ordinary"
