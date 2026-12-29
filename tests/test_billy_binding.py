"""No Django, network, mail, host paths or privileged user required."""

import hashlib
import importlib.util
import json
import re
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

OLD, NEW = "a" * 40, "b" * 40
MODULE = Path(__file__).resolve().parents[1] / "scripts/deploy/billy/binding.py"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fp(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def write(path, data):
    path.unlink(missing_ok=True)
    path.write_bytes(data)
    path.chmod(0o400)


def snapshot(folder):
    return {
        p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
        for p in folder.iterdir()
    }


@pytest.fixture(params=["polis", "ams"])
def binding(request, tmp_path, monkeypatch):
    role = request.param
    c = tmp_path / "etc"
    c.mkdir(mode=0o700)
    grant = {"gmail_sha256": "c" * 64, "exclude": []}
    policy = c / "draft-policy.json"
    if role == "ams":
        policy = c / "service-mail.json"
        grant = {"gmail": "synthetic@example.invalid", "profile": "billy_service"}
        write(c / "draft-access.json", json.dumps({"gmail": grant["gmail"]}).encode())
    write(policy, json.dumps(grant).encode())
    write(c / "role", role.encode())
    for name in ("release", "enabled", "review-enabled"):
        write(c / name, OLD.encode())
    write(c / "draft-enabled", fp([OLD, grant]).encode())
    write(c / "fixed", b"unchanged")
    files = [c / name for name in ("role", "release", "fixed")]
    write(
        c / "sha256",
        b"".join(f"{digest(p.read_bytes())}  {p}\n".encode() for p in files),
    )

    def check():
        for line in (c / "sha256").read_text().splitlines():
            checksum, name = line.split(None, 1)
            assert digest(Path(name).read_bytes()) == checksum

    def owner_policy():
        data = json.loads(policy.read_bytes())
        assert (
            fp([(c / "release").read_text(), data]) == (c / "draft-enabled").read_text()
        )
        return data

    wire = SimpleNamespace(
        C=c,
        A=tmp_path / "opt",
        fp=fp,
        digest=digest,
        check=check,
        hex64=lambda s: bool(re.fullmatch("[a-f0-9]{64}", s)),
    )
    monkeypatch.setitem(sys.modules, "wire", wire)
    monkeypatch.setitem(
        sys.modules, "owner_drafts", SimpleNamespace(policy=owner_policy)
    )
    spec = importlib.util.spec_from_file_location("binding", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._ROOT = (c.stat().st_uid, c.stat().st_gid)
    return module


def test_switch_retry_and_reverse(binding):
    b = binding
    before = snapshot(b.C)
    assert b.current() == OLD
    assert b.switch(OLD, NEW) == b.current() == NEW
    after = snapshot(b.C)
    assert {name for name in before if before[name] != after[name]} == set(b._FILES)
    assert after["sha256"][2] == before["sha256"][2].replace(
        digest(OLD.encode()).encode(), digest(NEW.encode()).encode()
    )
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o400 for p in b.C.iterdir())
    assert b.switch(OLD, NEW) == b.recover() == NEW
    assert snapshot(b.C) == after
    assert b.switch(NEW, OLD) == OLD
    assert all(
        (b.C / name).read_bytes() == data for name, (_, _, data) in before.items()
    )


@pytest.mark.parametrize("bad", ["", "b" * 39, "B" * 40, OLD + "\n", "x" * 40, None])
def test_invalid_revisions(binding, bad):
    before = snapshot(binding.C)
    for args in ((bad, OLD), (OLD, bad), ("c" * 40, NEW)):
        with pytest.raises(RuntimeError):
            binding.switch(*args)
    assert snapshot(binding.C) == before


@pytest.mark.parametrize(
    "fault",
    ["mode", "link", "hardlink", "checksum", "duplicate", "marker", "draft", "journal"],
)
def test_refuse_drift(binding, fault):
    b, c = binding, binding.C
    p = c / "review-enabled"
    if fault == "mode":
        p.chmod(0o600)
    elif fault in ("link", "hardlink"):
        p.unlink()
        if fault == "link":
            p.symlink_to(c / "enabled")
        else:
            p.hardlink_to(c / "enabled")
    elif fault == "checksum":
        write(c / "fixed", b"changed")
    elif fault == "duplicate":
        write(c / "sha256", (c / "sha256").read_bytes() * 2)
    elif fault == "marker":
        write(p, NEW.encode())
    elif fault == "draft":
        write(c / "draft-enabled", b"0" * 64)
    else:
        write(c / b._PENDING, f"{OLD} {NEW} {'0' * 64}".encode())
    before = snapshot(c)
    with pytest.raises((RuntimeError, AssertionError)):
        b.switch(OLD, NEW)
    assert snapshot(c) == before


@pytest.mark.parametrize("step", range(6))
def test_write_failure_rolls_back(binding, monkeypatch, step):
    b = binding
    replace = b._replace
    writes = []

    def fail_once(name, data):
        replace(name, data)
        writes.append(name)
        if len(writes) == step + 1:
            raise OSError("interrupted")

    monkeypatch.setattr(b, "_replace", fail_once)
    with pytest.raises(OSError, match="interrupted"):
        b.switch(OLD, NEW)
    assert writes[: step + 1] == [b._PENDING, *b._FILES][: step + 1]
    assert b.current() == OLD


def interrupt(b, count):
    # Install an on-disk prefix as left by abrupt process death, without finally.
    _, _, after, journal = b._plan(OLD, NEW)
    write(b.C / b._PENDING, journal)
    for name in b._FILES[:count]:
        write(b.C / name, after[name])


@pytest.mark.parametrize("count", range(6))
def test_crash_recovery(binding, count):
    b = binding
    interrupt(b, count)
    with pytest.raises(RuntimeError):
        b.current()
    before = snapshot(b.C)
    assert b.recover() == (NEW if count == 5 else OLD)
    if count == 5:
        del before[b._PENDING]
        assert snapshot(b.C) == before
    assert b.switch(OLD, NEW) == b.current() == NEW


@pytest.mark.parametrize("fault", ["prefix", "foreign", "policy", "manifest"])
def test_never_repair_unknown_state(binding, fault):
    b, c = binding, binding.C
    interrupt(b, 2)
    if fault == "prefix":
        write(c / "enabled", NEW.encode())
    elif fault == "foreign":
        write(c / "release", b"c" * 40)
    elif fault == "policy":
        policy = next(
            p
            for p in c.iterdir()
            if p.name in ("draft-policy.json", "service-mail.json")
        )
        write(policy, policy.read_bytes() + b" ")
    else:
        write(c / "sha256", (c / "sha256").read_bytes().replace(b"fixed", b"other"))
    before = snapshot(c)
    with pytest.raises(RuntimeError):
        b.recover()
    assert snapshot(c) == before


@pytest.mark.parametrize("count", [1, 2, 5])
def test_refuse_recovery_if_code_changed(binding, count):
    b = binding
    interrupt(b, count)
    write(b.C / "fixed", b"unexpected")
    before = snapshot(b.C)
    with pytest.raises((RuntimeError, AssertionError)):
        b.recover()
    assert snapshot(b.C) == before


def test_abort_after_failed_owner_check(binding, monkeypatch):
    b = binding
    owner = sys.modules["owner_drafts"]
    policy = owner.policy

    def reject_new():
        if (b.C / "release").read_text() == NEW:
            raise RuntimeError("policy validation")
        return policy()

    monkeypatch.setattr(owner, "policy", reject_new)
    with pytest.raises(RuntimeError, match="policy validation"):
        b.switch(OLD, NEW)
    assert b.current() == OLD
