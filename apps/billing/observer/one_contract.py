"""Shared, closed one-reply contract. Only root can replace the mounted approval."""
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

CALLBACK = "/digital-employees/billy/one-reply/callback/"
SCOPES = "mail.read mail.attachments.read"
SHARED = {
    "flow",
    "assistant",
    "client",
    "folder",
    "source",
    "parent",
    "revision",
    "since",
    "until",
}
HEX = re.compile("[0-9a-f]{64}")


class Closed(Exception):
    pass


def need(ok):
    if not ok:
        raise Closed("one_reply_closed")


def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def fingerprint(value):
    return sha(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )


def strict(raw):
    def unique(pairs):
        d = dict(pairs)
        need(len(d) == len(pairs))
        return d

    return json.loads(raw, object_pairs_hook=unique)


def hostname(origin):
    need(type(origin) is str and origin.startswith("https://"))
    name = origin[8:]
    parts = name.split(".")
    need(
        len(name) <= 253 and len(parts) >= 3 and re.fullmatch("[a-z]{2,63}", parts[-1])
    )
    need(all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", v) for v in parts))
    return name


def active(rule):
    need(set(rule) == SHARED and rule["folder"] == "INBOX")
    flow, assistant = (hostname(rule[k]) for k in ("flow", "assistant"))
    need(flow != assistant and flow.split(".")[1:] == assistant.split(".")[1:])
    need(all(type(rule[k]) is int for k in ("since", "until")))
    need(rule["since"] <= time.time() < rule["until"] <= rule["since"] + 3600)
    need(all(HEX.fullmatch(rule[k]) for k in ("parent", "source", "revision")))
    need(re.fullmatch("[A-Za-z0-9_-]{32}", rule["client"]))


def approved(path):
    p = Path(path)
    need(p.is_absolute() and p.resolve(strict=True) == p)
    for parent in p.parents:
        st = parent.stat()
        need(st.st_uid == 0 and not st.st_mode & 0o022)
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        st = os.fstat(fd)
        need(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1)
        need(stat.S_IMODE(st.st_mode) in (0o400, 0o440) and 0 < st.st_size <= 4096)
        q = strict(src.read(4097))
        need(os.path.samestat(st, p.lstat()))
    active(q["rule"])
    return q


def check_state(rule, state):
    need(type(state) is str and re.fullmatch("[0-9a-f]{64}\\.[A-Za-z0-9_-]{43}", state))
    need(state[:64] == fingerprint([rule, state[65:]]))
