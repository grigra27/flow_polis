"""DE-18D. Closed operator exchange. No mailbox, delivery backend or queue."""
import hmac
import json
import os
from pathlib import Path
import re
import stat
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.accounts.context_processors import can_manage_digital_employees
from apps.communications.services import _get_default_bcc_addresses
from apps.core.date_utils import previous_business_day
from ..mail_builders import build_alliance_forward_email_payload
from ..models import BillingPeriod, BillingTask, BillingTaskEvent
from . import addresses, handover
from .one_contract import HEX, fingerprint, need, sha, strict
from .one_reply import Book
from .service import observe_month

CONTROL = Path("/run/billy-de18d")
LEDGER = "/var/lib/billy-de18d"
PROFILE = "billy_service"
SENDER = "online@on-linebroker.ru"
SIGN_OFF = '\n\nС Уважением,\nООО "Он-лайн брокер"'
KINDS = ("request", "forward")


def control(name):
    """Only files in the fixed root-owned control directory. No CLI overrides."""
    path = CONTROL / name
    need(path.resolve(strict=True) == path)
    for parent in path.parents:
        info = parent.stat()
        need(info.st_uid == 0 and not info.st_mode & 0o022)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        need(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) in (0o400, 0o440)
            and 0 < info.st_size <= 4096
        )
        value = strict(stream.read(4097))
        need(os.path.samestat(info, path.lstat()))
        return value


def validate(cfg):
    need(
        set(cfg)
        == {
            "owner",
            "since",
            "until",
            "request",
            "forward",
            "gmail_sha256",
            "sender_sha256",
            "profile",
        }
    )
    need(
        cfg["profile"] == PROFILE
        and all(type(cfg[k]) is int and cfg[k] > 0 for k in ("owner", "since", "until"))
    )
    need(
        cfg["since"] <= time.time() < cfg["until"] <= cfg["since"] + 3600
        and cfg["request"] != cfg["forward"]
        and all(cfg[k] is None or (type(cfg[k]) is int and cfg[k] > 0) for k in KINDS)
    )
    need(cfg["sender_sha256"] == sha(SENDER) and HEX.fullmatch(cfg["gmail_sha256"]))
    return director(cfg["gmail_sha256"])


def director(expected):
    raw = settings.COMMUNICATIONS_BCC_EMAILS
    addresses = _get_default_bcc_addresses()
    need(type(raw) is str and len(addresses) == 1 and raw.strip(" ") == addresses[0])
    gmail = addresses[0]
    need(
        type(gmail) is str
        and re.fullmatch(r"[a-z0-9]+(?:\.[a-z0-9]+)*@gmail\.com", gmail)
        and len(gmail.split("@")[0]) <= 64
        and hmac.compare_digest(sha(gmail), expected)
    )

    return gmail


def original(payment, mail):
    # Optional DE-18C dependency. A missing module closes only the forward.
    from .pilot_original import verified_original

    doc = verified_original(payment_id=payment, request_id=mail)
    need(
        type(doc) is dict
        and set(doc)
        == {
            "verified",
            "payment_id",
            "request_id",
            "attachment_id",
            "sha256",
            "size",
            "filename",
        }
    )
    need(
        doc["verified"] is True
        and type(doc["payment_id"]) is type(doc["request_id"]) is int
        and (doc["payment_id"], doc["request_id"]) == (payment, mail)
    )
    need(
        HEX.fullmatch(doc["sha256"])
        and type(doc["size"]) is int
        and 0 < doc["size"] <= 4 * 1024**2
    )
    need(re.fullmatch(r"[A-Za-z0-9_-]{24}", doc["attachment_id"]))
    need(doc["filename"] == "invoice.pdf")
    return dict(
        id=doc["attachment_id"],
        name=doc["filename"],
        mime="application/pdf",
        size=doc["size"],
        sha256=doc["sha256"],
        source_folder=None,
    )


def forward_month(payment_id):
    from apps.policies.models import PaymentSchedule
    from .daily import in_scope

    month = (
        PaymentSchedule.objects.values_list("due_date", flat=True)
        .get(pk=payment_id)
        .replace(day=1)
    )
    need(in_scope(month, timezone.localdate()))
    return month


def slot(cfg, kind):
    # Neither rotating the policy nor changing the source document reopens a payment.
    if kind == "forward":
        need(type(cfg[kind]) is int and cfg[kind] > 0)
        return fingerprint(["DE-29D", kind, cfg[kind]])
    return sha("DE-18D/" + kind)


def staff_letter(draft, kind):
    """Only employee-generated content crosses the draft boundary. No routing metadata."""
    subject, body, html = draft["subject"], draft["body_text"], draft["body_html"]
    need(kind in KINDS)
    need(
        subject.startswith("СТРАХОВАНИЕ — Счет — ")
        and subject.isprintable()
        and subject == subject.strip()
        and len(subject) <= 490
        and body.startswith("Добрый день.\n")
        and body.endswith("Спасибо." + SIGN_OFF)
        and body.count(SIGN_OFF) == 1
        and len(body) <= 16000
        and "@" not in subject + body
        and "[ТЕСТ БИЛЛИ]" not in subject + body
        and "ТЕСТ БИЛЛИ ·" not in body
        and all(c == "\n" or c.isprintable() or c == "\u00a0" for c in body)
    )
    headers = {"ДОГОВОР СТРАХОВАНИЯ", "ПЛАТЁЖ"} if kind == "forward" else None
    need(html == BillingTask._wrap_letter_html(body, section_headers=headers))
    message = dict(subject=subject, body=body, body_html=html)
    need(len(json.dumps(message, separators=(",", ":")).encode()) < 60000)
    return message


def forward_letter(task):
    return staff_letter(build_alliance_forward_email_payload(task, []), "forward")


def project(cfg, kind, *, preflight=False):
    user = get_user_model().objects.get(pk=cfg["owner"])
    need(
        can_manage_digital_employees(user) and user.is_superuser and handover.enabled()
    )
    pk = cfg[kind]
    need(pk is not None)
    period, rows = observe_month(
        forward_month(pk) if kind == "forward" else handover.MONTH,
        payment_id=pk,
        show_cc=True,
        show_files=True,
    )
    need(period and period.status == BillingPeriod.STATUS_ACTIVE and len(rows) == 1)
    row = rows[0]
    p, t = row.payment, row.task
    need(
        p.pk == pk
        and t
        and t.is_actual
        and t.period_id == period.pk
        and row.source_available
        and row.proposal
        and p.policy.dfa_active
        and not p.alliance_paid
        and not p.paid_date
        and p.amount > 0
        and not t.sent_to_leasing_at
        and not t.comment.strip()
        and not row.forwards
        and not any(e.event_type == BillingTaskEvent.EVENT_SYNCED for e in row.events)
        and previous_business_day(p.due_date) >= timezone.localdate()
    )
    revision = [
        pk,
        t.pk,
        t.status,
        str(t.updated_at),
        str(p.updated_at),
        str(p.policy.updated_at),
        str(period.updated_at),
        [e.pk for e in row.events],
    ]
    if kind == "request":
        need(
            row.state == "pending"
            and not row.letters
            and not t.requested_at
            and t.status == BillingTask.STATUS_TO_REQUEST
        )
        # A choice of insurer is immaterial to an owner-only preview. Never use it for delivery.
        choices = [
            (g, i)
            for g in addresses.groups(handover.MONTH, user, pk)
            if g["purpose"] == "new"
            for i in g["items"]
            if i["pk"] == pk
        ]
        need(len(choices) == 1)
        group, item = choices[0]
        need(not item["issues"] and not item["excluded"] and item["project"])
        draft = item["project"]
        revision.extend([group["revision"], group["version"]])
        rule = item.get("rule") or {}
        files = []
    else:
        need(
            row.state == "requested"
            and not row.issues
            and row.requests == len(row.letters) == 1
            and t.status == BillingTask.STATUS_REQUESTED
            and t.requested_at
        )
        letter = row.letters[0]
        need(letter.accepted and not letter.uncertain and not letter.discrepancies)
        files = [] if preflight else [original(pk, letter.email.pk)]
        draft = build_alliance_forward_email_payload(t, [])
        resolve = getattr(handover, "resolve", None)
        rule = resolve(p, "forward") if resolve else {}
        revision.extend(
            [letter.email.pk, str(letter.email.updated_at), draft["metadata"]]
        )
    revision.extend([fingerprint(rule), PROFILE, sha(SENDER)])
    return revision, staff_letter(draft, kind), files


def compose(cfg, kind, gmail):
    need(kind in KINDS and gmail == validate(cfg))
    revision, text, files = project(cfg, kind)
    content = dict(
        to=[gmail],
        cc=[],
        bcc=[],
        **text,
        body_format="flow",
        sensitive=False,
        reason="DE-50 · " + kind,
        attachment_ids=[f["id"] for f in files],
    )
    plan = fingerprint([cfg, kind, revision, content, files])
    # One stable request key per slot, including across a command restart.
    args = dict(
        request_id=(
            "de29d_forward_" + slot(cfg, kind)[:40]
            if kind == "forward"
            else "de18d_request_" + sha(str(cfg["owner"]))[:24]
        ),
        mode="new",
        publish=False,
        content=content,
    )
    return plan, args, files


def check_draft(cfg, args, files, created, draft, *, private=False):
    """Check the exact stored text, HTML and corporate sender. Never append a signature."""
    content = args["content"]
    op = draft["operation_id"]
    sender = draft["from"]
    need(re.fullmatch("[0-9a-f]{32}", op) and sha(sender) == cfg["sender_sha256"])
    need(sender == SENDER)
    mid = "<" + op + "@" + sender.split("@")[1] + ">"
    delivery = dict(
        subject=content["subject"],
        to=content["to"],
        cc=[],
        bcc=[],
        sensitive=False,
        content_expired=False,
        accepted_at=created["delivery"]["accepted_at"],
    )
    need(
        type(delivery["accepted_at"]) is int
        and cfg["since"] <= delivery["accepted_at"] <= time.time() + 30
    )
    status = dict(
        operation_id=op,
        version=1,
        state="draft",
        profile=PROFILE,
        message_id=mid,
        sent_copy=None,
        acceptance_uncertain=False,
        recipient_details_pruned=False,
        continuation_of=None,
        reconciliation_required=False,
        delivery=delivery,
    )
    for kind in ("accepted", "refused", "unknown", "unspecified"):
        status["smtp_" + kind] = []
        status["smtp_" + kind + "_count"] = 0
    if private:
        # DE-48A continues to accept only an unpublished draft.
        need(len(files) == 1 and args["publish"] is False)
        status.update(
            published=False,
            draft_mode="private",
            can_send_via_mcp=False,
            send_block_reason="interactive_send_disabled",
        )
    need(fingerprint(created) == fingerprint(status))
    expected = dict(
        status, **{k: v for k, v in content.items() if k != "attachment_ids"}
    )
    expected.update(
        {
            "from": sender,
            "mode": "new",
            "published": False,
            "source": None,
            "attachments": files,
            "sent_folder": "Sent",
            "drafts_folder": "Drafts",
        }
    )
    need(fingerprint(draft) == fingerprint(expected))
    return dict(operation_id=op, version=1)


def exchange(action, data):
    need(action in ("preview", "prepare", "review", "release"))
    fields = {"kind"}
    if action not in ("preview", "prepare"):
        fields.update(("created", "draft"))
    need(type(data) is dict and set(data) == fields and data["kind"] in KINDS)
    cfg = control("policy.json")
    kind = data["kind"]
    gmail = validate(cfg)
    book = Book(dict(ledger=LEDGER, rule=dict(parent=slot(cfg, kind))))
    need(book.read("result") is None)
    plan, args, files = compose(cfg, kind, gmail)
    need(control("policy.json") == cfg and validate(cfg) == gmail)
    if action == "preview":
        return dict(
            kind=kind,
            subject=args["content"]["subject"],
            body=args["content"]["body"],
            body_html=args["content"]["body_html"],
            attachments=[{k: f[k] for k in ("name", "size", "sha256")} for f in files],
            recipient_verified=True,
            cc=[],
            bcc=[],
            plan=plan,
        )
    if action == "prepare":
        need(book.unused())
        book.save("start", dict(plan=plan))
        return dict(tool="compose_draft", arguments=args)
    need(book.read("start") == dict(plan=plan))
    draft = data["draft"]
    call = check_draft(cfg, args, files, data["created"], draft)
    seal = fingerprint([plan, draft])
    if action == "review":
        book.save("probe", dict(seal=seal))
        return dict(
            kind=kind,
            seal=seal,
            **call,
            **{
                k: draft[k]
                for k in (
                    "from",
                    "to",
                    "cc",
                    "bcc",
                    "subject",
                    "body",
                    "body_html",
                    "attachments",
                )
            },
        )
    need(book.read("probe") == dict(seal=seal))
    need(control(kind + ".approved.json") == dict(kind=kind, seal=seal))
    need(control("policy.json") == cfg)
    need(validate(cfg) == gmail)
    # Any interruption from here on is terminal, even if stdout is lost.
    book.save("result", dict(seal=seal, operation=sha(call["operation_id"])))
    return dict(tool="send_assistant_draft", arguments=call)
