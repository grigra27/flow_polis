"""Local Billy release binding. Caller holds the host's service and queue locks."""

import json
import os
import re
import stat
import tempfile
from pathlib import Path

import wire

C = wire.C
_ROOT = (0, 0)
_PENDING = ".binding-pending"
# enabled is the commit point. Reverse order preserves a recoverable prefix.
_FILES = ("release", "sha256", "review-enabled", "draft-enabled", "enabled")


def _require(ok):
    if not ok:
        raise RuntimeError("inconsistent Billy binding")


def _revision(value):
    _require(type(value) is str and re.fullmatch("[0-9a-f]{40}", value))
    return value


def _directory():
    s = C.lstat()
    _require(stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700)
    _require((s.st_uid, s.st_gid) == _ROOT)


def _private(name):
    s = (C / name).lstat()
    _require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1)
    _require((s.st_uid, s.st_gid) == _ROOT and stat.S_IMODE(s.st_mode) == 0o400)
    _require(0 < s.st_size <= 65536)
    return s


def _read(name):
    _private(name)
    return (C / name).read_bytes()


def _sync():
    fd = os.open(C, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace(name, data):
    fd, tmp = tempfile.mkstemp(dir=C, prefix=".binding-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(fd, 0o400)
            os.fsync(fd)
        os.replace(tmp, C / name)
        _sync()
    finally:
        Path(tmp).unlink(missing_ok=True)


def _policy(role):
    names = {
        "polis": ("draft-policy.json",),
        "ams": ("service-mail.json", "draft-access.json"),
    }
    _require(role in names)
    policies = []
    stamps = []
    for name in names[role]:
        s = _private(name)
        data = (C / name).read_bytes()
        policies.append(json.loads(data))
        stamps.append((s.st_ino, s.st_mtime_ns, wire.digest(data)))
    if role == "ams":
        _require(policies[0]["gmail"] == policies[1]["gmail"])
    return policies[0], stamps


def _manifest(data):
    entries = {}
    for line in data.decode("ascii").splitlines():
        digest, name = line.split(None, 1)
        path = Path(name)
        _require(path.parent in (C, wire.A) and str(path) == name)
        _require(path not in entries and wire.hex64(digest))
        _require(path not in (C / n for n in (*_FILES[2:], _PENDING, "sha256")))
        entries[path] = digest
    _require(C / "role" in entries and C / "release" in entries)
    line = f"{entries[C / 'release']}  {C / 'release'}\n".encode()
    _require(data.count(line) == 1)
    return line, entries


def _plan(old, new):
    """Reconstruct both legal states without storing policy data in the journal."""
    role = _read("role").decode("ascii")
    grant, stamps = _policy(role)
    actual = {name: _read(name) for name in _FILES}
    manifest = actual["sha256"]
    line, _ = _manifest(manifest)

    def state(revision):
        sha = revision.encode()
        return {
            "release": sha,
            "sha256": manifest.replace(line, wire.digest(sha).encode() + line[64:]),
            "review-enabled": sha,
            "draft-enabled": wire.fp([revision, grant]).encode(),
            "enabled": sha,
        }

    before, after = state(old), state(new)
    context = wire.fp([old, new, role, stamps, wire.digest(before["sha256"])])
    journal = f"{old} {new} {context}".encode()
    return actual, before, after, journal


def _verify():
    revision = _revision(_read("release").decode("ascii"))
    actual, expected, _, _ = _plan(revision, revision)
    _require(actual == expected)
    wire.check()
    import owner_drafts

    _require(
        wire.fp([revision, owner_drafts.policy()]).encode() == actual["draft-enabled"]
    )
    return revision


def current() -> str:
    """Read only. A pending transaction requires explicit recovery under locks."""
    _directory()
    _require(not os.path.lexists(C / _PENDING))
    return _verify()


def _finish(*, rollback=False):
    pending = _read(_PENDING)
    old, new, _ = pending.decode("ascii").split()
    _require(_revision(old) != _revision(new))
    actual, before, after, journal = _plan(old, new)
    _require(pending == journal)
    # No arbitrary combinations of valid old/new markers are repairable.
    changed = [name for name in _FILES if actual[name] != before[name]]
    _require(changed == list(_FILES[: len(changed)]))
    _require(all(actual[name] == after[name] for name in changed))
    committed = actual == after and not rollback
    if not committed and changed:
        # Only a crash immediately after writing release leaves wire.check()
        # unusable. In that case check all unaffected entries before restoring.
        if len(changed) == 1:
            _, entries = _manifest(actual["sha256"])
            for path, digest in entries.items():
                if path != C / "release":
                    _require(
                        not path.is_symlink()
                        and wire.digest(path.read_bytes()) == digest
                    )
        else:
            wire.check()
        for name in reversed(changed):
            _replace(name, before[name])
    revision = _verify()
    _require(revision == (new if committed else old))
    (C / _PENDING).unlink()
    _sync()
    return revision


def recover() -> str:
    """Keep a committed change, or roll back only our interrupted write prefix."""
    _directory()
    return _finish() if os.path.lexists(C / _PENDING) else current()


def switch(expected: str, target: str) -> str:
    """Compare and switch. A lost reply can be retried without rewriting files."""
    _revision(expected)
    _revision(target)
    revision = recover()
    if revision == target:
        return revision
    _require(revision == expected)
    actual, before, after, journal = _plan(expected, target)
    _require(actual == before)
    try:
        _replace(_PENDING, journal)
        for name in _FILES:
            _replace(name, after[name])
        result = _finish()
        _require(result == target)
        return result
    except BaseException:
        if os.path.lexists(C / _PENDING):
            _finish(rollback=True)
        raise
