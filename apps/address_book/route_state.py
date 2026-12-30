"""Editor-only checks. A stopped rule never supplies recipients to suggest()."""
from django.utils import timezone

from .route_continuity import matches_target
from .services import _history_request, backup_manager_scope


def saved_revision(history):
    """Newest first. Never restore a previous rule after deletion."""
    for rule in history:
        if rule.status == "deleted":
            break
        if rule.status == "active":
            return rule


def legacy_manager(rule):
    if rule and isinstance(rule.targets, list):
        for target in rule.targets:
            if isinstance(target, dict) and target.get("key") == "manager":
                stamp = target.get("stamp")
                if (
                    isinstance(stamp, list)
                    and len(stamp) == 3
                    and type(stamp[1]) is int
                ):
                    return stamp[1]


def checked_saved(rule, pool):
    """Only offer restoration of the entire last active revision, never a subset."""
    if not rule or not isinstance(rule.targets, list):
        return False
    if rule.until and rule.until < timezone.localdate():
        return False
    used, roles = set(), set()
    for target in rule.targets:
        if not isinstance(target, dict) or target.get("role") not in ("to", "cc"):
            return False
        key = target.get("key")
        if not isinstance(key, str):
            return False
        if key.startswith("history:"):
            if not rule.branch_id or not _history_request(
                rule.insurer_id, rule.branch_id, saved=rule
            ):
                return False
        else:
            channel = pool.get(key)
            if not channel or channel["stamp"] != target.get("stamp"):
                return False
            address = channel["value"].casefold()
            if address in used:
                return False
            used.add(address)
        roles.add(target["role"])
    return "to" in roles and (
        rule.purpose != "forward"
        or "cc" in roles
        or (
            len(rule.targets) == 1
            and rule.targets[0]["key"] == "manager"
            and backup_manager_scope(rule.scope, rule.branch_id, pool)
        )
    )


def visible_history(history, pool):
    """Render historical roles without handing the template any saved addresses."""
    result = []
    for rule in history:
        entry = dict(
            created_at=rule.created_at,
            version=rule.version,
            status=rule.status,
            until=rule.until,
            to=[],
            cc=[],
        )
        if rule.status == "active" and isinstance(rule.targets, list):
            for target in rule.targets:
                if not isinstance(target, dict) or target.get("role") not in (
                    "to",
                    "cc",
                ):
                    continue
                key = target.get("key")
                channel = pool.get(key) if isinstance(key, str) else None
                address = None
                if channel and matches_target(target, channel):
                    address = channel["value"]
                entry[target["role"]].append(address)
        result.append(entry)
    return result
