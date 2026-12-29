"""Enforce the optional InsFlow owner pilot without restricting preview access."""
from django.conf import settings

from .common import Problem


def valid_config():
    owner = settings.FLOW_MAIL_OWNER_ID
    return settings.FLOW_MAIL_OWNER_ONLY is False or (
        settings.FLOW_MAIL_OWNER_ONLY is True
        and type(owner) is int
        and 0 < owner < 2**63
    )


def can_send(actor):
    return settings.FLOW_MAIL_OWNER_ONLY is False or (
        valid_config() and type(actor) is int and actor == settings.FLOW_MAIL_OWNER_ID
    )


def publishable(query):
    if settings.FLOW_MAIL_OWNER_ONLY is False:
        return query
    if not valid_config():
        return query.none()
    return query.filter(draft__actor_id=settings.FLOW_MAIL_OWNER_ID)


def requires_review():
    return settings.FLOW_MAIL_OWNER_ONLY or settings.FLOW_MAIL_REVIEW_REQUIRED


def check_recipients(op):
    if not requires_review():
        return
    for value in op.preview["to"] + op.preview["cc"]:
        domain = value.rsplit("@", 1)[-1].casefold().rstrip(".")
        if domain == "invalid" or domain.endswith(".invalid"):
            raise Problem("invalid_recipient", 409, operation_id=str(op.operation_id))
