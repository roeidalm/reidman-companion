import os
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from app import campus, cloud, scheduling, store


class Scheduling(unittest.TestCase):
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
        self.clock = 1000000
        self.enterContext(patch.object(store, "now", side_effect=lambda: self.clock))
        self.enterContext(patch("playwright.sync_api.sync_playwright"))
        self.enterContext(patch.object(campus, "browser"))
        self.scan = self.enterContext(patch.object(campus, "scan", side_effect=self.success))
        self.enterContext(patch.object(cloud, "run_google", return_value=0))
        self.enterContext(patch.object(cloud, "run_feed", return_value=0))
        store.init()
        cloud.initialize()
        self.scheduler = scheduling.Scheduler()
        with store.db() as c:
            self.a, self.b = store.create(c), store.create(c)
            for uid in (self.a, self.b):
                c.execute("INSERT INTO sync_profile VALUES(?,?)", (uid, store.digest(uid)))
                cloud.save(c, uid, "portal", dict(last_full=self.clock, session="sample"))
                for name in ("google", "moodle"):
                    cloud.save(c, uid, name, "opaque")

    def success(self, *args):
        return ({}, [], 0, date(2032, 1, 1), date(2032, 2, 1), dict(lessons=0, exams=0, weeks=3))

    def batch(self):
        jobs, _ = self.scheduler.reserve()
        for uid, names in jobs:
            self.scheduler.execute(cloud.sync_account, uid, names)
        self.assertFalse(self.scheduler.backoff)
        return {uid: names - {"worker"} for uid, names in jobs if names - {"worker"}}

    def status(self, uid):
        with store.db() as c:
            return cloud.status(c, uid)["portal"]

    def test_activity_moves_only_owners_deadline_and_survives_restart(self):
        self.assertEqual(len(self.batch()), 2)
        self.clock += 1110
        self.scheduler.request(self.a)
        self.scheduler.request(self.a)
        self.assertEqual(self.batch(), {self.a: scheduling.SOURCES})
        self.assertEqual(self.status(self.a)["next_check"], self.clock + 1200)
        self.assertEqual(self.status(self.b)["next_check"], self.clock + 90)
        cloud.initialize()
        self.scheduler = scheduling.Scheduler()
        self.clock += 90
        self.assertEqual(self.batch(), {self.b: {"portal"}})
        self.clock += 600
        self.assertEqual(self.batch(), {self.b: {"google", "moodle"}})
        self.clock += 510
        self.assertEqual(self.batch(), {self.a: {"portal"}})
        self.assertEqual(self.scan.call_count, 5)

    def test_cached_reads_and_other_sources_do_not_count(self):
        self.batch()
        due = self.status(self.a)["next_check"]
        self.clock += 1100
        self.scheduler.request(self.a, {"google"}, changed=True)
        self.assertEqual(self.batch(), {self.a: {"google"}})
        self.assertEqual(self.status(self.a)["next_check"], due)
        self.clock += 100
        self.assertEqual(self.batch(), {self.a: {"portal"}, self.b: {"portal"}})

    def test_failure_does_not_buy_another_twenty_minutes(self):
        self.batch()
        old = self.status(self.a)
        self.clock += 1180
        self.scan.side_effect = TimeoutError()
        self.scheduler.request(self.a)
        self.batch()
        new = self.status(self.a)
        self.assertEqual(new["last_success"], old["last_success"])
        self.assertEqual(new["next_check"], old["next_check"])
        self.clock += 20
        self.assertEqual(len(self.batch()), 2)
        self.assertEqual(self.status(self.a)["next_check"], self.clock + 300)
        self.assertEqual(self.batch(), {})

    def test_scan_time_does_not_accumulate_and_no_replay_after_downtime(self):
        def slow(*args):
            self.clock += 15
            return self.success()

        self.scan.side_effect = slow
        self.batch()
        self.assertEqual(self.status(self.a)["next_check"], self.status(self.a)["checked"] + 1185)
        self.clock += 7200
        self.assertEqual(len(self.batch()), 2)
        self.assertEqual(self.batch(), {})
        self.assertEqual(self.scan.call_count, 4)

    def test_waiting_for_a_code_does_not_block_a_second_account(self):
        waiting = threading.Event()
        finished = threading.Event()
        stop = threading.Event()

        def run(uid, names):
            if uid == self.a:
                with scheduling.account_lock(uid), store.db() as c:
                    waiting.set()
                    cloud.challenge(c, uid)
            else:
                waiting.wait(2)
                cloud.sync_account(uid, names)
                finished.set()

        with patch.object(cloud, "CODE_WINDOW", 4):
            t = threading.Thread(target=self.scheduler.serve, args=(stop, run), daemon=True)
            t.start()
            try:
                self.assertTrue(finished.wait(3))
                self.assertEqual(self.status(self.b)["status"], "ok")
                self.assertEqual(self.status(self.a)["status"], "otp")
                self.assertFalse(self.scheduler.request(self.a))
                self.assertTrue(self.scheduler.request(self.a, {"google"}, changed=True))
                self.assertEqual(self.scheduler.pending[self.a], {"google"})
            finally:
                stop.set()
                self.scheduler.wake.set()
                t.join(2)
                cloud.submit_code(self.a, "sample")
                with scheduling.account_lock(self.a):
                    pass

    def test_blocked_and_disabled_accounts_never_start_a_scan(self):
        with store.db() as c:
            cloud.save(c, self.a, "portal", dict(blocked=True), "otp")
            c.execute("UPDATE account SET active=0 WHERE id=?", (self.b,))
        self.scheduler.request(self.b)
        self.assertEqual(list(self.batch()), [self.a])
        self.assertEqual(self.status(self.a)["status"], "reauth")
        self.clock += 3600
        self.assertNotIn("portal", self.batch()[self.a])
        self.scan.assert_not_called()

    def test_shutdown_never_launches_a_new_scan(self):
        stop = threading.Event()
        stop.set()
        self.scheduler.serve(stop, cloud.sync_account)
        self.scan.assert_not_called()

    def test_migration_keeps_existing_portal_state_and_skips_fresh_sources(self):
        self.batch()
        with store.db() as c:
            c.execute("ALTER TABLE integration DROP COLUMN next_check")
        cloud.initialize()
        self.assertEqual(self.batch(), {})
        self.assertEqual(self.status(self.a)["next_check"], self.clock + 1080)
        self.clock += 1080
        self.assertEqual(self.batch(), {self.a: {"portal"}, self.b: {"portal"}})
        self.assertEqual(self.status(self.a)["next_check"], self.clock + 1200)
        with store.db() as c:
            self.assertEqual(c.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_one_account_only_gets_one_portal_job_per_request_batch(self):
        self.batch()
        self.clock += 1100
        for _ in range(3):
            self.scheduler.request(self.a, {"portal"})
        self.assertEqual(self.batch(), {self.a: {"portal"}})
        self.clock += 100
        self.assertEqual(self.batch(), {self.b: {"portal"}})
        self.clock += 600
        self.assertEqual(self.batch(), {self.a: {"google", "moodle"}, self.b: {"google", "moodle"}})
        self.assertEqual(self.scan.call_count, 4)

    def test_trusted_refresh_survives_restart_and_preserves_grants(self):
        from app import admin

        self.batch()
        self.clock += 1000
        with store.db() as c:
            store.grant(c, self.a, "session", 3600)
            c.execute("UPDATE account SET active=0 WHERE id=?", (self.b,))
            self.assertFalse(scheduling.request_portal(c, self.b))
        with patch("sys.argv", ["admin", "refresh", self.a]):
            admin.main()
            admin.main()
        self.scheduler = scheduling.Scheduler()
        self.assertEqual(self.batch(), {self.a: {"portal"}})
        self.assertEqual(self.status(self.a)["next_check"], self.clock + 1200)
        with store.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM grant_key").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT count(*) FROM portal_request").fetchone()[0], 0)
            cloud.report(c, self.a, "portal", "reauth")
            self.assertFalse(scheduling.request_portal(c, self.a))
        self.assertFalse(self.batch())

    def test_old_operator_request_is_not_replayed_after_downtime(self):
        self.batch()
        with store.db() as c:
            self.assertTrue(scheduling.request_portal(c, self.a))
        self.clock += 301
        self.assertFalse(self.batch())
