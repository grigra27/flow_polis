"""Exercise the two ends without contacting the production workers."""

import json
from types import SimpleNamespace

import pytest

from scripts.deploy import controller
from scripts.deploy.billy import binding_peer as peer, reconcile as sync

OLD = "a" * 40
NEW = "b" * 40
IMAGE = "sha256:" + "c" * 64
DEST = "d" * 64


@pytest.fixture
def plan(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "safe_file", lambda path: None)
    monkeypatch.setattr(
        sync, "durable", lambda path, pair: path.write_text(json.dumps(pair))
    )
    return tmp_path / "transition"


@pytest.mark.parametrize(
    "field,value", [(0, IMAGE + "1"), (1, OLD), (2, "exited"), (3, "starting")]
)
def test_cluster_must_agree(field, value):
    rows = [[IMAGE, NEW, "running", "healthy"] for _ in sync.SERVICES]
    assert sync.running(rows) == (IMAGE, NEW)
    rows[1][field] = value
    with pytest.raises(RuntimeError):
        sync.running(rows)


def test_actual_controller_image_and_receipt_required(plan, tmp_path):
    d = tmp_path / "11-1"
    d.mkdir()
    state = d / "state.json"
    state.write_text(
        json.dumps(dict(status="activating", new_image_id=IMAGE, activated=True))
    )
    with pytest.raises(RuntimeError):
        sync.attest(IMAGE, NEW, tmp_path)
    state.write_text(
        json.dumps(dict(status="verified", new_image_id=IMAGE, activated=True))
    )
    (d / "upload.json").write_text(json.dumps(dict(run_id=d.name, revision=NEW)))
    assert sync.attest(IMAGE, NEW, tmp_path) == d.name
    with pytest.raises(RuntimeError):
        sync.attest(IMAGE, OLD, tmp_path)
    state.write_text(json.dumps(dict(status="rolled_back")))
    (d / "snapshot.json").write_text(
        json.dumps(dict(images=dict.fromkeys(sync.SERVICES, IMAGE)))
    )
    assert sync.attest(IMAGE, OLD, tmp_path) == d.name


@pytest.fixture
def pair(monkeypatch):
    p = SimpleNamespace(local=OLD, ams=OLD, lost=False, fail=False)

    def remote(old, new):
        assert p.ams in (old, new)
        p.ams = new
        if p.lost:
            p.lost = False
            raise TimeoutError()

    def change(old, new):
        assert p.ams == new and p.local == old
        if p.fail:
            raise RuntimeError("write")
        p.local = new
        return new

    def health(target):
        assert p.ams == target

    p.switch = change
    p.current = p.recover = lambda: p.local
    monkeypatch.setattr(sync, "remote", remote)
    monkeypatch.setattr(sync, "health", health)
    return p


@pytest.mark.parametrize("target", [NEW, OLD, "e" * 40])
def test_lost_confirmation_then_retry_rollback_or_next_release(pair, plan, target):
    pair.lost = True
    with pytest.raises(TimeoutError):
        sync.align(pair, OLD, NEW, plan)
    assert pair.ams == NEW and pair.local == OLD and plan.exists()
    sync.align(pair, pair.local, target, plan)
    assert pair.ams == pair.local == target and not plan.exists()


def test_restore_peer_if_local_switch_failed(pair, plan):
    pair.fail = True
    with pytest.raises(RuntimeError):
        sync.align(pair, OLD, NEW, plan)
    assert pair.local == pair.ams == OLD and plan.exists()
    pair.fail = False
    sync.align(pair, OLD, NEW, plan)
    sync.align(pair, NEW, OLD, plan)
    assert pair.local == pair.ams == OLD and not plan.exists()


def test_mismatched_transaction_rejected(pair, plan):
    plan.write_text(json.dumps([NEW, "f" * 40]))
    with pytest.raises(RuntimeError):
        sync.align(pair, OLD, NEW, plan)
    assert pair.ams == pair.local == OLD and plan.exists()


def test_only_fixed_operation_same_grant_and_valid_revisions():
    data = dict(op=peer.OP, expected=OLD, target=NEW, gmail_sha256=DEST)
    assert peer.checked_pair(data, DEST) == OLD + "-" + NEW
    for diff in (
        dict(op="send"),
        dict(extra="x"),
        dict(expected=OLD + "-"),
        dict(target=None),
        dict(gmail_sha256="f" * 64),
    ):
        with pytest.raises(ValueError):
            peer.checked_pair(dict(data, **diff), DEST)


@pytest.mark.parametrize(
    "op,status", [("activate", "verified"), ("rollback", "rolled_back")]
)
def test_hook_has_no_user_arguments_and_does_not_roll_back_flow(
    monkeypatch, op, status, capsys
):
    called = []
    monkeypatch.setattr(controller.Path, "is_file", lambda p: True)
    monkeypatch.setattr(
        controller.subprocess, "run", lambda cmd, **kw: called.append(cmd)
    )
    reply = dict(status=status, ok=True)
    controller.sync_billy("health", reply)
    controller.sync_billy("activate", dict(status="activating"))
    assert called == []
    controller.sync_billy(op, reply)
    assert reply["billy_sync"] == "checked"
    assert called == [["/usr/bin/systemctl", "start", "flow-billy-sync.service"]]

    def fail(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(controller.subprocess, "run", fail)
    controller.sync_billy(op, reply)
    assert reply == dict(status=status, ok=True, billy_sync="pending")
    assert "::warning::" in capsys.readouterr().err


def test_controller_reader_finishes_before_sync(monkeypatch, tmp_path):
    path = tmp_path / "lock"
    path.touch()
    monkeypatch.setattr(sync, "LOCK", path)
    monkeypatch.setattr(sync, "safe_file", lambda p: None)
    attempts = []

    def acquire(lock, flags):
        attempts.append(flags)
        if len(attempts) == 1:
            raise BlockingIOError()

    monkeypatch.setattr(sync.fcntl, "flock", acquire)
    monkeypatch.setattr(sync.time, "sleep", lambda seconds: None)
    with sync.deploy_lock() as lock:
        assert len(attempts) == 2
    assert lock.closed


def test_busy_deployment_still_defers(monkeypatch, tmp_path):
    path = tmp_path / "lock"
    path.touch()
    monkeypatch.setattr(sync, "LOCK", path)
    monkeypatch.setattr(sync, "safe_file", lambda p: None)

    def busy(lock, flags):
        raise BlockingIOError()

    monkeypatch.setattr(sync.fcntl, "flock", busy)
    monkeypatch.setattr(sync, "time", SimpleNamespace(monotonic=iter([1, 22]).__next__))
    with pytest.raises(BlockingIOError):
        sync.deploy_lock()
