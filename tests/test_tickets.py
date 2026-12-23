"""Fictional college and accounts. Never send a request to a live college."""

import base64
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import cloud, desk, store, tickets
from app.main import app
from app.topics import TOPICS

HEAD = {"x-companion": "1", "content-type": "application/json"}
DRAFT = dict(category="support:יישומון", subject="Sample topic", body="Private sample text")
MODEL = dict(topic="Sample", reason="Example", campuses=["Example"], extras=[], attachments=False)
FORM = dict(
    firstName="Test",
    lastName="Student",
    email="sample@companion.invalid",
    phone="03" + "1" * 7,
    campus="Example",
    confirm=True,
    consent=True,
)


class Service(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                DATA_DIR=temp,
                CONFIG_DIR=temp,
                CLOUD_SYNC="1",
                PUBLIC_ORIGIN="https://example.invalid",
                LOCAL_HTTP="0",
            )
        )
        Path(temp, "key").write_bytes(Fernet.generate_key())
        self.enterContext(patch.object(cloud, "serve"))
        self.enterContext(patch.object(desk, "browser_form"))
        self.model = self.enterContext(patch.object(desk, "inspect_form", return_value=MODEL))
        self.fill = self.enterContext(patch.object(desk, "fill"))
        self.click = self.enterContext(patch.object(desk, "submit", return_value="ABC-4242"))
        self.user, self.uid = self.client(FORM["email"])
        self.other, self.alt = self.client("other@companion.invalid")
        self.key = self.user.post("/api/drafts", json=DRAFT).json()["id"]
        self.path = "/api/drafts/" + self.key
        result = self.user.post(self.path + "/prepare", json={})
        self.assertEqual(result.status_code, 200)
        self.proof = result.json()["proof"]

    def client(self, address):
        user = self.enterContext(TestClient(app, base_url="https://example.invalid", headers=HEAD))
        with store.db() as db:
            uid = store.create(db)
            db.execute("INSERT INTO sync_profile VALUES(?,?)", (uid, store.digest(address)))
            cloud.save(db, uid, "portal", dict(credentials=dict(username="8" * 9)))
            invite = store.grant(db, uid, "invite", 900)
        self.assertEqual(user.post("/api/login", json={"code": invite}).status_code, 200)
        return user, uid

    def send(self, **extra):
        return self.user.post(self.path + "/send", json=dict(FORM, proof=self.proof) | extra)

    def saved(self):
        return self.user.get("/api/home").json()["drafts"][0]

    def test_encrypted_owner_only_with_receipt_and_no_resend(self):
        self.click.assert_not_called()
        self.fill.assert_not_called()
        self.assertEqual(self.other.post(self.path + "/prepare", json={}).status_code, 409)
        self.assertEqual(
            self.other.post(self.path + "/send", json=dict(FORM, proof=self.proof)).status_code, 409
        )
        self.assertEqual(self.send().json(), dict(result="submitted", reference="ABC-4242"))
        self.assertEqual(self.send().status_code, 409)
        self.click.assert_called_once()
        self.assertEqual(self.fill.call_args.args[2]["idNumber"], "8" * 9)
        self.assertEqual(self.saved()["body"], DRAFT["body"])
        self.assertEqual(self.saved()["state"], "submitted")
        self.assertFalse(self.saved()["can_prepare"])
        self.assertNotIn(FORM["email"], str(self.saved()))
        self.assertEqual(self.user.delete(self.path + "/tracking").status_code, 409)
        self.assertEqual(self.other.get("/api/home").json()["drafts"], [])
        with store.db() as db:
            subject, body = db.execute("SELECT subject,body FROM draft").fetchone()
            self.assertIsInstance(body, bytes)
            self.assertNotIn(DRAFT["body"].encode(), body)
            self.assertNotIn(DRAFT["subject"].encode(), subject)
            self.assertEqual(tickets.targets(db, self.uid), {"ABC-4242": self.key})

    def test_crash_after_click_never_retries(self):
        self.click.side_effect = TimeoutError()
        self.assertEqual(self.send().json(), dict(result="unknown"))
        cloud.initialize()
        self.assertEqual(self.saved()["delivery"], "unknown")
        self.assertIsNone(self.saved()["reference"])
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(self.user.post(self.path + "/prepare", json={}).status_code, 409)
        self.assertEqual(self.user.post("/api/drafts?draft_id=" + self.key, json=DRAFT).status_code, 404)
        self.click.assert_called_once()

    def test_confirmation_without_number_and_manual_reconciliation(self):
        self.click.return_value = ""
        self.assertEqual(self.send().json()["result"], "acknowledged")
        self.assertIsNone(self.saved()["state"])
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(
            self.user.post(
                self.path + "/tracking", json=dict(reference="REF-4242", state="submitted")
            ).status_code,
            200,
        )
        self.assertEqual(self.saved()["reference"], "REF-4242")
        self.assertEqual(self.send().status_code, 409)

    def test_consent_required_and_invalid_input_not_echoed(self):
        for invalid in (
            {"confirm": False},
            {"consent": False},
            {"email": "other@companion.invalid"},
            {"campus": "Not listed"},
            {"extras": {"bad": "unexpected"}},
        ):
            self.assertEqual(self.send(**invalid).status_code, 422)
        self.assertEqual(self.send(proof="X" * 80).status_code, 409)
        self.fill.assert_not_called()
        self.click.assert_not_called()

    def test_stale_consent_form_and_draft(self):
        self.model.return_value = dict(MODEL, topic="Changed")
        self.assertEqual(self.send().status_code, 409)
        self.model.return_value = MODEL
        self.user.post("/api/drafts?draft_id=" + self.key, json=dict(DRAFT, subject="Changed"))
        self.assertEqual(self.send().status_code, 409)
        self.fill.assert_not_called()
        self.click.assert_not_called()

    def test_preflight_failed_allows_correction_without_click(self):
        self.fill.side_effect = desk.FormChanged()
        self.assertEqual(self.send().status_code, 503)
        self.click.assert_not_called()
        self.assertTrue(self.saved()["can_prepare"])

    def test_attachment_only_after_consent_on_an_eligible_form(self):
        data = b"%PDF-" + b"x" * (desk.MAX_FILE - 5)
        attachment = dict(extension="pdf", content=base64.b64encode(data).decode(), confirmed=True)
        self.assertEqual(self.send(attachment=attachment).status_code, 422)
        self.model.return_value = dict(MODEL, attachments=dict(extensions=["pdf"], max_bytes=desk.MAX_FILE))
        self.proof = self.user.post(self.path + "/prepare", json={}).json()["proof"]
        for invalid in (
            {"extension": "doc"},
            {"confirmed": False},
            {"content": "@@@"},
            {"content": "ZmFrZQ=="},
            {"content": base64.b64encode(data + b"x").decode()},
        ):
            self.assertEqual(self.send(attachment=attachment | invalid).status_code, 422)
        self.fill.assert_not_called()
        self.click.assert_not_called()
        with patch.object(desk, "attach") as attach:
            self.assertEqual(self.send(attachment=attachment).status_code, 200)
            file = attach.call_args.args[1]
            self.assertEqual(file["name"], "attachment.pdf")
            self.assertEqual(file["buffer"], data)
        self.assertNotIn("attachment", self.fill.call_args.args[2])
        self.assertNotIn("attachment", self.saved())
        self.click.assert_called_once()

    def test_inbox_updates_are_scoped_deduplicated_and_encrypted(self):
        self.send()
        otherkey = self.other.post("/api/drafts", json=DRAFT).json()["id"]
        self.other.post(
            "/api/drafts/" + otherkey + "/tracking", json=dict(reference="ABC-4242", state="submitted")
        )
        records = [
            ("ABC-4242", "messages", "answered", "Private example reply"),
            ("ABC-4242", "portal", "processing", ""),
            ("BAD-1001", "messages", "closed", "other"),
        ]
        with store.db() as db:
            for _ in range(2):
                tickets.persist(db, self.uid, tickets.targets(db, self.uid), records)
            self.assertEqual(db.execute("SELECT count(*) FROM ticket_update").fetchone()[0], 2)
            self.assertFalse(
                any(b"Private example reply" in r[0] for r in db.execute("SELECT payload FROM ticket_update"))
            )
        self.assertEqual(len(self.saved()["history"]), 2)
        self.assertEqual(self.saved()["state"], "answered")
        self.assertNotIn("other", str(self.saved()["history"]))
        self.assertFalse(self.other.get("/api/home").json()["drafts"][0]["history"])
        token = self.user.post("/api/grants", json={}).json()["token"]
        auth = {"authorization": "Bearer " + token}
        answer = self.user.get("/api/agent/schedule", headers=auth)
        self.assertNotIn("Private example reply", answer.text)
        self.assertEqual(
            self.user.post(self.path + "/send", json=dict(FORM, proof=self.proof), headers=auth).status_code,
            403,
        )
        with store.db() as db:
            db.execute("DELETE FROM account WHERE id=?", (self.uid,))
            self.assertFalse(db.execute("SELECT 1 FROM ticket_update").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM dispatch").fetchone())

    def test_matching_is_explicit_and_unambiguous(self):
        wanted = {"ABC-4242": "a"}
        for text in (
            "קיבלנו את הודעתך",
            "ABC-4242",
            "פנייה מספר ABC-42421",
            "פנייה מספר ABC-4242 ומספר פנייה 12345",
        ):
            self.assertIsNone(tickets.match(text, wanted))
        for text in ("פנייה מספר ABC-4242", "מספר הפניה: abc-4242", "אסמכתה ABC-4242"):
            self.assertEqual(tickets.match(text, wanted), "ABC-4242")
        self.assertEqual(tickets.status_label("סטטוס: בטיפול"), "processing")
        self.assertIsNone(tickets.status_label("הבקשה טרם נסגרה"))

    def test_external_reply_only_on_owned_ticket_keeps_verified_reference(self):
        path = self.path + "/reply"
        reply = dict(channel="email", state="answered", reference="ABC-4242", body="Sample email reply")
        self.assertEqual(self.user.post(path, json=reply).status_code, 409)
        self.send()
        self.assertTrue(self.saved()["auto_tracking"])
        self.assertEqual(self.other.post(path, json=reply).status_code, 404)
        self.assertEqual(self.user.post(path, json=dict(reply, reference="")).status_code, 409)
        for invalid in ({"channel": "portal"}, {"body": "מספר פנייה REF-4567"}, {"body": "  "}):
            self.assertEqual(self.user.post(path, json=reply | invalid).status_code, 422)
        self.assertFalse(self.saved()["history"])
        for _ in range(2):
            self.assertEqual(self.user.post(path, json=reply).status_code, 200)
        row = self.saved()
        self.assertEqual((row["state"], row["reference"]), ("answered", "ABC-4242"))
        self.assertEqual(len(row["history"]), 1)
        self.assertEqual(row["history"][0]["source"], "manual-email")
        self.assertEqual(row["history"][0]["body"], reply["body"])
        with store.db() as db:
            encrypted = db.execute("SELECT payload FROM ticket_update").fetchone()[0]
            self.assertNotIn(reply["body"].encode(), encrypted)
        self.assertEqual(
            self.user.post(path, json=dict(reply, state="closed", channel="phone")).status_code, 200
        )
        self.assertFalse(self.saved()["auto_tracking"])
        self.assertEqual(self.send().status_code, 409)
        self.click.assert_called_once()

    def test_reply_before_receipt_survives_linking_but_not_reassignment(self):
        self.click.return_value = ""
        self.send()
        reply = dict(channel="app", state="answered", reference="", body="Example from the student app")
        self.assertEqual(self.user.post(self.path + "/reply", json=reply).status_code, 200)
        self.assertFalse(self.saved()["auto_tracking"])
        path = self.path + "/tracking"
        tracking = dict(reference="APP-4567", state="answered")
        for ref in ("APP-4567", "app-4567"):
            self.assertEqual(self.user.post(path, json=dict(tracking, reference=ref)).status_code, 200)
        self.assertTrue(self.saved()["auto_tracking"])
        self.assertEqual(self.user.post(path, json=dict(tracking, reference="OTH-5678")).status_code, 409)
        self.assertEqual(self.saved()["history"][0]["body"], reply["body"])
        self.assertEqual(self.user.post(self.path + "/reply", json=reply).status_code, 409)
        self.assertEqual(self.user.delete(path).status_code, 200)
        self.assertFalse(self.saved()["history"])
        self.assertEqual(self.send().status_code, 409)

    def test_portal_check_is_only_advertised_for_trackable_numbers(self):
        path = self.path + "/tracking"
        for ref, active in (("sample", False), ("123", True), ("CASE-4321", True)):
            self.assertEqual(
                self.user.post(path, json=dict(reference=ref, state="processing")).status_code, 200
            )
            self.assertEqual(self.saved()["auto_tracking"], active)

    def test_restricted_and_supported_categories(self):
        self.assertIsNone(desk.labels("shop"))
        self.assertIsNone(desk.labels("support:איפוס סיסמה"))
        self.assertIsNone(desk.labels("fees:הפסקת לימודים"))
        self.assertEqual(
            sum(bool(desk.labels(k + ":" + s)) for k, (_, items) in TOPICS.items() for s in items), 46
        )
        self.assertEqual(desk.labels("academic:בירור על המערכת")[1], "בירור לגבי מערכת הלימוד")

    def test_selected_email_is_a_preview_until_the_user_confirms(self):
        msg = EmailMessage()
        msg["From"] = "sample" + "@" + "reidman.co.il"
        msg["Subject"] = "מספר הפנייה CASE-345"
        msg.set_content("Example inbox response")
        data = {"content": base64.b64encode(msg.as_bytes()).decode()}
        path = self.path + "/email-preview"
        self.assertEqual(self.user.post(path, json=data).status_code, 404)
        self.click.return_value = ""
        self.send()
        self.assertEqual(self.other.post(path, json=data).status_code, 404)
        preview = self.user.post(path, json=data).json()
        self.assertEqual(preview["reference"], "CASE-345")
        self.assertFalse(self.saved()["reference"])
        self.assertFalse(self.saved()["history"])
        reply = dict(
            reference="",
            channel="email",
            body=preview["body"],
            link_reference=preview["reference"],
            state="answered",
        )
        self.assertEqual(self.user.post(self.path + "/reply", json=reply).status_code, 200)
        self.assertTrue(self.saved()["auto_tracking"])
        self.assertEqual(self.saved()["history"][0]["source"], "manual-email")
        self.assertEqual(self.saved()["reference"], "CASE-345")
        self.assertEqual(self.user.post(self.path + "/reply", json=reply).status_code, 409)
        self.click.assert_called_once()

    def test_sync_consumes_inbox_once_and_keeps_replies_out_of_coverage(self):
        from datetime import date

        self.send()

        def scan(browser, session, full):
            self.assertEqual(session["_tracking"], {"ABC-4242": self.key})
            replies = [("ABC-4242", "messages", "answered", "Private response")]
            return (
                {},
                [],
                0,
                date(2030, 1, 1),
                date(2030, 1, 8),
                dict(lessons=0, weeks=44, exams=0, course_issues=0, _inbox=(replies, 0)),
            )

        with (
            patch("playwright.sync_api.sync_playwright"),
            patch("app.campus.browser"),
            patch("app.campus.scan", side_effect=scan),
            store.db() as db,
        ):
            for _ in range(2):
                cloud.poll_portal(db, self.uid)
            status = cloud.status(db, self.uid)
            self.assertEqual(status["inbox"]["status"], "ok")
            self.assertNotIn("Private response", str(status))
            self.assertNotIn("_tracking", cloud.read(db, self.uid, "portal"))
        self.assertEqual(len(self.saved()["history"]), 1)

    def test_profile_removal_and_other_drafts_never_reuse_preview(self):
        alt = self.user.post("/api/drafts", json=DRAFT).json()["id"]
        self.assertEqual(
            self.user.post("/api/drafts/" + alt + "/send", json=dict(FORM, proof=self.proof)).status_code, 409
        )
        self.assertEqual(self.user.delete("/api/calendar/link/portal").status_code, 200)
        self.assertEqual(self.send().status_code, 409)
        self.fill.assert_not_called()
        self.click.assert_not_called()

    def test_matching_updated_draft_migration_does_not_lose_text(self):
        with store.db() as db:
            db.execute("UPDATE draft SET subject=?,body=? WHERE id=?", ("Legacy", "Example", self.key))
        cloud.initialize()
        cloud.initialize()
        self.assertEqual(self.saved()["body"], "Example")
        self.assertEqual(self.saved()["subject"], "Legacy")
        with store.db() as db:
            body = db.execute("SELECT body FROM draft WHERE id=?", (self.key,)).fetchone()[0]
            self.assertIsInstance(body, bytes)
            with self.assertRaises(ValueError):
                tickets.reveal(self.alt, self.key, "body", body)
