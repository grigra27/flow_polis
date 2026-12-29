"""POLIS. Follow only a verified release or an actual controller rollback.

No program or destination is supplied by the application or by CI. This
service has no scheduled slot and never prepares, reviews or sends mail.
"""

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

SERVICES = ("web", "celery_worker", "celery_beat")
RELEASES = Path("/var/lib/onlinepolis-deploy/releases")
LOCK = Path("/root/.local/state/onlinepolis-deploy.lock")
SHA = r"[0-9a-f]{40}"


def safe_file(path):
    st = path.lstat()
    if not (
        stat.S_ISREG(st.st_mode)
        and st.st_uid == 0
        and st.st_nlink == 1
        and not st.st_mode & 0o022
    ):
        raise RuntimeError("unsafe deploy state")


def read_json(path):
    safe_file(path)
    return json.loads(path.read_bytes())


def images():
    fmt = '{{.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}na{{end}}'
    rows = subprocess.check_output(
        [
            "/usr/bin/docker",
            "inspect",
            "-f",
            fmt,
            *("insurance_broker_" + n for n in SERVICES),
        ],
        timeout=10,
        stderr=subprocess.DEVNULL,
        text=True,
    ).splitlines()
    if len(rows) != len(SERVICES):
        raise RuntimeError("missing service")
    return [r.split() for r in rows]


def running(rows):
    if len(rows) != len(SERVICES) or len({tuple(x[:2]) for x in rows}) != 1:
        raise RuntimeError("mixed deploy")
    for image, rev, state, health in rows:
        if not (
            re.fullmatch(SHA, rev)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", image)
            and state == "running"
            and health in ("healthy", "na")
        ):
            raise RuntimeError("unhealthy deployment")
    return image, rev


def attest(image, revision, releases=RELEASES):
    """Bind the immutable image, not a tag or the most recent upload."""
    for d in sorted(releases.iterdir(), reverse=True):
        if not re.fullmatch(r"[1-9][0-9]*-[1-9][0-9]*", d.name) or d.is_symlink():
            continue
        if not (d / "state.json").is_file():
            continue
        state = read_json(d / "state.json")
        if (
            state.get("status") == "verified"
            and state.get("new_image_id") == image
            and state.get("activated") is True
        ):
            upload = read_json(d / "upload.json")
            if upload["run_id"] == d.name and upload["revision"] == revision:
                return d.name
        if state.get("status") == "rolled_back":
            previous = read_json(d / "snapshot.json")["images"]
            if all(previous.get(service) == image for service in SERVICES):
                return d.name
    raise RuntimeError("no verified controller receipt")


def deploy_lock():
    safe_file(LOCK)
    lock = LOCK.open("rb")
    try:
        # A simultaneous controller status check can win the lock just
        # after activation. Let short reads finish before deferring the sync.
        deadline = time.monotonic() + 20
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
    except BaseException:
        lock.close()
        raise


def remote(old, new):
    import runner
    import owner_drafts

    plan = dict(
        op="flow-binding-v1",
        expected=old,
        target=new,
        gmail_sha256=owner_drafts.policy()["gmail_sha256"],
    )
    with runner.channel(plan) as (_, _, response):
        if response != dict(end=True, op=plan["op"], release=new):
            raise RuntimeError("missing confirmation")


def health(target):
    import runner

    with runner.channel(dict(op="health")) as (_, _, info):
        if not (
            info["end"]
            and info["idle"]
            and info["release"] == target
            and abs(time.time() - info["clock"]) < 5
        ):
            raise RuntimeError("peer not ready")


def durable(path, data):
    import wire

    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    wire.put(tmp, data)
    tmp.replace(path)
    sync_dir(path.parent)


def sync_dir(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def align(binding, local, target, plan):
    # Durable intent precedes the first network request. A lost acknowledgement
    # is resolved by an idempotent comparison, never by assuming it failed.
    if plan.exists():
        pair = read_json(plan)
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or local not in pair
            or not all(re.fullmatch(SHA, v) for v in pair)
        ):
            raise RuntimeError("unexpected pending change")
        if local != pair[0] or target != pair[1]:
            # Interrupted change followed by rollback or a different release.
            other = pair[1] if pair[0] == local else pair[0]
            remote(other, local)
            health(local)
            plan.unlink()
            sync_dir(plan.parent)
    if local != target:
        if not plan.exists():
            durable(plan, [local, target])
        remote(local, target)
        try:
            if binding.switch(local, target) != target:
                raise RuntimeError("local switch")
        except Exception:
            if binding.recover() == local:
                remote(target, local)
            raise
    health(target)
    if binding.current() != target:
        raise RuntimeError("local drift")
    plan.unlink(missing_ok=True)
    sync_dir(plan.parent)


def main():
    import wire
    import binding

    if wire.cfg("role") != "polis" or os.geteuid() != 0:
        raise RuntimeError("role")
    with wire.lock(wire.V / "queue.lock"):
        local = binding.recover()
        plan = wire.V / "binding-transition"
        stamp = wire.V / "binding-checked"
        with deploy_lock():
            image, target = running(images())
            if (
                local == target
                and not plan.exists()
                and stamp.is_file()
                and read_json(stamp) == [image, target]
            ):
                return
            run = attest(image, target)
        # Existing checks take the same deployment lock in their own processes.
        # Only read the selector, never call runner.cycle or reserve a message.
        import flow

        flow.rev = target
        wire.authorize(wire.slot())
        flow.check_flow()
        before = flow.ledger()
        selected = json.loads(flow.flow_op("list"))
        if (
            not isinstance(selected, list)
            or len({p["rule"]["parent"] for p in selected}) != len(selected)
            or any(type(p["late"]) is not bool for p in selected)
            or before != flow.ledger()
        ):
            raise RuntimeError("selector check")
        with deploy_lock():
            if running(images()) != (image, target) or attest(image, target) != run:
                raise RuntimeError("deployment changed")
            if local == target and not plan.exists():
                # Also exercise the complete peer contract at first installation.
                remote(local, target)
            align(binding, local, target, plan)
            durable(stamp, [image, target])
            print("Billy verified", run, local[:12], target[:12])


if __name__ == "__main__":
    sys.path.insert(0, "/opt/flow-billy")
    if not sys.flags.isolated or sys.flags.optimize:
        raise SystemExit(2)
    try:
        main()
    except Exception as e:
        import traceback

        print(
            "Billy sync deferred:",
            type(e).__name__,
            " ".join(str(t.lineno) for t in traceback.extract_tb(e.__traceback__)),
        )
        raise SystemExit(1)
