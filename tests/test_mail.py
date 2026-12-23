"""Deterministic, offline Gmail fixtures. No mailbox or student data."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet

from app import cloud, mail, main, scheduling, store, tickets

REF = "CASE-234"
SUBJECT = "מענה לפנייה מספר " + REF


def message(subject=SUBJECT, domain="reidman.co.il", text="Sample answer", auth="pass"):
    headers = [
        dict(name="From", value="example" + "@" + domain),
        dict(name="Subject", value=subject),
        dict(name="Authentication-Results", value=f"mx.google.com; dmarc={auth} header.from={domain};"),
    ]
    body = dict(data=base64.urlsafe_b64encode(text.encode()).decode())
    return dict(id="m1", payload=dict(headers=headers, mimeType="text/plain", body=body))


class MailReader(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                DATA_DIR=root,
                CONFIG_DIR=root,
                CLOUD_SYNC="1",
                PUBLIC_ORIGIN="https://example.invalid",
            )
        )
        Path(root, "key").write_bytes(Fernet.generate_key())
        Path(root, "google.json").write_text(
            json.dumps({"web": {"client_id": "test", "client_secret": "fictional"}})
        )
        self.scheduler = self.enterContext(patch.object(cloud, "SCHEDULE", scheduling.Scheduler()))
        store.init()
        cloud.initialize()
        self.account = "sample@companion.invalid"
        with store.db() as db:
            self.uid = store.create(db)
            db.execute("INSERT INTO sync_profile VALUES(?,?)", (self.uid, store.digest(self.account)))
            cloud.save(db, self.uid, "google", "other-grant")
            self.key = main.save(
                main.Draft(category="academic", subject="Test", body="sample"), None, {"id": self.uid}, db
            )["id"]
            db.commit()
            main.track(self.key, main.Tracking(reference=REF, state="submitted"), {"id": self.uid}, db)
        self.messages = {"m1": message()}
        self.net = self.enterContext(patch.object(cloud, "request", side_effect=self.request))

    def request(self, url, **kwargs):
        if url == cloud.TOKEN:
            return dict(access_token="access", refresh_token="test-refresh", scope=mail.SCOPE)
        self.assertEqual(kwargs, {"token": "access"})
        if url == cloud.USERINFO:
            return dict(email=self.account, email_verified=True)
        if url == mail.API + "/profile?fields=emailAddress":
            return dict(emailAddress=self.account)
        if url.startswith(mail.API + "/messages?"):
            query = parse_qs(urlsplit(url).query)["q"][0]
            self.assertIn("from:reidman.co.il", query)
            self.assertIn(REF, query)
            return dict(messages=[dict(id=k) for k in self.messages])
        self.assertTrue(url.startswith(mail.API + "/messages/"))
        entry = self.messages[urlsplit(url).path.split("/")[-1]]
        if "format=metadata" in url:
            return dict(payload=dict(headers=entry["payload"]["headers"]))
        return entry

    def authorize(self, db):
        state, url = cloud.begin(db, self.uid, provider="gmail")
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["scope"], ["openid email " + mail.SCOPE])
        self.assertEqual(params["include_granted_scopes"], ["false"])
        db.commit()
        cloud.finish(db, state, state, "fictional")
        self.assertEqual(self.scheduler.pending[self.uid], {"gmail"})
        self.assertEqual(cloud.read(db, self.uid, "google"), "other-grant")
        self.assertNotIn("test-refresh", str(cloud.status(db, self.uid)))

    def test_opt_in_read_once_survives_restart_disconnect_separate_from_calendar(self):
        with store.db() as db:
            self.authorize(db)
        self.messages["m2"] = message(subject="מספר פנייה CASE-567")
        for _ in range(2):
            cloud.sync_account(self.uid, {"gmail"})
            cloud.initialize()
        self.assertEqual(sum("format=full" in call.args[0] for call in self.net.call_args_list), 1)
        with store.db() as db:
            row = tickets.listing(db, self.uid)[0]
            self.assertEqual(row["state"], "answered")
            self.assertEqual(len(row["history"]), 1)
            self.assertEqual(row["history"][0]["source"], "gmail")
            self.assertEqual(row["history"][0]["body"], "Sample answer")
            self.assertNotIn(b"Sample answer", db.execute("select payload from ticket_update").fetchone()[0])
            self.assertNotIn("Sample answer", str(cloud.status(db, self.uid)))
            self.assertEqual(cloud.status(db, self.uid)["gmail"]["status"], "ok")
            main.unlink("gmail", self.uid, db)
            self.assertFalse(cloud.read(db, self.uid, "gmail"))
            self.assertEqual(cloud.read(db, self.uid, "google"), "other-grant")

    def test_no_mail_access_without_grant_or_without_trackable_cases(self):
        cloud.sync_account(self.uid, {"gmail"})
        self.net.assert_not_called()
        with store.db() as db:
            self.authorize(db)
            db.execute("UPDATE ticket SET state='closed'")
        self.net.reset_mock()
        cloud.sync_account(self.uid, {"gmail"})
        self.net.assert_not_called()

    def test_deny_wrong_identity_and_missing_scope(self):
        for wrong in ("identity", "scope"):
            with store.db() as db:
                state, _ = cloud.begin(db, self.uid, provider="gmail")
                db.commit()
                if wrong == "identity":
                    self.account = "other@companion.invalid"
                else:
                    self.account = "sample@companion.invalid"
                    self.net.side_effect = [
                        dict(access_token="x", refresh_token="r", scope=cloud.SCOPE),
                        dict(email_verified=True, email=self.account),
                    ]
                with self.assertRaises(cloud.Reconnect):
                    cloud.finish(db, state, state, "test")
                self.assertFalse(cloud.read(db, self.uid, "gmail"))
                self.assertEqual(cloud.read(db, self.uid, "google"), "other-grant")

    def test_expired_grant_pauses_background_reads_for_this_source(self):
        with store.db() as db:
            self.authorize(db)
        self.net.side_effect = cloud.Reconnect()
        cloud.sync_account(self.uid, {"gmail"})
        with store.db() as db:
            self.assertEqual(cloud.status(db, self.uid)["gmail"]["status"], "reauth")
            db.execute("UPDATE integration SET next_check=0 WHERE name='gmail'")
        jobs, _ = scheduling.Scheduler().reserve()
        self.assertTrue(all("gmail" not in names for _, names in jobs))
        self.assertTrue(any("google" in names for _, names in jobs))
        self.net.reset_mock()
        cloud.sync_account(self.uid, {"gmail"})
        self.net.assert_not_called()

    def test_mail_scans_continue_to_next_page_after_restart(self):
        with store.db() as db:
            self.authorize(db)

        def paged(url, **kwargs):
            if url.startswith(mail.API + "/messages?") and "pageToken=" not in url:
                return {"nextPageToken": "sample-page"}
            return self.request(url, **kwargs)

        self.net.side_effect = paged
        cloud.sync_account(self.uid, {"gmail"})
        with store.db() as db:
            self.assertEqual(cloud.status(db, self.uid)["gmail"]["status"], "review")
            self.assertFalse(tickets.listing(db, self.uid)[0]["history"])
        cloud.initialize()
        cloud.sync_account(self.uid, {"gmail"})
        with store.db() as db:
            self.assertEqual(len(tickets.listing(db, self.uid)[0]["history"]), 1)
            self.assertFalse(cloud.read(db, self.uid, "gmail")["pages"])

    def test_only_verified_single_references_and_plain_text(self):
        wanted = {REF: "key"}
        for msg in (
            message(domain="reidman.co.il.example.invalid"),
            message(auth="fail"),
            message(subject=SUBJECT + " קוד אימות"),
            message(subject=SUBJECT + " מספר פנייה CASE-235"),
            message(subject=REF),
            dict(message(), labelIds=["SPAM"]),
        ):
            self.assertIsNone(mail.identify(msg, wanted))
        match = mail.identify(message(), wanted)
        self.assertEqual(match, (REF, SUBJECT))
        for body in ("קוד האימות שלך", "אסמכתה CASE-235"):
            self.assertIsNone(mail.reply(message(text=body), wanted, match))
        msg = message(
            text="<head>head</head><p>Visible</p><script>hidden</script><blockquote>quoted</blockquote>"
        )
        msg["payload"]["mimeType"] = "text/html"
        self.assertEqual(mail.reply(msg, wanted, match)[3], "Visible")
        msg["payload"]["filename"] = "private.html"
        self.assertIsNone(mail.reply(msg, wanted, match))
