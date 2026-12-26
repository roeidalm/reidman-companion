"""Renewal, expiry, crash recovery and revocation with isolated cloud storage."""

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import admin, agent_keys, cloud, store
from app.main import app


def hashes(keys):
    return {area: store.digest(value) for area, value in keys.items()}


class KeyHandoff(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        origin = "https://companion.invalid"
        self.enterContext(
            patch.dict(
                os.environ,
                DATA_DIR=root,
                CONFIG_DIR=root,
                CLOUD_SYNC="1",
                PUBLIC_ORIGIN=origin,
                LOCAL_HTTP="0",
            )
        )
        Path(root, "key").write_bytes(Fernet.generate_key())
        self.enterContext(patch.object(cloud, "serve"))
        self.clock = self.enterContext(patch.object(store, "now", return_value=store.now()))
        self.web = self.enterContext(
            TestClient(app, base_url=origin, headers={"X-Companion": "1", "Content-Type": "application/json"})
        )
        with store.db() as db:
            self.uid = store.create(db)
            self.other = store.create(db)
            for uid in (self.uid, self.other):
                db.execute("INSERT INTO sync_profile VALUES(?,?)", (uid, store.digest(uid)))
            invite = store.grant(db, self.uid, "invite", 600)
        self.assertTrue(self.web.post("/api/login", json={"code": invite}).is_success)
        self.keys = {
            a: self.web.post(
                "/api/grants", json=dict(label="Sample / " + a, category=c, minutes=1440)
            ).json()["token"]
            for a, c in agent_keys.AREAS.items()
        }
        self.ids = {a: d[:24] for a, d in hashes(self.keys).items()}

    def step(self, mode, keys=None, client="Sample"):
        with store.db() as db:
            return agent_keys.handoff(
                db,
                mode,
                dict(client=client, ids=self.ids, digests=hashes(self.keys if keys is None else keys)),
            )

    def status(self, keys, area="schedule", target=None):
        return self.web.get(
            "/api/agent/" + (target or area), headers={"authorization": "Bearer " + keys[area]}
        ).status_code

    def test_renewal_survives_expiry_and_does_not_expand_access(self):
        self.step("adopt")
        self.assertEqual(self.status(self.keys), 200)
        fresh = self.step("rotate")["keys"]
        self.step("confirm", fresh)
        self.clock.return_value += agent_keys.OVERLAP
        for area in self.keys:
            self.assertEqual(self.status(self.keys, area), 401)
            self.assertEqual(self.status(fresh, area), 200)
            self.assertEqual(self.status(fresh, area, "health" if area != "health" else "courses"), 403)
        self.assertFalse(self.step("rotate", fresh)["keys"])
        self.clock.return_value += agent_keys.LIFETIME - agent_keys.RENEW_BEFORE
        second = self.step("rotate", fresh)["keys"]
        self.assertEqual(second.keys(), fresh.keys())
        self.step("confirm", second)
        self.clock.return_value += agent_keys.RENEW_BEFORE
        self.assertEqual(self.status(fresh), 401)
        self.assertEqual(self.status(second), 200)
        self.clock.return_value += agent_keys.LIFETIME * 2
        self.assertEqual(self.status(second), 401)
        recovered = self.step("rotate", second)["keys"]
        self.assertEqual(self.status(second), 401)
        self.assertEqual(self.status(recovered), 200)

    def test_explicit_second_grant_set_does_not_expand_existing_keys(self):
        self.step("adopt")
        old = self.step("rotate")["keys"]
        self.assertEqual(old.keys(), agent_keys.AREAS.keys())
        grants = {
            a: self.web.post(
                "/api/grants", json=dict(label="Sample / " + a, category=a, minutes=1440)
            ).json()["token"]
            for a in agent_keys.RECORDS
        }
        extra = {a: h[:24] for a, h in hashes(grants).items()}
        original = self.ids
        self.ids = extra
        self.step("adopt", grants)
        self.ids = {**original, **extra}
        rotated = self.step("rotate", {**old, **grants})["keys"]
        self.assertEqual(rotated.keys(), grants.keys())
        self.step("confirm", {**old, **rotated})
        self.clock.return_value += agent_keys.LIFETIME + 1
        new = self.step("rotate", {**old, **rotated})["keys"]
        self.assertEqual(new.keys(), agent_keys.SCOPES.keys())
        for area in grants:
            self.assertEqual(self.status(new, area), 200)
            self.assertEqual(self.status(new, "schedule", area), 403)

    def test_retries_before_and_after_install(self):
        self.step("adopt")
        orphan = self.step("rotate")["keys"]
        installed = self.step("rotate")["keys"]
        self.assertEqual(self.status(orphan), 401)
        self.clock.return_value += 300
        self.assertEqual(self.status(self.keys), 200)
        retry = self.step("rotate", installed)
        self.assertFalse(retry["keys"])
        self.assertEqual(set(retry["pending"]), self.ids.keys())
        with self.assertRaises(ValueError):
            self.step("confirm", orphan)
        self.step("confirm", installed)
        self.clock.return_value += 60
        self.step("confirm", installed)
        self.clock.return_value += 30
        self.assertEqual(self.status(self.keys), 401)
        self.assertEqual(self.status(installed), 200)
        self.assertEqual(self.status(self.step("rotate", {})["keys"]), 200)

    def test_owner_revoke_stops_both_keys_and_future_renewal(self):
        self.step("adopt")
        fresh = self.step("rotate")["keys"]
        grants = self.web.get("/api/home").json()["grants"]
        self.assertEqual({g["id"] for g in grants if g["renewable"]}, set(self.ids.values()))
        with store.db() as db:
            db.execute("UPDATE agent_connection SET account=? WHERE category='tickets'", (self.other,))
        self.assertEqual(self.web.delete("/api/grants/" + self.ids["tickets"]).status_code, 404)
        with store.db() as db:
            db.execute("UPDATE agent_connection SET account=? WHERE category='tickets'", (self.uid,))
        self.assertTrue(self.web.delete("/api/grants/" + self.ids["schedule"]).is_success)
        for keys in (self.keys, fresh):
            self.assertEqual(self.status(keys), 401)
        self.assertEqual(self.status(fresh, "health"), 200)
        self.web.post("/api/grants", json=dict(label="Sample / schedule", category="all"))
        self.clock.return_value += agent_keys.LIFETIME
        renewed = self.step("rotate", fresh)
        self.assertEqual(renewed["revoked"], ["schedule"])
        self.assertNotIn("schedule", renewed["keys"])
        self.assertEqual(len(renewed["keys"]), 4)

    def test_no_implicit_enrollment_or_mixed_owners(self):
        self.assertFalse(self.step("rotate")["keys"])
        with self.assertRaises(ValueError):
            self.step("adopt", client="Another")
        with store.db() as db:
            key = hashes(self.keys)["health"]
            db.execute("UPDATE grant_key SET account=? WHERE digest=?", (self.other, key))
        with self.assertRaises(ValueError):
            self.step("adopt")
        self.assertEqual(self.status(self.keys), 200)
        with store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM agent_connection").fetchone()[0], 0)
            db.execute("UPDATE grant_key SET account=? WHERE digest=?", (self.uid, key))
            db.execute("UPDATE agent_policy SET category='lesson' WHERE digest=?", (key,))
        with self.assertRaises(ValueError):
            self.step("adopt")
        with store.db() as db:
            db.execute("UPDATE agent_policy SET category='health' WHERE digest=?", (key,))
        self.clock.return_value += agent_keys.LIFETIME
        with self.assertRaises(ValueError):
            self.step("adopt")

    def test_profile_removal_ends_access(self):
        self.step("adopt")
        with store.db() as db:
            db.execute("DELETE FROM sync_profile WHERE account=?", (self.uid,))
            db.execute("INSERT INTO sync_profile VALUES(?,?)", (self.uid, store.digest(self.uid)))
        self.assertEqual(self.status(self.keys), 401)
        self.assertFalse(self.step("rotate")["keys"])

    def test_reissue_ends_access(self):
        self.step("adopt")
        with patch("sys.argv", ["admin", "reissue", self.uid]), patch("sys.stdout", io.StringIO()):
            admin.main()
        self.assertEqual(self.status(self.keys), 401)
        self.assertFalse(self.step("rotate")["keys"])

    def test_disabled_account_cannot_resume(self):
        self.step("adopt")
        with store.db() as db:
            for value in (0, 1):
                db.execute("UPDATE account SET active=? WHERE id=?", (value, self.uid))
        self.assertEqual(self.status(self.keys), 401)
        self.assertFalse(self.step("rotate")["keys"])
