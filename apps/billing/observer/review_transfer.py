"""Публикуем для сотрудника только проверенный проект, без почты и квитанции."""
from django.utils import timezone

from . import book_rules, forward_projects, one_invoice, pilot_letters
from .one_contract import Closed, HEX, need
from .one_reply import Book


def _index(row, rule, version, message):
    # Immutable lookup by the Flow inputs. Never use a browser-provided project id.
    p, task = row.payment, row.task
    email = row.letters[0].email
    key = one_invoice.signature(
        [
            "installments-transfer-v1",
            p.pk,
            task.pk,
            p.policy_id,
            p.policy.branch_id,
            row.cluster,
            str(p.due_date),
            str(p.amount),
            str(p.updated_at),
            str(p.policy.updated_at),
            str(task.updated_at),
            str(task.period.updated_at),
            email.pk,
            str(email.updated_at),
            [e.pk for e in row.events],
            rule,
            version,
            message,
        ]
    )
    book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=key)))
    book.prefix = "transfer_review_"
    return book


def publish(row, rule, version, message, project, source):
    # Called by the scheduler after the immutable forward project passed _verify.
    index = _index(row, rule, version, message)
    pointer = dict(project=project, source=source)
    pointer["proof"] = one_invoice.signature([index.parent, project, source])
    if not index.read("result"):
        index.save("result", pointer)
    need(index.read("result") == pointer)


def available(row):
    """Read only the signed project for the current Flow data, never the PDF."""
    from apps.core.date_utils import previous_business_day
    from apps.policies.models import PaymentSchedule
    from . import forward_original

    p, task = row.payment, row.task
    if (
        not task
        or row.state != "requested"
        or row.requests != 1
        or row.forwards
        or not row.source_available
        or not row.proposal
        or row.issues
        or len(row.letters) != 1
        or not p.policy.dfa_active
        or p.paid_date
        or p.alliance_paid
        or not task.is_actual
        or task.comment
        or task.sent_to_leasing_at
        or not row.letters[0].accepted
    ):
        return
    try:
        claim = forward_projects.claim(p.pk)
        need(not forward_projects.delivery_blocked(claim))
        rule = book_rules.resolve(p, "forward")
        need(rule["ready"] and rule["to"] and rule["rule_id"])
        message = pilot_letters.forward_letter(task)
        index = _index(row, rule, claim.version if claim else 0, message)
        pointer = index.read("result")
        if not pointer:
            return
        project, source = pointer["project"], pointer["source"]
        need(HEX.fullmatch(project) and HEX.fullmatch(source))
        need(pointer["proof"] == one_invoice.signature([index.parent, project, source]))
        book = Book(dict(ledger=one_invoice.LEDGER, rule=dict(parent=project)))
        book.prefix = forward_projects.PREFIX
        forward_projects._verify(book, book.read("result"), source, message)
        need(forward_original.status(p.pk, project) == "missing")
        pilot_letters.forward_month(p.pk)
        need(previous_business_day(p.due_date) >= timezone.localdate())
        need(
            not PaymentSchedule.objects.filter(
                policy_id=p.policy_id, due_date=p.due_date, paid_date__isnull=True
            )
            .exclude(pk=p.pk)
            .exists()
        )
        return dict(
            kind="forward",
            rule=rule,
            digest=project,
            stage=None,
            subject=message["subject"],
            body=message["body"],
        )
    except (Closed, OSError, ValueError, TypeError, KeyError, AttributeError):
        return
