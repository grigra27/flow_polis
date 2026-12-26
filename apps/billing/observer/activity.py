"""One aggregate from POLIS, independent of the displayed payment period."""
import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from redis import Redis

MSK = ZoneInfo("Europe/Moscow")
KEY = "flow:billy:activity:v1"


def store():
    url = os.environ.get("CELERY_RESULT_BACKEND", "")
    if not url.startswith(("redis://", "rediss://")):
        raise ValueError
    return Redis.from_url(url, socket_connect_timeout=0.25, socket_timeout=0.25)


def schedule(now):
    morning = now.replace(hour=10, minute=0, second=0, microsecond=0)
    evening = morning + timedelta(hours=8)
    if now < morning:
        return evening - timedelta(days=1), morning
    if now < evening:
        return morning, evening
    return evening, morning + timedelta(days=1)


def decode(raw, now):
    if not raw or len(raw) > 512:
        raise ValueError
    data = json.loads(raw)
    if type(data) is not dict or any(
        type(v) is not int or v < 0 for v in data.values()
    ):
        raise ValueError
    at = datetime.fromtimestamp(data["at"], MSK)
    if at > now or data["slot"] != int(schedule(at)[0].timestamp()):
        raise ValueError
    if set(data) == {"slot", "at", "failed"} and data["failed"] == 1:
        return data
    fields = {
        "slot",
        "at",
        "checked",
        "found",
        "waiting",
        "uncertain",
        "created",
        "exceptions",
    }
    optional = {"drafts", "draft_held", "draft_unavailable"}
    if set(data) not in (fields, fields | optional):
        raise ValueError
    if data.get("draft_unavailable", 0) not in (0, 1):
        raise ValueError
    if data["checked"] != data["found"] + data["waiting"] + data["uncertain"]:
        raise ValueError
    return data


def publish(raw):
    decode(raw, datetime.now(MSK))
    with store() as client:
        if not client.set(KEY, raw, ex=7 * 86400) or client.get(KEY) != raw:
            raise RuntimeError


def report(now):
    due, upcoming = schedule(now)
    stamp = "%d.%m.%Y в %H:%M"
    result = {"next": upcoming.strftime(stamp), "due": due.strftime(stamp)}
    try:
        with store() as client:
            data = decode(client.get(KEY), now)
        result["at"] = datetime.fromtimestamp(data["at"], MSK).strftime(stamp)
        if data["slot"] != int(due.timestamp()):
            result["stale"] = True
        elif data.get("failed"):
            result["failed"] = True
        else:
            result["counts"] = data
    except Exception:
        # An unavailable cache must not prevent access to the desk.
        pass
    return result
