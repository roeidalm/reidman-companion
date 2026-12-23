import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from icalendar import Calendar

from app import store
from app.main import app

HEAD = {"x-companion": "1", "content-type": "application/json"}
EVENT = {
    "title": "מבוא לצמחים",
    "kind": "lesson",
    "location": "חדר דוגמה",
    "start": "2031-07-02T09:00:00+03:00",
    "end": "2031-07-02T10:30:00+03:00",
}
DRAFT = {"subject": "בירור דוגמה", "category": "support", "body": "טיוטה לבדיקה"}
ICAL = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:activity-example
DTSTART:20310702T060000Z
DTEND:20310702T070000Z
SUMMARY:הגשה לדוגמה
DESCRIPTION:not-persisted
END:VEVENT
END:VCALENDAR"""
UPLOAD = {"source": "moodle", "kind": "deadline", "content": ICAL}


class Pilot(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.dict(os.environ, DATA_DIR=directory.name, LOCAL_HTTP="0", ALLOW_DEMO="0"))
        self.a = self.enterContext(TestClient(app, base_url="https://testserver", headers=HEAD))
        self.b = self.enterContext(TestClient(app, base_url="https://testserver", headers=HEAD))
        self.uid, self.key = self.invite(self.a)
        self.invite(self.b)

    def invite(self, c):
        with store.db() as db:
            uid = store.create(db)
            key = store.grant(db, uid, "invite", 900)
        response = c.post("/api/login", json={"code": key})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Secure", response.headers["set-cookie"])
        return uid, key

    def test_gate(self):
        self.assertEqual(self.b.post("/api/login", json={"code": self.key}).status_code, 401)
        self.assertEqual(self.b.post("/api/demo", json={}).status_code, 404)
        self.assertEqual(
            self.b.post("/api/logout", json={}, headers={"sec-fetch-site": "cross-site"}).status_code, 403
        )
        self.a.post("/api/logout", json={})
        self.assertEqual(self.a.get("/api/home").status_code, 401)
        self.assertEqual(self.a.get("/api/calendar.ics").status_code, 401)

    def test_draft_isolation(self):
        key = self.a.post("/api/drafts", json=DRAFT).json()["id"]
        self.assertFalse(self.b.get("/api/home").json()["drafts"])
        self.assertEqual(self.b.post("/api/drafts?draft_id=" + key, json=DRAFT).status_code, 404)
        self.assertEqual(self.b.delete("/api/drafts/" + key).status_code, 404)
        self.assertEqual(self.a.delete("/api/drafts/" + key).status_code, 200)

    def test_isolation_and_cancellation(self):
        eid = self.a.post("/api/events", json=EVENT).json()["id"]
        link = "/api/calendar.ics?event_id=" + eid
        self.assertEqual(self.b.get(link).status_code, 404)
        self.assertEqual(self.b.post("/api/events/" + eid + "/cancel", json={}).status_code, 404)
        self.assertEqual(self.a.post("/api/events", json=EVENT).status_code, 409)
        before = self.a.get(link).text
        self.assertIn("DTSTART:20310702T060000Z", before)
        self.a.post("/api/events/" + eid + "/cancel", json={})
        after = self.a.get(link).text
        self.assertIn("STATUS:CANCELLED", after)
        self.assertIn("SEQUENCE:1", after)
        for content in (before, after):
            self.assertIn("UID:" + eid + "@", content)

    def test_calendar_decodes_hebrew_and_folds(self):
        title = "אבג;," * 20 + "\r\nLOCATION:example"
        self.a.post("/api/events", json={**EVENT, "title": title})
        data = self.a.get("/api/calendar.ics").content
        self.assertLessEqual(max(map(len, data.split(b"\r\n"))), 75)
        event = Calendar.from_ical(data).walk("VEVENT")[0]
        self.assertNotIn("CLASS", event)
        self.assertEqual(str(event["LOCATION"]), EVENT["location"])
        self.assertIn(title.replace("\r", ""), str(event["SUMMARY"]))

    def test_restricted_agent(self):
        token = self.a.post("/api/grants", json={}).json()["token"]
        headers = {"authorization": "Bearer " + token}
        self.a.post("/api/events", json=EVENT)
        self.a.post("/api/drafts", json=DRAFT)
        url = "/api/agent/schedule"
        self.assertEqual(self.a.get(url).status_code, 401)
        result = self.b.get(url, headers=headers).json()
        self.assertFalse(result["live"])
        self.assertEqual(set(result["events"][0]), {"kind", "title", "start", "end", "status"})
        self.assertNotIn("drafts", result)
        self.assertEqual(self.a.post("/api/events", json=EVENT, headers=headers).status_code, 403)
        gid = self.a.get("/api/home").json()["grants"][0]["id"]
        self.assertEqual(self.b.delete("/api/grants/" + gid).status_code, 404)
        self.a.delete("/api/grants/" + gid)
        self.assertEqual(self.a.get(url, headers=headers).status_code, 401)

    def test_expiry_and_disable(self):
        token = self.a.post("/api/grants", json={}).json()["token"]
        with patch("app.store.now", return_value=store.now() + 3601):
            r = self.a.get("/api/agent/schedule", headers={"authorization": "Bearer " + token})
            self.assertEqual(r.status_code, 401)
        with store.db() as conn:
            conn.execute("UPDATE account SET active=0 WHERE id=?", (self.uid,))
        self.assertEqual(self.a.get("/api/home").status_code, 401)

    def test_demo(self):
        with patch.dict(os.environ, ALLOW_DEMO="1"):
            self.a.post("/api/demo", json={})
            self.assertTrue(self.a.get("/api/home").json()["demo"])
            self.assertIn("[הדגמה]", self.a.get("/api/calendar.ics").text)
            self.assertEqual(self.a.post("/api/import", json=UPLOAD).status_code, 403)
            self.a.post("/api/logout", json={})
            self.assertEqual(self.a.get("/api/home").status_code, 401)

    def test_import_review_update(self):
        def preview(**options):
            return self.a.post("/api/import", json={**UPLOAD, **options}).json()

        first = preview()
        self.assertEqual(first["changes"][0]["action"], "create")
        self.assertFalse(self.a.get("/api/home").json()["events"])
        self.assertEqual(self.a.get("/api/home").json()["changes"], [])
        preview(preview_key=first["preview_key"])
        self.assertEqual(preview()["changes"][0]["action"], "unchanged")
        self.assertEqual(preview(source="portal")["changes"][0]["action"], "review")
        shifted = ICAL.replace("060000", "061500")
        new = preview(content=shifted)
        self.assertEqual(new["changes"][0]["action"], "update")
        preview(content=shifted, preview_key=new["preview_key"])
        home = self.a.get("/api/home").json()
        self.assertEqual(len(home["events"]), 1)
        self.assertEqual(home["events"][0]["revision"], 1)
        self.assertEqual([r["action"] for r in home["changes"]], ["update", "create"])
        self.assertEqual(home["changes"][0]["old_start"], home["changes"][1]["start"])
        self.assertEqual(self.b.get("/api/home").json()["changes"], [])
        self.assertNotIn("not-persisted", str(home))
        self.assertFalse(self.b.get("/api/home").json()["events"])

    def test_import_stale_and_unsupported(self):
        pre = self.a.post("/api/import", json=UPLOAD).json()
        edit = {**UPLOAD, "content": ICAL.replace("060000", "063000"), "preview_key": pre["preview_key"]}
        self.assertEqual(self.a.post("/api/import", json=edit).status_code, 409)
        broken = ICAL.replace("SUMMARY:", "RRULE:FREQ=WEEKLY\nSUMMARY:")
        self.assertEqual(self.a.post("/api/import", json={**UPLOAD, "content": broken}).json()["skipped"], 1)
        self.assertEqual(
            self.a.post("/api/import", json={**UPLOAD, "content": "https://example.invalid/ics"}).status_code,
            422,
        )

    def test_reject_unknown_input(self):
        response = self.a.post("/api/events", json={**EVENT, "account": "forbidden"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("forbidden", response.text)
        self.assertEqual(self.a.post("/api/events", json={**EVENT, "end": EVENT["start"]}).status_code, 422)

    def test_categories_and_subtopics(self):
        topics = self.a.get("/api/home").json()["topics"]
        self.assertEqual(len(topics), 13)
        self.assertEqual(sum(len(row[1]) for row in topics.values()), 51)
        for choice in ("exam:מועד א׳", "support:Moodle", "shop"):
            self.assertEqual(self.a.post("/api/drafts", json={**DRAFT, "category": choice}).status_code, 200)
        self.assertEqual(
            self.a.post("/api/drafts", json={**DRAFT, "category": "exam:Moodle"}).status_code, 422
        )

    def test_import_cancel_and_dont_erase_on_absence(self):
        def commit(content):
            args = {**UPLOAD, "content": content}
            key = self.a.post("/api/import", json=args).json()["preview_key"]
            self.assertEqual(self.a.post("/api/import", json={**args, "preview_key": key}).status_code, 200)

        commit(ICAL)
        commit("BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR")
        self.assertEqual(len(self.a.get("/api/home").json()["events"]), 1)
        commit(ICAL.replace("SUMMARY:", "STATUS:CANCELLED\nSUMMARY:"))
        self.assertEqual(self.a.get("/api/home").json()["events"][0]["status"], "cancelled")

        self.assertEqual(
            [r["action"] for r in self.a.get("/api/home").json()["changes"]], ["cancel", "create"]
        )

    def test_january_and_point_deadline(self):
        content = ICAL.replace("20310702", "20310102").replace("DTEND:20310102T070000Z\n", "")
        preview = self.a.post("/api/import", json={**UPLOAD, "content": content}).json()
        self.assertEqual(preview["changes"][0]["start"], "2031-01-02T08:00:00+02:00")
        self.assertEqual(preview["changes"][0]["end"], preview["changes"][0]["start"])

    def test_block_invalid_bodies(self):
        self.assertEqual(self.a.post("/api/drafts", json={**DRAFT, "body": "a" * 530000}).status_code, 413)
        self.assertEqual(self.a.post("/api/drafts", json=DRAFT, headers={"x-companion": ""}).status_code, 403)
        self.assertIn("no-store", self.a.get("/api/home").headers["cache-control"])

    def test_tracking_is_local_owned_and_requires_reference(self):
        key = self.a.post("/api/drafts", json=DRAFT).json()["id"]
        track = "/api/drafts/" + key + "/tracking"
        payload = dict(reference="sample", state="submitted")
        self.assertEqual(self.b.post(track, json=payload).status_code, 404)
        for invalid in (dict(payload, reference=" "), dict(payload, state="unknown")):
            self.assertEqual(self.a.post(track, json=invalid).status_code, 422)
        for state in ("submitted", "answered", "closed"):
            self.assertEqual(self.a.post(track, json=dict(payload, state=state)).status_code, 200)
            (draft,) = self.a.get("/api/home").json()["drafts"]
            self.assertEqual((draft["state"], draft["reference"]), (state, "sample"))
        edit = "/api/drafts?draft_id=" + key
        self.assertEqual(self.a.post(edit, json=DRAFT).status_code, 404)
        self.assertEqual(self.b.delete(track).status_code, 404)
        self.assertEqual(self.a.delete(track).status_code, 200)
        self.assertEqual(self.a.post(edit, json=DRAFT).status_code, 200)
        self.a.post(track, json=payload)
        self.a.delete("/api/drafts/" + key)
        with store.db() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM ticket").fetchone())

    def test_agent_scope_cannot_be_broadened_and_expiry_is_enforced(self):
        self.a.post("/api/events", json=EVENT)
        for day in (3, 4, 5):
            other = dict(
                EVENT,
                kind="exam",
                title="Sample",
                start=EVENT["start"].replace("-02T", f"-0{day}T"),
                end=EVENT["end"].replace("-02T", f"-0{day}T"),
            )
            key = self.a.post("/api/events", json=other).json()["id"]
        self.a.post("/api/events/" + key + "/cancel", json={})
        options = dict(category="exam", label="Exam helper", minutes=15)
        for invalid in (dict(options, category="write"), dict(options, minutes=20)):
            self.assertEqual(self.a.post("/api/grants", json=invalid).status_code, 422)
        result = self.a.post("/api/grants", json=options).json()
        self.assertEqual(result["expires_in"], 900)
        headers = {"authorization": "Bearer " + result["token"]}

        def read(**params):
            return self.b.get("/api/agent/schedule", headers=headers, params=params)

        self.assertEqual(read(kind="lesson").status_code, 403)
        self.assertEqual(read(limit=0).status_code, 422)
        self.assertEqual(read(start="2031-07-04", through="2031-07-01").status_code, 422)
        reply = read(limit=1, upcoming=True).json()
        self.assertEqual((reply["scope"], reply["count"], len(reply["events"])), ("exam", 2, 1))
        self.assertNotIn(EVENT["title"], str(reply))
        self.assertNotIn(EVENT["location"], str(reply))
        self.assertNotIn(options["label"], str(reply))
        self.assertNotIn("changes", reply)
        self.assertEqual(read(start="2031-07-04", through="2031-07-04").json()["count"], 1)
        self.assertEqual(read().json()["count"], 3)
        self.assertFalse(self.b.get("/api/home").json()["grants"])
        self.assertEqual(self.a.get("/api/home").json()["grants"][0]["label"], options["label"])
        with patch("app.store.now", return_value=store.now() + 901):
            self.assertEqual(read().status_code, 401)

    def test_removing_account_clears_records(self):
        self.a.post("/api/grants", json={"label": "sample"})
        key = self.a.post("/api/drafts", json=DRAFT).json()["id"]
        self.a.post("/api/drafts/" + key + "/tracking", json=dict(reference="sample", state="closed"))
        preview = self.a.post("/api/import", json=UPLOAD).json()
        self.a.post("/api/import", json=dict(UPLOAD, preview_key=preview["preview_key"]))
        with store.db() as c:
            c.execute("DELETE FROM account WHERE id=?", (self.uid,))
            for table in ("ticket", "agent_policy", "event_change"):
                self.assertEqual(c.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
