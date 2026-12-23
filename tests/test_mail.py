"""No mailbox credentials or live messages in these fixtures."""

import base64
import unittest
from email.message import EmailMessage

from app import mail


def example(subject="מספר פנייה CASE-123", body="סטטוס: בטיפול", kind="plain", host="reidman.co.il"):
    msg = EmailMessage()
    msg["From"] = "fictional" + "@" + host
    msg["Subject"] = subject
    msg.set_content(body, subtype=kind)
    msg.add_attachment(b"not imported", maintype="application", subtype="pdf", filename="sample.pdf")
    return base64.b64encode(msg.as_bytes()).decode()


class SelectedMail(unittest.TestCase):
    def test_extracts_only_text_and_explicit_reference(self):
        preview = mail.preview(example(), "case-123")
        self.assertEqual(
            preview, dict(reference="CASE-123", state="processing", body="סטטוס: בטיפול", truncated=False)
        )
        html = "<head>ignore</head><p>Hello</p><script>hide</script><blockquote>quote</blockquote>"
        self.assertEqual(mail.preview(example(body=html, kind="html"), None)["body"], "Hello")
        self.assertTrue(mail.preview(example(body="x" * 5001), None)["truncated"])

    def test_rejects_ambiguous_unrelated_or_sensitive_messages(self):
        for data in [
            example(host="reidman.co.il.example.invalid"),
            example(body="קוד האימות שלך"),
            example(subject="Sample"),
            example(subject="מספר פנייה OTHER-345"),
            example(body="אסמכתה OTHER-345"),
            "not-a-message",
        ]:
            with self.assertRaises(ValueError):
                mail.preview(data, "CASE-123")
