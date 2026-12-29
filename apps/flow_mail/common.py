"""Strict, non-echoing contract validation."""
import hashlib
import json
import uuid

from django.utils.crypto import salted_hmac


class Problem(Exception):
    def __init__(self, code, status=422, *, operation_id=None):
        self.code = code
        self.status = status
        self.operation_id = operation_id
        super().__init__(code)


def require(condition, code="invalid_request", status=422):
    if not condition:
        raise Problem(code, status)


def exact(data, fields):
    require(
        isinstance(data, dict) and data.keys() == set(fields.split()), "invalid_fields"
    )


def number(value):
    require(type(value) is int and 0 < value < 2**63, "invalid_id")
    return value


def ident(value):
    try:
        require(
            isinstance(value, str)
            and str(uuid.UUID(value)) == value
            and uuid.UUID(value).int,
            "invalid_uuid",
        )
    except ValueError:
        raise Problem("invalid_uuid") from None
    return value


def string(value, limit=256, *, blank=False, lines=False):
    require(
        isinstance(value, str) and len(value) <= limit and (blank or value.strip()),
        "invalid_text",
    )
    require(
        all(
            (ord(c) >= 32 and ord(c) != 127) or (lines and c in "\n\r\t") for c in value
        ),
        "control_characters",
    )
    return value


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(data):
    return sha(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


def sign(scope, data):
    return salted_hmac(
        "flow-mail-v1." + scope, digest(data), algorithm="sha256"
    ).hexdigest()
