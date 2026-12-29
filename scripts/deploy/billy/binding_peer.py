"""AMS. Only the broker accepts signed plans. Its configuration stays read-only."""

import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

OP = "flow-binding-v1"
REV = r"[0-9a-f]{40}"
QUEUE = Path("/var/lib/billy-gmail")


def checked_pair(plan, destination):
    if (
        set(plan) != {"op", "expected", "target", "gmail_sha256"}
        or plan["op"] != OP
        or plan["gmail_sha256"] != destination
        or not all(
            isinstance(plan[k], str) and re.fullmatch(REV, plan[k])
            for k in ("expected", "target")
        )
    ):
        raise ValueError("invalid binding plan")
    return plan["expected"] + "-" + plan["target"]


def handle(sock, plan):
    """Called only after mutual TLS and verification of the signed nonce."""
    import binding
    import owner_drafts
    import wire

    policy = owner_drafts.policy(active=False)
    pair = checked_pair(plan, wire.digest(policy["gmail"].encode()))
    # The socket worker has read-only access to /etc/flow-billy. No shell, no
    # key material and no caller-controlled paths or flags in this request.
    subprocess.run(
        ["/usr/bin/systemctl", "start", "flow-billy-binding@" + pair + ".service"],
        check=True,
        capture_output=True,
        timeout=32,
    )
    if binding.current() != plan["target"] or owner_drafts.policy() != policy:
        raise RuntimeError("binding verification")
    wire.send(sock, dict(end=True, release=plan["target"], op=OP))


def queue_clear(wire):
    # Delivery ignores the first ten seconds of a new receipt. Also check for
    # these files, or changing the approved release could strand a fresh PDF.
    status = json.loads(
        subprocess.check_output(
            ["/usr/bin/python3", "-IB", "/opt/billy-gmail/queue.py", "--status"],
            timeout=8,
        )
    )
    if (
        not status["owner_only"]
        or status["profile"] != "billy_service"
        or status["new_ready"]
    ):
        return False
    permit = json.loads(Path("/etc/billy-gmail/allow.json").read_bytes())
    previous = set(permit["previous"])
    for f in wire.V.glob("service-letter-*"):
        key = f.name.removeprefix("service-letter-")
        if (
            wire.hex64(key)
            and key not in previous
            and not (QUEUE / (key + ".claim")).is_file()
        ):
            return False
    return True


def apply(pair):
    if not re.fullmatch(REV + "-" + REV, pair) or os.geteuid() != 0:
        raise ValueError("binding pair")
    import binding
    import listen
    import wire

    if wire.cfg("role") != "ams":
        raise RuntimeError("role")
    expected, target = pair.split("-")
    with (wire.V / "service.lock").open("rb") as service, (QUEUE / "queue.lock").open(
        "rb"
    ) as delivery:
        for lock in (service, delivery):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        listen.idle()
        current = binding.recover()
        if current not in (expected, target):
            raise RuntimeError("stale source")
        if (current != target or expected == target) and not queue_clear(wire):
            raise RuntimeError("pending delivery")
        if binding.switch(expected, target) != target:
            raise RuntimeError("unexpected revision")


if __name__ == "__main__":
    sys.path.insert(0, "/opt/flow-billy")
    if not sys.flags.isolated or sys.flags.optimize:
        raise SystemExit(2)
    try:
        apply(sys.argv[1])
    except Exception as e:
        import traceback

        print(
            "Billy binding deferred:",
            type(e).__name__,
            " ".join(str(t.lineno) for t in traceback.extract_tb(e.__traceback__)),
        )
        raise SystemExit(1)
