import json
import os
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from cryptography.fernet import Fernet

from app import campus, cloud, ingest, store, sync

FEED = (
    cloud.MOODLE
    + "?"
    + urlencode(dict(userid="7", authtoken="x" * 32, preset_what="all", preset_time="recentupcoming"))
)
ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:meeting
LAST-MODIFIED:20320401T080000Z
SUMMARY:Sample class
DTSTART:20320518T080000Z
DTEND:20320518T090000Z
STATUS:CONFIRMED
END:VEVENT
END:VCALENDAR"""


class Scheduler(unittest.TestCase):
    def test_separate_clocks_and_no_scan_time_drift(self):
        elapsed = 0
        calls = []
        stop = threading.Event()

        def run(*, portal, providers):
            nonlocal elapsed
            calls.append((elapsed, portal, providers))
            elapsed += 15

        def wait(seconds):
            nonlocal elapsed
            elapsed += seconds
            if elapsed > 3600 or len(calls) > 6:
                stop.set()
            return False

        with (
            patch.object(cloud.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(cloud, "cycle", side_effect=run),
            patch.object(cloud.WAKE, "wait", side_effect=wait),
        ):
            cloud.serve(stop)
        self.assertEqual(
            calls,
            [
                (0, True, True),
                (1200, True, False),
                (1800, False, True),
                (2400, True, False),
                (3600, True, True),
            ],
        )

    def test_manual_request_checks_all_sources_and_stop_does_not_trigger_a_scan(self):
        stop = threading.Event()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                stop.set()
            return True

        with (
            patch.object(cloud.time, "monotonic", return_value=100),
            patch.object(cloud, "cycle") as run,
            patch.object(cloud.WAKE, "wait", side_effect=wait),
        ):
            cloud.serve(stop)
        self.assertEqual(waits, [1200, 1200])
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs, dict(portal=True, providers=True))


class Worker(unittest.TestCase):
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
            json.dumps({"web": dict(client_id="example", client_secret="fictional")})
        )
        store.init()
        cloud.initialize()
        self.google = {}
        self.writes = []
        self.feed = ICS
        self.person = "calendar"
        with store.db() as conn:
            self.uid = store.create(conn)
            conn.execute("INSERT INTO sync_profile VALUES(?,?)", (self.uid, store.digest(self.person)))
            cloud.save(conn, self.uid, "moodle", dict(url=FEED, kind="lesson"))
            cloud.save(conn, self.uid, "google", "opaque")
        self.enterContext(patch.object(cloud, "request", side_effect=self.net))

    def net(self, url, method=None, etag=None, body=None, **kwargs):
        if url == FEED:
            return self.feed
        if url == cloud.TOKEN:
            return dict(access_token="sample", refresh_token="renewed")
        if url == cloud.USERINFO:
            return dict(email_verified=True, email=self.person)
        if url.startswith(cloud.EVENTS + "?"):
            return dict(items=list(self.google.values()))
        if not method:
            raise urllib.error.HTTPError(url, 410, "gone", None, None)
        if method == "POST":
            key = body["id"]
            self.assertNotIn(key, self.google)
            self.google[key] = dict(
                id=key,
                organizer={"self": True},
                status="confirmed",
                etag="one",
                **{k: v for k, v in body.items() if k != "id"},
            )
        else:
            key = url.split("/")[-1]
            self.assertEqual(etag, self.google[key]["etag"])
            if method == "DELETE":
                del self.google[key]
            else:
                self.google[key].update(body, etag="two")
        self.writes.append(method)
        return {}

    def test_portal_only_pushes_changes_and_leaves_provider_schedule_independent(self):
        with (
            patch.object(cloud, "poll_portal", side_effect=[None, False, True]) as portal,
            patch.object(cloud, "run_google", return_value=0) as google,
            patch.object(cloud, "run_feed", return_value=0) as feed,
        ):
            cloud.cycle(providers=False)
            cloud.cycle(providers=False)
            google.assert_not_called()
            cloud.cycle(providers=False)
            google.assert_called_once()
            feed.assert_not_called()
            cloud.cycle(portal=False)
            self.assertEqual(google.call_count, 2)
            feed.assert_called_once()
            self.assertEqual(portal.call_count, 3)

    def test_cycle_create_repeat_move_omission_cancel(self):
        cloud.cycle()
        event = next(iter(self.google.values()))
        self.assertEqual(event["visibility"], "default")
        del event["visibility"]
        cloud.cycle()
        self.assertEqual(self.writes, ["POST"])
        original = list(self.google)
        self.feed = ICS.replace("0518", "0519").replace("0401", "0402")
        cloud.cycle()
        self.assertEqual(list(self.google), original)
        self.assertEqual(self.writes, ["POST", "PATCH"])
        self.assertEqual(self.google[original[0]]["visibility"], "default")
        self.feed = "BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR"
        cloud.cycle()
        self.assertEqual(list(self.google), original)
        self.feed = ICS.replace("0401", "0403").replace("CONFIRMED", "CANCELLED")
        cloud.cycle()
        cloud.cycle()
        self.assertEqual(self.writes, ["POST", "PATCH", "DELETE"])
        with store.db() as conn:
            self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "ok")
            self.assertEqual(cloud.read(conn, self.uid, "google"), "renewed")
            self.assertIsNone(sync.events(conn, self.uid)[0]["pending"])
            self.assertNotIn(FEED, json.dumps(cloud.status(conn, self.uid)))
            self.assertNotIn(
                FEED.encode(), conn.execute("SELECT data FROM integration WHERE name='moodle'").fetchone()[0]
            )

    def prepare_portal(self, *results):
        self.enterContext(patch("playwright.sync_api.sync_playwright"))
        self.enterContext(patch.object(campus, "browser"))
        self.enterContext(patch.object(campus, "fresh"))
        self.enterContext(patch.object(campus, "open_portal"))
        self.enterContext(patch.object(campus, "snapshot", return_value=dict(session="renewed")))
        self.scan = self.enterContext(patch.object(campus, "scan", side_effect=results))
        self.login = self.enterContext(patch.object(campus, "sign_in"))
        self.conn = self.enterContext(store.db())
        self.saved = dict(
            session="old",
            credentials=dict(username="example", password="fictional"),
            last_full=store.now(),
            coverage=dict(full_weeks=44),
        )
        cloud.save(self.conn, self.uid, "portal", self.saved)
        self.conn.commit()

    def test_expiry_reauth_rescans_and_reuses_new_session(self):
        from datetime import date

        stats = dict(lessons=0, exams=0, weeks=44, course_issues=0)
        result = (dict(session="current"), [], 0, date(2032, 1, 1), date(2032, 2, 1), stats)
        self.prepare_portal(campus.SignInRequired(), result, result)
        cloud.poll_portal(self.conn, self.uid)
        cloud.poll_portal(self.conn, self.uid)
        self.login.assert_called_once()
        self.assertEqual([args.args[2] for args in self.scan.call_args_list], [False, True, False])
        self.assertEqual(self.scan.call_args.args[1]["session"], "current")
        self.assertEqual(cloud.status(self.conn, self.uid)["portal"]["status"], "ok")
        self.assertNotIn("fictional", json.dumps(cloud.status(self.conn, self.uid)))
        self.assertNotIn("blocked", cloud.read(self.conn, self.uid, "portal"))

    def test_unsuccessful_challenge_pauses_until_requested(self):
        self.prepare_portal(campus.SignInRequired(), campus.SignInRequired())

        def unsuccessful(page, credentials, ask, before_submit):
            before_submit()
            raise campus.SignInRequired()

        self.login.side_effect = unsuccessful
        cloud.poll_portal(self.conn, self.uid)
        cloud.poll_portal(self.conn, self.uid)
        self.login.assert_called_once()
        self.assertEqual(cloud.read(self.conn, self.uid, "portal"), dict(self.saved, blocked=True))
        self.assertTrue(cloud.status(self.conn, self.uid)["retry_login"])
        cloud.RETRY.add(self.uid)
        cloud.poll_portal(self.conn, self.uid)
        self.assertEqual(self.login.call_count, 2)
        self.assertNotIn(self.uid, cloud.RETRY)

    def test_failure_loading_form_does_not_disable_next_attempt(self):
        self.prepare_portal(campus.SignInRequired(), campus.SignInRequired())
        self.login.side_effect = TimeoutError()
        cloud.poll_portal(self.conn, self.uid)
        cloud.poll_portal(self.conn, self.uid)
        self.assertEqual(self.login.call_count, 2)
        self.assertNotIn("blocked", cloud.read(self.conn, self.uid, "portal"))
        self.assertFalse(cloud.status(self.conn, self.uid)["retry_login"])

    def test_expired_challenge_does_not_refresh_last_success_or_resend(self):
        self.prepare_portal(campus.SignInRequired())
        self.saved["coverage"]["last_success"] = store.now() - 3600
        cloud.save(self.conn, self.uid, "portal", self.saved)
        self.conn.commit()

        def expire(page, credentials, ask, before_submit):
            before_submit()
            ask()

        self.login.side_effect = expire
        with patch.object(cloud, "CODE_WINDOW", 0), patch("builtins.print") as notices:
            cloud.poll_portal(self.conn, self.uid)
        messages = [call.args for call in notices.call_args_list]
        self.assertIn(("Portal verification code requested.",), messages)
        self.assertIn(("Portal verification window expired.",), messages)
        self.assertNotIn(("Portal scan completed.",), messages)
        self.assertNotIn(self.uid, str(messages))
        self.assertNotIn("fictional", str(messages))
        before = cloud.status(self.conn, self.uid)
        self.assertEqual(before["portal"]["status"], "reauth")
        self.assertTrue(before["retry_login"])
        self.assertFalse(before["challenge"])
        self.assertNotIn("challenge_until", before)
        self.assertEqual(before["portal"]["last_success"], self.saved["coverage"]["last_success"])
        with patch.object(store, "now", return_value=store.now() + 1800):
            cloud.poll_portal(self.conn, self.uid)
        self.assertEqual(cloud.status(self.conn, self.uid)["portal"], before["portal"])
        self.login.assert_called_once()

    def test_restart_with_interrupted_sign_in_requires_explicit_retry(self):
        self.prepare_portal()
        cloud.save(self.conn, self.uid, "portal", dict(self.saved, blocked=True), "otp")
        self.conn.commit()
        cloud.poll_portal(self.conn, self.uid)
        state = cloud.status(self.conn, self.uid)
        self.assertEqual(state["portal"]["status"], "reauth")
        self.assertTrue(state["retry_login"])
        self.assertFalse(state["challenge"])
        self.login.assert_not_called()

    def test_portal_outage_never_submits_credentials(self):
        self.prepare_portal(TimeoutError())
        cloud.poll_portal(self.conn, self.uid)
        self.login.assert_not_called()
        self.assertEqual(cloud.read(self.conn, self.uid, "portal"), self.saved)
        self.assertEqual(cloud.status(self.conn, self.uid)["portal"]["status"], "error")

    def legacy_event(self):
        cloud.cycle()
        event = next(iter(self.google.values()))
        event["visibility"] = "private"
        old = sync.fingerprint(sync.observed(cloud.event(event)))
        with store.db() as conn:
            conn.execute("UPDATE sync_link SET previous=? WHERE remote=?", (old, event["id"]))
        self.writes.clear()
        cloud.request.reset_mock()
        return event

    def test_private_upgrade_is_conditional_minimal_and_idempotent(self):
        event = self.legacy_event()
        original = dict(event)
        cloud.cycle()
        self.assertEqual(self.writes, ["PATCH"])
        (patch_call,) = [c for c in cloud.request.call_args_list if c.kwargs.get("method") == "PATCH"]
        self.assertEqual(patch_call.args[0], cloud.EVENTS + "/" + original["id"])
        self.assertEqual(patch_call.kwargs["etag"], original["etag"])
        self.assertEqual(patch_call.kwargs["body"], {"visibility": "default"})
        self.assertEqual(event, dict(original, visibility="default", etag="two"))
        del event["visibility"]
        cloud.cycle()
        self.assertEqual(self.writes, ["PATCH"])
        with store.db() as conn:
            self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "ok")
            self.assertIsNone(sync.events(conn, self.uid)[0]["pending"])

    def test_already_default_retires_old_fingerprint_and_respects_new_private_edit(self):
        event = self.legacy_event()
        del event["visibility"]
        cloud.cycle()
        with store.db() as conn:
            (row,) = sync.events(conn, self.uid)
            self.assertEqual(row["previous"], sync.fingerprint(sync.payload(row)))
            self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "ok")
        event["visibility"] = "private"
        cloud.cycle()
        self.assertFalse(self.writes)
        self.assertEqual(event["visibility"], "private")
        with store.db() as conn:
            self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "review")

    def test_private_upgrade_skips_changed_or_unowned_events(self):
        event = self.legacy_event()
        original = dict(event)
        for change in (
            {"summary": "Edited title"},
            {"organizer": {"self": False}},
            {"attendees": [{"self": False}]},
            {"visibility": "confidential"},
            {"description": ""},
            {"locked": True},
        ):
            with self.subTest(change=change):
                self.google[event["id"]] = {**original, **change}
                cloud.cycle()
                self.assertFalse(self.writes)
                with store.db() as conn:
                    self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "review")

    def test_wrong_account_and_user_edit(self):
        self.person = "other"
        cloud.cycle()
        self.assertFalse(self.writes)
        with store.db() as conn:
            self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "reauth")
        self.person = "calendar"
        cloud.cycle()
        next(iter(self.google.values()))["summary"] = "My edit"
        self.feed = ICS.replace("0401", "0404").replace("CONFIRMED", "CANCELLED")
        cloud.cycle()
        with store.db() as conn:
            self.assertEqual(cloud.status(conn, self.uid)["google"]["status"], "review")
        self.assertEqual(self.writes, ["POST"])

    def test_app_preview_and_cross_source_duplicate(self):
        rows, _ = ingest.parse(ICS, "app", self.uid, "lesson", versions=True)
        with store.db() as conn:
            self.assertEqual(cloud.stage(conn, self.uid, rows, False)[0]["action"], "create")
            self.assertEqual(sync.events(conn, self.uid), [])
            cloud.stage(conn, self.uid, rows, True)
        cloud.cycle()
        with store.db() as conn:
            self.assertEqual(len(sync.events(conn, self.uid)), 1)
            self.assertEqual(cloud.status(conn, self.uid)["moodle"]["issues"], 1)

    def test_consent_binding_and_replay(self):
        with store.db() as conn:
            state, url = cloud.begin(conn, self.uid)
            self.assertIn("access_type=offline", url)
            self.assertNotIn("fictional", url)
            with self.assertRaises(ValueError):
                cloud.finish(conn, state, "wrong", "sample")
            conn.commit()
            cloud.finish(conn, state, state, "sample")
            with self.assertRaises(ValueError):
                cloud.finish(conn, state, state, "sample")

    def test_restricted_url_and_missing_version(self):
        for url in (
            FEED.replace("https:", "http:"),
            FEED.replace(".il/", ".il.example.org/"),
            FEED + "#x",
            cloud.MOODLE,
        ):
            with self.assertRaises(ValueError):
                cloud.moodle_url(url)
        cloud.cycle()
        self.feed = ICS.replace("LAST-MODIFIED:20320401T080000Z\n", "").replace("CONFIRMED", "CANCELLED")
        cloud.cycle()
        self.assertEqual(self.writes, ["POST"])

    def test_bootstrap_is_bound_and_write_once(self):
        root = Path(os.environ["CONFIG_DIR"])
        (root / "google.json").unlink()
        boot = root / "google-bootstrap"
        public = "1-example.apps.googleusercontent.com"
        secret = "fictional" * 4
        with store.db() as conn:
            boot.write_text("wrong " + public)
            with self.assertRaises(ValueError):
                cloud.setup(conn, self.uid, secret)
            conn.rollback()
            boot.write_text(store.digest(self.person) + " " + public)
            cloud.setup(conn, self.uid, secret)
            conn.commit()
            self.assertNotIn(secret, json.dumps(cloud.status(conn, self.uid)))
            self.assertEqual(cloud.client(conn, self.uid)["client_id"], public)
            with self.assertRaises(ValueError):
                cloud.setup(conn, self.uid, secret)

    def test_redirect_allowlist(self):
        with store.db() as conn:
            with self.assertRaises(ValueError):
                cloud.begin(conn, self.uid, "https://other.invalid")
            with patch.dict(os.environ, RECOVERY_ORIGIN="https://backup.invalid:8443"):
                state, url = cloud.begin(conn, self.uid, "https://backup.invalid:8443")
                self.assertIn("backup.invalid%3A8443", url)
                conn.commit()
                cloud.finish(conn, state, state, "example")
                self.assertIn(
                    "https://backup.invalid:8443/api/calendar/google/callback",
                    cloud.request.call_args_list[0].kwargs["fields"].values(),
                )

    def test_disabled_profile(self):
        with store.db() as conn:
            conn.execute("UPDATE account SET active=0")
        cloud.cycle()
        self.assertFalse(self.writes)
        self.assertFalse(cloud.request.called)

    def test_mixed_feed(self):
        for title, kind in (
            ("מבחן מעשי", "exam"),
            ("מועד הגשה", "deadline"),
            ("שיעור ראשון", "lesson"),
            ("שיעור הכנה למבחן", None),
            ("עדכון לוח", None),
            ("מבחן בוטל", None),
        ):
            rows, skipped = ingest.parse(
                ICS.replace("Sample class", title), "moodle", self.uid, "auto", versions=True
            )
            self.assertEqual(skipped, int(kind is None))
            self.assertEqual(rows[0]["kind"] if rows else None, kind)
