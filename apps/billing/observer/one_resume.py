"""A second personal action is possible only before any callback for this case.

The additional permit lives inside the same root-provisioned, read-only file as
the new grant. It is not a browser field. The issuer separately reconciles AMS.
"""

import json
import re
import time

from .one_contract import HEX, fingerprint, need, sha


def first_stage(cfg, book):
    if "invoice" in cfg:
        from .one_invoice import prior

        prior(cfg, book)
        return "start"
    if "resume" not in cfg:
        need(book.read("resume") is None)
        return "start"
    permit = cfg["resume"]
    need(
        type(permit) is dict
        and set(permit) == {"action", "decision", "first", "grant", "previous", "ams"}
        and permit["action"] == "continue-before-consent"
        and HEX.fullmatch(permit["decision"])
    )
    current = {k: v for k, v in cfg.items() if k != "resume"}
    need(permit["grant"] == fingerprint(current))
    previous = permit["previous"]
    rule = current["rule"]
    need(
        set(previous) == {"client", "since", "until"}
        and re.fullmatch("[A-Za-z0-9_-]{32}", previous["client"])
        and previous["client"] != rule["client"]
        and all(type(previous[k]) is int for k in ("since", "until"))
        and 0 < previous["until"] - previous["since"] <= 3600
        and previous["until"] < rule["since"] <= time.time() < rule["until"]
    )
    earlier = {**current, "rule": {**rule, **previous}}
    first = book.read("start")
    need(
        type(first) is dict
        and set(first) == {"binding", "state", "at"}
        and first["binding"] == fingerprint(earlier)
        and HEX.fullmatch(first["state"])
        and type(first["at"]) in (float, int)
        and previous["since"] <= first["at"] < previous["until"]
        and first["at"] + 300 < rule["since"]
        and sha(json.dumps(first, separators=(",", ":"))) == permit["first"]
    )
    # Revocation can delete transient grants. A post-revocation count alone
    # cannot establish absence of a prior consent, code or mail request.
    evidence = permit["ams"]
    need(
        set(evidence) == {"before", "retained", "disabled", "client", "checked"}
        and evidence["client"] == previous["client"]
        and evidence["disabled"] is True
        and type(evidence["checked"]) is int
        and rule["since"] <= evidence["checked"] <= time.time()
    )
    for name in ("before", "retained"):
        counts = evidence[name]
        need(
            set(counts)
            == {"consent", "csrf", "code", "access", "one_reply", "one_pair"}
        )
        need(all(type(v) is int and v == 0 for v in counts.values()))
    return "resume"


def available(cfg, book):
    if "invoice" in cfg:
        from .one_invoice import prior

        return set(book.base.iterdir()) == prior(cfg, book)
    if "resume" not in cfg:
        return book.unused()
    first_stage(cfg, book)
    # Unexpected stages, even empty files or unrelated histories, stop this
    # one-case release. Never move, remove or rename the initial reservation.
    return list(book.base.iterdir()) == [book.path("start")]
