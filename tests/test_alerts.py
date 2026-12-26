"""Isolated accounts. No provider, college or delivery service is contacted."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import jwt
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import cloud, push, records, store, tickets
from app.main import app

ORIGIN = "https://companion.invalid"
ENDPOINT = "https://fcm.googleapis.com/fcm/send/" + "test" * 12


class Updates(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                DATA_DIR=temp,
                CONFIG_DIR=temp,
                CLOUD_SYNC="1",
                PUBLIC_ORIGIN=ORIGIN,
                LOCAL_HTTP="0",
            )
        )
        Path(temp, "key").write_bytes(Fernet.generate_key())
        self.enterContext(patch.object(cloud, "serve"))
        self.a, self.uid = self.client("one")
        self.b, self.other = self.client("two")

    def client(self, name):
        c = self.enterContext(
            TestClient(app, base_url=ORIGIN, headers={"X-Companion": "1", "Content-Type": "application/json"})
        )
        with store.db() as db:
            uid = store.create(db)
            db.execute("INSERT INTO sync_profile VALUES(?,?)", (uid, store.digest(name)))
            invite = store.grant(db, uid, "invite", 600)
        self.assertTrue(c.post("/api/login", json={"code": invite}).is_success)
        return c, uid

    def test_personal_views_are_scoped_sealed_and_removed_on_disconnect(self):
        values = {
            "grades": records.extract(
                "grades", {"collapsedCourses": {"clientData": [{"krs_shm": "PrivateGrade", "moed_1_zin": 0}]}}
            ),
            "messages": records.extract(
                "messages",
                {
                    "messages": [
                        {
                            "title": "PrivateTitle",
                            "date": "2030-01-02T10:00:00",
                            "body": "<p>PrivateMessage</p>",
                        }
                    ]
                },
            ),
            "documents": records.extract(
                "documents", {"letters": [{"shm": "PrivateForm", "snl": "Example"}]}
            ),
        }
        with store.db() as db:
            cloud.save(db, self.uid, "portal", {})
            cloud.report(db, self.uid, "portal", "ok")
            cloud.record_updates(db, self.uid, values)
            for row in db.execute("SELECT data FROM integration WHERE data IS NOT NULL"):
                self.assertNotIn(b"Private", row[0])
        self.assertNotIn("Private", self.a.get("/api/home").text)
        tokens = {
            area: self.a.post("/api/grants", json={"category": area}).json()["token"]
            for area in [*values, "all"]
        }
        for area in values:
            request = "/api/records/" + area
            view = self.a.get(request)
            self.assertEqual(view.headers["cache-control"], "no-store")
            self.assertEqual(view.json()["status"], "ok")
            self.assertEqual(view.json()[area], values[area]["rows"])
            self.assertEqual(self.b.get(request).json()["count"], 0)
            for scope, token in tokens.items():
                auth = {"authorization": "Bearer " + token}
                self.assertEqual(self.a.get(request, headers=auth).status_code, 403)
                response = self.a.get("/api/agent/" + area, headers=auth)
                if area == scope:
                    self.assertEqual(response.json(), view.json())
                    self.assertEqual(self.a.get("/api/agent/schedule", headers=auth).status_code, 403)
                else:
                    self.assertEqual(response.status_code, 403)
        with store.db() as db:
            cloud.record_updates(db, self.uid, dict(values, messages=None))
        failed = self.a.get("/api/records/messages").json()
        self.assertTrue(failed["partial"])
        self.assertEqual(failed["status"], "error")
        self.assertEqual(failed["messages"][0]["body"], "PrivateMessage")
        self.assertEqual(self.a.get("/api/records/grades").json()["status"], "ok")
        self.assertTrue(self.a.delete("/api/calendar/link/portal").is_success)
        for area in values:
            self.assertEqual(self.a.get("/api/records/" + area).json()["status"], "unavailable")
            self.assertNotIn(
                "Private",
                self.a.get("/api/agent/" + area, headers={"authorization": "Bearer " + tokens[area]}).text,
            )
        with store.db() as db:
            for area in values:
                self.assertIsNone(cloud.read(db, self.uid, area))

    def test_portal_only_registration_without_invented_moodle_count(self):
        from app import course_links

        registration = dict(krs_shm="Sample", krs_snl="תשצא", krs_mis="12345", krs_mis_kvuza="012345-3")
        self.assertFalse(course_links.matching_row("Other", "012345-3", [registration]))
        self.assertFalse(course_links.matching_row("Sample", "012345-3", [registration, registration]))
        ref = course_links.matching_row("Sample", "012345-3", [registration])
        self.assertTrue(course_links.matches("Example (תשצא_12345_3)", ref))
        link = dict(position=2, row_name="Sample", catalog_status="no_match", **ref)
        with store.db() as db:
            cloud.save(db, self.uid, "portal", dict(missing_links=[link]))
        self.assertEqual(self.a.get("/api/home").json()["missing_links"][0]["group"], "3")
        token = self.a.post("/api/grants", json=dict(category="courses")).json()["token"]
        data = self.a.get("/api/agent/courses", headers={"authorization": "Bearer " + token}).json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["courses"][0]["source"], "portal")
        self.assertIsNone(data["courses"][0]["deadlines"])
        self.assertFalse(data["courses"][0]["moodle_available"])

    def test_legacy_group_label_is_suppressed_until_a_row_is_verified(self):
        for item, expected in [({"name": "Group"}, ""), ({"row_name": "Same row"}, "Same row")]:
            with store.db() as db:
                cloud.save(db, self.uid, "portal", dict(missing_links=[dict(position=2, **item)]))
            self.assertEqual(
                self.a.get("/api/home").json()["missing_links"], [dict(position=2, name=expected)]
            )
            token = self.a.post("/api/grants", json=dict(category="courses")).json()["token"]
            view = self.a.get("/api/agent/courses", headers={"authorization": "Bearer " + token}).json()
            self.assertEqual(view["missing_courses"], [dict(position=2, name=expected)])

    def test_status_transitions_and_read_boundary(self):
        with store.db() as db:
            for status in ("ok", "otp", "otp", "waiting", "otp", "ok", "ok"):
                cloud.report(db, self.uid, "portal", status)
            cloud.report(db, self.other, "courses", "review")
        rows = self.a.get("/api/home").json()["alerts"]
        self.assertEqual([a["action"] for a in rows], ["restored", "otp"])
        with store.db() as db:
            cloud.report(db, self.uid, "google", "reauth")
        self.assertTrue(self.a.post("/api/alerts/read", json=dict(through=rows[0]["seq"])).is_success)
        self.assertEqual([a["unread"] for a in self.a.get("/api/home").json()["alerts"]], [1, 0, 0])
        self.assertTrue(self.b.get("/api/home").json()["alerts"][0]["unread"])

    def samples(self):
        with store.db() as db:
            uid = self.uid
            start = datetime.now(store.TZ)
            store.add_event(
                db, uid, "lesson", "Lecture", start, start + timedelta(hours=1), "private location"
            )
            event = store.events(db, uid)[0]
            store.record_change(db, uid, None, event)
            store.record_change(db, uid, event, event)
            db.execute(
                "INSERT INTO draft VALUES(?,?,?,?,?,?)",
                (uid, "sample", "topic", "private subject", "private text", 1),
            )
            db.execute("INSERT INTO ticket VALUES(?,?,?,?,?)", (uid, "sample", "PRIVATE", "submitted", 1))
            for _ in range(2):
                tickets.persist(
                    db, uid, {"PRIVATE": "sample"}, [("PRIVATE", "messages", "answered", "private reply")]
                )
            cloud.save(
                db,
                uid,
                "portal",
                dict(
                    credentials={"secret": "private"},
                    coverage={"gap": 1, "session": "private"},
                    directory=[
                        dict(
                            name="Biology",
                            deadlines=0,
                            undated=1,
                            id="private",
                            activities=[dict(title="Practice", kind="quiz", checked=True, module="private")],
                        )
                    ],
                ),
            )
            cloud.report(db, uid, "portal", "ok")

    def test_dedup_and_scopes_are_exclusive(self):
        self.samples()
        with store.db() as db:
            self.assertEqual([a["action"] for a in store.alerts(db, self.uid)], ["reply", "create"])
        categories = ["all", "changes", "courses", "tickets", "health"]
        for scope in categories:
            key = self.a.post("/api/grants", json=dict(category=scope, minutes=15)).json()
            headers = {"authorization": "Bearer " + key["token"]}
            endpoint = key["endpoint"]
            self.assertEqual(self.a.get(endpoint).status_code, 401)
            for target in ["schedule", *categories[1:]]:
                path = "/api/agent/" + target
                answer = self.b.get(path, headers=headers)
                if path != endpoint:
                    self.assertEqual(answer.status_code, 403)
                    continue
                self.assertEqual(answer.status_code, 200)
                self.assertEqual(answer.json()["count"], 1)
                self.assertNotIn("private", answer.text.lower())
                self.assertFalse(answer.json()["live"])
            self.assertEqual(self.b.get("/api/alerts/devices", headers=headers).status_code, 403)
            self.assertEqual(
                self.b.post("/api/alerts/read", headers=headers, json=dict(through=1)).status_code, 403
            )
            own = self.b.post("/api/grants", json=dict(category=scope)).json()
            self.assertEqual(
                self.b.get(endpoint, headers={"authorization": "Bearer " + own["token"]}).json()["count"], 0
            )
            with patch.object(store, "now", return_value=store.now() + 901):
                self.assertEqual(self.a.get(endpoint, headers=headers).status_code, 401)
            self.a.delete("/api/grants/" + store.digest(key["token"])[:24])
            self.assertEqual(self.a.get(endpoint, headers=headers).status_code, 401)

    def register(self):
        key = self.a.post("/api/alerts/key", json={}).json()["key"]
        self.assertEqual(len(key), 87)
        for _ in range(2):
            self.assertTrue(self.a.post("/api/alerts/device", json={"endpoint": ENDPOINT}).is_success)
        with store.db() as db:
            row = db.execute("SELECT endpoint FROM push_device").fetchone()
            self.assertNotIn(ENDPOINT.encode(), row[0])
        return key

    def test_opt_in_encrypted_retry_and_expiration(self):
        self.samples()
        self.register()
        with patch.object(push, "send", side_effect=[503, 201, 410]) as send:
            push.deliver()
            send.assert_not_called()
            with store.db() as db:
                store.connection_alert(db, self.uid, "portal", "otp")
            push.deliver()
            push.deliver()
            self.assertEqual(send.call_count, 1)
            self.assertTrue(self.a.get("/api/alerts/devices").json()["devices"][0]["delayed"])
            with store.db() as db:
                db.execute("UPDATE push_device SET retry=0")
            push.deliver()
            push.deliver()
            self.assertEqual(send.call_count, 2)
            with store.db() as db:
                store.connection_alert(db, self.uid, "portal", "ok")
            push.deliver()
            self.assertEqual(send.call_count, 3)
            self.assertEqual(self.a.get("/api/alerts/devices").json()["devices"], [])

    def test_device_isolation_and_allowlist(self):
        self.register()
        self.b.post("/api/alerts/key", json={})
        for url in [
            ENDPOINT,
            ENDPOINT.replace(".com/", ".com.invalid/"),
            ENDPOINT + "?query",
            ENDPOINT + "/../../",
            ENDPOINT.replace("https", "http"),
            ENDPOINT.replace("fcm.googleapis.com", "companion.invalid"),
        ]:
            self.assertEqual(self.b.post("/api/alerts/device", json=dict(endpoint=url)).status_code, 422)
        self.b.post("/api/alerts/remove", json=dict(endpoint=ENDPOINT))
        self.b.delete("/api/alerts/devices")
        self.assertEqual(len(self.a.get("/api/alerts/devices").json()["devices"]), 1)
        self.a.delete("/api/alerts/devices")
        self.assertFalse(self.a.get("/api/alerts/devices").json()["devices"])

    def test_empty_push_with_signed_audience(self):
        key = self.register()
        with store.db() as db, patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.status = 201
            pair = push.identity(db, self.uid)
            self.assertEqual(push.send(ENDPOINT, pair), 201)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.data, b"")
            self.assertIsInstance(opener.call_args.args[0], cloud.NoRedirect)
            token, public = request.headers["Authorization"].removeprefix("vapid t=").split(", k=")
            self.assertEqual(key, public)
            claims = jwt.decode(
                token, pair[0].public_key(), algorithms=["ES256"], audience="https://fcm.googleapis.com"
            )
            self.assertEqual(set(claims), {"aud", "exp", "sub"})
            self.assertEqual(claims["sub"], ORIGIN)
