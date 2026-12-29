"""Single-attempt SMTP submission. This module never enqueues work or retries."""
import hashlib
import smtplib
import ssl
from datetime import datetime, timezone
from email.charset import BASE64, Charset
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.policy import SMTP
from email.utils import format_datetime, formataddr
from itertools import repeat

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .access import can_send
from .attachments import MAX_FILE_BYTES, validate_file

MAX_MIME_BYTES = 22 * 1024 * 1024


def _check_addresses(addresses):
    for address in addresses:
        if (
            not isinstance(address, str)
            or not address.isascii()
            or any(ord(c) < 32 for c in address)
        ):
            raise ValueError("invalid_recipient")
        try:
            validate_email(address)
        except ValidationError:
            raise ValueError("invalid_recipient") from None


def _exact_subject(raw, subject):
    """Repair RFC 2047 folding only if the serialized Subject changed."""
    end = raw.find(b"\r\n\r\n")
    if end < 0:
        raise ValueError("invalid_header")

    def decoded(header):
        fields = BytesHeaderParser(policy=SMTP).parsebytes(header + b"\r\n\r\n")
        values = fields.get_all("Subject", [])
        if len(values) != 1:
            raise ValueError("invalid_header")
        return str(values[0])

    header = raw[:end]
    if decoded(header) == subject:
        return raw

    # A space before a folded encoded word can also occur inside that word.
    # Encode every character, including spaces, on UTF-8 character boundaries.
    # The first line is at most 9 + 64 bytes, each continuation at most 1 + 64.
    charset = Charset("utf-8")
    charset.header_encoding = BASE64
    words = charset.header_encode_lines(subject, repeat(64))
    lines = header.split(b"\r\n")
    first = next(
        (i for i, line in enumerate(lines) if line.startswith(b"Subject:")), None
    )
    if first is None:
        raise ValueError("invalid_header")
    stop = first + 1
    while stop < len(lines) and lines[stop].startswith((b" ", b"\t")):
        stop += 1
    lines[first:stop] = [b"Subject: " + "\r\n ".join(words).encode("ascii")]
    header = b"\r\n".join(lines)
    if decoded(header) != subject:
        raise ValueError("invalid_header")
    return b"".join((header, memoryview(raw)[end:]))


def build_message(
    *,
    sender,
    sender_name,
    reply_to,
    to,
    cc,
    subject,
    body,
    message_id,
    files,
    date=None,
    checked_types=None,
    checked_parts=None,
):
    """The same headers, date, body and bytes must produce the same wire message."""
    if not (1 <= len(to) <= 10 and len(cc) <= 10):
        raise ValueError("recipient_limit")
    _check_addresses([sender, reply_to, *to, *cc])
    if len({a.casefold() for a in [*to, *cc]}) != len(to) + len(cc):
        raise ValueError("duplicate_recipient")
    if sum(len(data) for _, data in files) > MAX_FILE_BYTES:
        raise ValueError("attachments_too_large")
    if any("\r" in v or "\n" in v for v in (subject, sender_name, message_id)):
        raise ValueError("invalid_header")
    msg = EmailMessage(policy=SMTP)
    msg["From"] = formataddr((sender_name, sender))
    msg["Reply-To"] = reply_to
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Date"] = format_datetime(date or datetime.now(timezone.utc))
    msg["Message-ID"] = message_id
    # BCC is always envelope-only. Base64 makes the message 7-bit safe.
    msg.set_content(body, charset="utf-8", cte="base64")
    parts = []
    if files:
        boundary = "=_flow_" + hashlib.sha256(message_id.encode()).hexdigest()[:40]
        msg.make_mixed(boundary=boundary)
        delimiter = b"--" + boundary.encode()
        end = delimiter + b"--\r\n"
        header = msg.as_bytes()
        if not header.endswith(end):
            raise ValueError("invalid_multipart")
        parts.append(header[: -len(end)])
    for name, data in files:
        key = (name, hashlib.sha256(data).digest())
        if checked_types is not None and key in checked_types:
            media_type = checked_types[key]
        else:
            media_type = validate_file(name, data)
            if checked_types is not None:
                checked_types[key] = media_type
        # SMTP policy serializes an attachment independently of the envelope,
        # Message-ID and outer boundary. Only the encoded part may be shared,
        # for this one draft transaction, with a one-message memory ceiling.
        encoded = checked_parts.get(key) if checked_parts is not None else None
        if encoded is None:
            main, sub = media_type.split("/", 1)
            part = EmailMessage(policy=SMTP)
            part.set_content(
                bytes(data), maintype=main, subtype=sub, filename=name, cte="base64"
            )
            encoded = part.as_bytes()
            if checked_parts is not None and (
                sum(map(len, checked_parts.values())) + len(encoded) <= MAX_MIME_BYTES
            ):
                checked_parts[key] = encoded
        parts.extend((delimiter, b"\r\n", encoded, b"\r\n"))
    if files:
        parts.append(end)
        raw = b"".join(parts)
    else:
        raw = msg.as_bytes()
    if len(raw) <= MAX_MIME_BYTES:
        raw = _exact_subject(raw, subject)
    if len(raw) > MAX_MIME_BYTES:
        raise ValueError("mime_too_large")
    return raw


def _connect():
    host = settings.COMMUNICATIONS_SMTP_HOST
    port = settings.COMMUNICATIONS_SMTP_PORT
    user = settings.COMMUNICATIONS_SMTP_USERNAME
    password = settings.COMMUNICATIONS_SMTP_PASSWORD
    timeout = settings.COMMUNICATIONS_SEND_TIMEOUT
    use_ssl = settings.COMMUNICATIONS_SMTP_USE_SSL
    starttls = settings.COMMUNICATIONS_SMTP_USE_TLS
    if not (
        host and port and user and password and timeout > 0 and use_ssl != starttls
    ):
        raise ValueError("invalid_mail_profile")
    context = ssl.create_default_context()
    conn = (
        smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
        if use_ssl
        else smtplib.SMTP(host, port, timeout=timeout)
    )
    try:
        if starttls:
            conn.starttls(context=context)
        conn.login(user, password)
        return conn
    except Exception:
        conn.close()
        raise


def submit(raw, *, sender, to, cc, bcc, actor_id=None):
    """RCPT success becomes mail acceptance only after final positive DATA."""
    envelope = (("to", to), ("cc", cc), ("bcc", bcc))
    rows = [
        {"role": role, "address": address, "state": "not_sent", "code": 0}
        for role, addresses in envelope
        for address in addresses
    ]
    pending = []
    rcpt_codes = {role: [] for role, _ in envelope}
    data_code = data_command_code = None

    def result(state, reason=""):
        return {
            "state": state,
            "recipients": [r for r in rows if r["role"] != "bcc"],
            "copy_status": rows[-1]["state"] if bcc else "excluded",
            "reason_code": reason,
            # Private audit evidence. Public recipient codes keep their old meaning.
            "rcpt_codes": {
                role: rcpt_codes[role] + [None] * (len(group) - len(rcpt_codes[role]))
                for role, group in envelope
            },
            "data_code": data_code,
            "data_command_code": data_command_code,
        }

    if not getattr(settings, "FLOW_MAIL_SEND_ENABLED", False):
        return result("failed", "sending_disabled")
    if not can_send(actor_id):
        return result("failed", "owner_only")
    if not raw or len(raw) > MAX_MIME_BYTES:
        return result("failed", "invalid_mime_size")
    if not to or len(to) > 10 or len(cc) > 10 or len(bcc) > 1:
        return result("failed", "invalid_envelope")
    if (
        bcc
        and bcc[0].casefold()
        != getattr(settings, "FLOW_MAIL_ALLOWED_BCC", "").strip().casefold()
    ):
        return result("failed", "invalid_copy_profile")
    if len({r["address"].casefold() for r in rows}) != len(rows):
        return result("failed", "duplicate_recipient")
    conn = None
    started = False
    try:
        _check_addresses([sender] + [r["address"] for r in rows])
        conn = _connect()
        code, _ = conn.mail(sender)
        if not 200 <= code < 300:
            return result("failed", "sender_refused")
        for row in rows:
            code, _ = conn.rcpt(row["address"])
            if type(code) is not int or not 100 <= code < 600:
                return result("failed", "smtp_unavailable")
            rcpt_codes[row["role"]].append(code)
            row["code"] = code
            if 200 <= code < 300:
                pending.append(row)
            else:
                row["state"] = "rejected"
                if code == 421:
                    return result("failed", "smtp_unavailable")
        if not any(r["role"] == "to" for r in pending):
            return result("failed", "no_primary_recipient")
        # The only irreversible step. Never infer failure from a lost response.
        started = True
        try:
            code, _ = conn.data(raw)
            if type(code) is int and 100 <= code < 600:
                data_code = code
        except smtplib.SMTPDataError as exc:
            # smtplib raises here when DATA itself was refused before the body.
            code = exc.smtp_code
            if type(code) is int and 100 <= code < 600:
                data_command_code = code
        if 400 <= code < 600:
            for row in pending:
                row.update(state="rejected", code=code)
            return result("failed", "data_refused")
        if not 200 <= code < 300:
            for row in pending:
                row["state"] = "unknown"
            return result("unknown", "no_final_response")
        for row in pending:
            row["state"] = "accepted"
        if any(r["role"] == "to" and r["state"] == "rejected" for r in rows):
            return result("partial", "recipient_refused")
        return result("accepted", "copy_refused" if len(pending) != len(rows) else "")
    except Exception:
        if started:
            for row in pending:
                row["state"] = "unknown"
            return result("unknown", "no_final_response")
        return result("failed", "smtp_unavailable")
    finally:
        if conn is not None:
            try:
                conn.quit()
            except Exception:
                # A QUIT failure cannot invalidate the final DATA reply.
                try:
                    conn.close()
                except Exception:
                    pass
