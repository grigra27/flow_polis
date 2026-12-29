"""Synthetic files + scripted SMTP. No socket, Celery, credentials or database."""
import io
import smtplib
import zipfile
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest import TestCase
from unittest.mock import Mock, patch

from django.test import override_settings
from openpyxl import Workbook
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from . import transport
from .attachments import MAX_FILE_BYTES, validate_file, validate_xlsx_ids


def pdf():
    stream = io.BytesIO()
    canvas = Canvas(stream, invariant=True)
    canvas.drawString(40, 100, "synthetic")
    canvas.save()
    return stream.getvalue()


def response():
    stream = io.BytesIO()
    book = Workbook()
    sheet = book.create_sheet("_meta")
    sheet.sheet_state = "veryHidden"
    for row in (["template_version", 2], ["summary_id", None], ["request_id", 7]):
        sheet.append(row)
    book.save(stream)
    return stream.getvalue()


class Checks(TestCase):
    def test_supported_files_and_embedded_ids(self):
        self.assertEqual(validate_file("КП.pdf", pdf()), "application/pdf")
        data = response()
        self.assertIn("spreadsheetml", validate_file("файл.XLSX", data))
        validate_xlsx_ids(data, 7, None)
        for wrong in ((7, 9), (99, None)):
            with self.assertRaises(ValueError):
                validate_xlsx_ids(data, *wrong)
        for ext in ["PNG", "JPEG"]:
            out = io.BytesIO()
            Image.new("RGB", (4, 3)).save(out, format=ext)
            self.assertEqual(
                validate_file("a." + ext, out.getvalue()), "image/" + ext.lower()
            )

    def test_bad_format_path_and_embedded_code(self):
        macro = io.BytesIO(response())
        with zipfile.ZipFile(macro, "a") as archive:
            archive.writestr("xl/vbaProject.bin", b"bad")
        for name, data in [
            ("document.xls", response()),
            ("bad.docx", response()),
            ("bad.xlsx", macro.getvalue()),
            ("file.doc", b"not a document"),
            ("a.pdf", b"%PDF-1.7\n%%EOF"),
            ("docs.zip", response()),
            ("a.jpg", pdf()),
            ("bad.pdf\rX", pdf()),
            ("../ok.pdf", pdf()),
            ("file.rar", b"test"),
            ("x.pdf", b"x" * (MAX_FILE_BYTES + 1)),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_file(name, data)

    def test_folded_subject_preserves_visible_spaces_and_other_parts(self):
        original = pdf()
        fields = dict(
            sender="sender@example.invalid",
            sender_name="Тест",
            reply_to="sender@example.invalid",
            to=["preview@example.invalid"],
            cc=[],
            subject="заявка TEST-101 - Ветка - Test 1 ХХ - 2 года",
            body="Тело письма",
            message_id="<synthetic@example.invalid>",
            files=[("Тестовое вложение.pdf", original)],
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        raw = transport.build_message(**fields)
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(str(msg["Subject"]), fields["subject"])
        self.assertEqual(str(msg["Message-ID"]), fields["message_id"])
        self.assertIsNone(msg.get("Bcc"))
        part = next(msg.iter_attachments())
        self.assertEqual(part.get_filename(), fields["files"][0][0])
        self.assertEqual(part.get_payload(decode=True), original)
        self.assertEqual(transport.build_message(**fields), raw)
        with patch.object(transport, "MAX_MIME_BYTES", len(raw) - 1):
            with self.assertRaisesRegex(ValueError, "mime_too_large"):
                transport.build_message(**fields)

    def test_mime_deterministic_and_no_blind_address(self):
        original = pdf()
        fields = dict(
            sender="sender@example.invalid",
            sender_name="Ассистент",
            reply_to="desk@example.invalid",
            to=["a@example.invalid"],
            cc=[],
            subject="Уточнение",
            body="Первая строка\nВторая",
            message_id="<request-1@example.invalid>",
            files=[("Сведения.pdf", original)],
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        raw = transport.build_message(**fields)
        self.assertEqual(transport.build_message(**fields), raw)
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertIsNone(msg.get("Bcc"))
        self.assertEqual(msg["Subject"], fields["subject"])
        self.assertEqual(msg["Reply-To"], fields["reply_to"])
        self.assertEqual(msg["Message-ID"], fields["message_id"])
        part = next(msg.iter_attachments())
        self.assertEqual(part.get_filename(), "Сведения.pdf")
        self.assertEqual(part.get_payload(decode=True), original)
        # Cached MIME parts stay byte-identical to standard EmailMessage output.
        reference = EmailMessage(policy=policy.SMTP)
        for name, value in msg.raw_items():
            if name not in ("MIME-Version", "Content-Type"):
                reference[name] = msg[name]
        reference.set_content(fields["body"], charset="utf-8", cte="base64")
        reference.add_attachment(
            original,
            maintype="application",
            subtype="pdf",
            filename="Сведения.pdf",
            cte="base64",
        )
        reference.set_boundary(msg.get_boundary())
        self.assertEqual(reference.as_bytes(), raw)
        cache = {}
        self.assertEqual(transport.build_message(**fields, checked_parts=cache), raw)
        self.assertEqual(transport.build_message(**fields, checked_parts=cache), raw)
        with patch.object(transport, "MAX_MIME_BYTES", len(raw)):
            self.assertEqual(transport.build_message(**fields), raw)
        with patch.object(transport, "MAX_MIME_BYTES", len(raw) - 1), self.assertRaises(
            ValueError
        ):
            transport.build_message(**fields)
        with self.assertRaises(ValueError):
            transport.build_message(
                **dict(fields, subject="Header\r\nBcc: bad@example.invalid")
            )
        with self.assertRaises(ValueError):
            transport.build_message(
                **dict(
                    fields,
                    files=[("a.pdf", b"x" * MAX_FILE_BYTES), ("x.pdf", original)],
                )
            )


class Submission(TestCase):
    def setUp(self):
        self.enterContext(
            override_settings(
                FLOW_MAIL_SEND_ENABLED=True,
                FLOW_MAIL_ALLOWED_BCC="control@example.invalid",
            )
        )
        self.server = Mock()
        self.server.mail.return_value = (250, b"sender")
        self.server.rcpt.return_value = (250, b"recipient")
        self.server.data.return_value = (250, b"ok")
        connector = patch.object(transport, "_connect", return_value=self.server)
        self.connect = connector.start()
        self.addCleanup(connector.stop)
        self.args = dict(
            sender="desk@example.invalid",
            to=["one@example.invalid", "two@example.invalid"],
            cc=[],
            bcc=["control@example.invalid"],
        )

    def call(self):
        result = transport.submit(b"Subject: synthetic\r\n\r\nsample\r\n", **self.args)
        self.assertNotIn("control@", str(result))
        return result

    def test_partial_acceptance(self):
        self.server.rcpt.side_effect = [(250, b""), (550, b"secret"), (250, b"")]
        result = self.call()
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["copy_status"], "accepted")
        self.assertEqual(
            result["rcpt_codes"], {"to": [250, 550], "cc": [], "bcc": [250]}
        )
        self.assertEqual(result["data_code"], 250)
        self.assertEqual(
            [r["state"] for r in result["recipients"]], ["accepted", "rejected"]
        )
        self.assertNotIn("secret", str(result))
        self.server.data.assert_called_once()

    def test_no_body_if_only_copy_accepted(self):
        self.server.rcpt.side_effect = [(550, b""), (550, b""), (250, b"")]
        result = self.call()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["copy_status"], "not_sent")
        self.assertEqual(
            result["rcpt_codes"], {"to": [550, 550], "cc": [], "bcc": [250]}
        )
        self.assertIsNone(result["data_code"])
        self.server.data.assert_not_called()

    def test_unattempted_recipients_have_no_code(self):
        self.server.rcpt.side_effect = [(421, b"private")]
        result = self.call()
        self.assertEqual(
            result["rcpt_codes"], {"to": [421, None], "cc": [], "bcc": [None]}
        )
        self.assertIsNone(result["data_code"])
        self.assertNotIn("private", str(result))
        self.server.data.assert_not_called()

    def test_refused_copy_never_retries_main(self):
        self.server.rcpt.side_effect = [(250, b""), (250, b""), (550, b"")]
        self.server.quit.side_effect = TimeoutError()
        result = self.call()
        self.assertEqual(
            (result["state"], result["copy_status"]), ("accepted", "rejected")
        )
        self.assertEqual(result["rcpt_codes"]["bcc"], [550])
        self.assertEqual(result["data_code"], 250)
        self.server.data.assert_called_once()

    def test_definite_failure_before_and_after_body(self):
        self.server.mail.side_effect = TimeoutError()
        self.assertEqual(self.call()["state"], "failed")
        self.server.data.assert_not_called()
        self.server.mail.side_effect = None
        self.server.data.return_value = (451, b"not accepted")
        result = self.call()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["rcpt_codes"]["to"], [250, 250])
        self.assertEqual(result["data_code"], 451)
        self.assertEqual([r["code"] for r in result["recipients"]], [451, 451])
        self.assertNotIn("not accepted", str(result))
        self.server.data.assert_called_once()

    def test_data_command_rejection_is_not_a_final_response(self):
        self.server.data.side_effect = smtplib.SMTPDataError(554, b"private")
        result = self.call()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["data_command_code"], 554)
        self.assertIsNone(result["data_code"])
        self.assertNotIn("private", str(result))

    def test_connection_lost_during_data(self):
        self.server.data.side_effect = TimeoutError("private")
        result = self.call()
        self.assertEqual(
            (result["state"], result["copy_status"]), ("unknown", "unknown")
        )
        self.assertEqual(result["rcpt_codes"]["bcc"], [250])
        self.assertIsNone(result["data_code"])
        self.assertNotIn("private", str(result))
        self.server.data.assert_called_once()

    def test_pinned_copy_and_disable(self):
        with override_settings(FLOW_MAIL_SEND_ENABLED=False):
            self.assertEqual(self.call()["state"], "failed")
        self.args["bcc"] = ["someone@example.invalid"]
        self.assertEqual(self.call()["state"], "failed")
        self.connect.assert_not_called()


class Connection(TestCase):
    @override_settings(
        COMMUNICATIONS_SMTP_HOST="mail.invalid",
        COMMUNICATIONS_SMTP_PORT=587,
        COMMUNICATIONS_SMTP_USERNAME="demo",
        COMMUNICATIONS_SMTP_PASSWORD="synthetic",  # pragma: allowlist secret
        COMMUNICATIONS_SEND_TIMEOUT=5,
        COMMUNICATIONS_SMTP_USE_SSL=False,
        COMMUNICATIONS_SMTP_USE_TLS=True,
    )
    @patch("smtplib.SMTP")
    def test_starttls_precedes_login(self, smtp):
        conn = transport._connect()
        self.assertEqual([step[0] for step in conn.method_calls], ["starttls", "login"])
        self.assertTrue(conn.starttls.call_args.kwargs["context"].check_hostname)
        with override_settings(COMMUNICATIONS_SMTP_USE_TLS=False), self.assertRaises(
            ValueError
        ):
            transport._connect()
        smtp.assert_called_once()
