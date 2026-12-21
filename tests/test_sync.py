import os
import tempfile
import unittest
from unittest.mock import patch

from app import store, sync
from app.main import home

SAMPLE = dict(
    key="example/a",
    kind="lesson",
    title="מבוא לדוגמה",
    source="portal",
    status="confirmed",
    start="2032-06-11T10:00:00+03:00",
    end="2032-06-11T11:00:00+03:00",
    version="2032-05-10T06:00:00Z",
)
NEWER = "2032-05-11T12:00:00Z"
TARGET = "example-calendar"


def snapshot(job):
    body = job["body"]
    return dict(
        id="event-a",
        summary=body["title"],
        start=body["start_time"],
        end=body["end_time"],
        visibility=body["visibility"],
        description=body["description"],
        location=body["location"],
        owned=True,
        guests=False,
    )


class SyncTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, DATA_DIR=root))
        store.init()
        with store.db() as conn:
            conn.executescript(sync.SCHEMA)
        self.call("init")

    def call(self, command, **kwargs):
        with store.db() as conn:
            return sync.execute(conn, command, {"calendar_id": TARGET, **kwargs})

    def run_check(self, *events, reserve=False, gone=None):
        return self.call("reserve" if reserve else "check", complete=True, calendar=events, gone=gone or [])

    def link(self):
        self.call("receive", items=[SAMPLE])
        job = self.run_check(reserve=True)["jobs"][0]
        self.assertEqual(job["action"], "create")
        event = snapshot(job)
        self.assertEqual(self.run_check(event)["counts"], {"verified": 1})
        return event

    def test_dst_and_holiday_and_continuation(self):
        sample = dict(
            key="sample-course",
            title="מבוא לדוגמה",
            first="2032-03-14",
            last="2032-04-11",
            start="10:00",
            end="11:00",
            version=SAMPLE["version"],
            **{"except": ["2032-04-04"]},
        )
        self.assertEqual(
            self.call("receive", series=[sample, sample])["counts"], {"accepted": 4, "unchanged": 4}
        )
        times = [row["body"]["start_time"] for row in self.call("list")]
        self.assertTrue(times[0].endswith("10:00:00+02:00"))
        self.assertTrue(times[-1].endswith("10:00:00+03:00"))
        self.assertFalse(any(t.startswith("2032-04-04") for t in times))

    def test_stable_id_when_moved_with_new_source(self):
        event = self.link()
        changed = dict(
            SAMPLE,
            start="2032-06-14T09:00:00Z",
            end="2032-06-14T10:00:00Z",
            version=NEWER,
            source="app",
            location="אולם לדוגמה",
        )
        self.call("receive", items=[changed])
        job = self.run_check(event, reserve=True)["jobs"][0]
        self.assertEqual((job["action"], job["event_id"]), ("update", event["id"]))
        self.assertEqual(job["body"]["start_time"], "2032-06-14T12:00:00+03:00")
        after = snapshot(job)
        self.assertEqual(self.run_check(after)["counts"], {"verified": 1})
        self.assertEqual(self.call("receive", items=[SAMPLE])["counts"], {"stale": 1})
        self.assertEqual(self.run_check(after)["counts"], {"unchanged": 1})

    def test_no_inferred_cancel_and_no_duplicate_on_retry(self):
        self.call("receive", items=[SAMPLE])
        first = self.run_check(reserve=True)["jobs"][0]
        self.assertEqual(self.run_check(reserve=True)["counts"], {"review": 1})
        event = snapshot(first)
        self.run_check(event)
        self.call("receive", items=[])
        self.assertEqual(self.run_check(event)["counts"], {"unchanged": 1})
        self.assertEqual(self.run_check()["counts"], {"review": 1})
        with self.assertRaises(ValueError):
            self.call("reserve", complete=False, calendar=[])

    def test_explicit_cancel_requires_matching_unchanged_owned_event(self):
        event = self.link()
        cancel = dict(key=SAMPLE["key"], source="portal", version=NEWER, status="cancelled")
        self.assertTrue(self.call("receive", items=[cancel])["rolled_back"])
        self.call("receive", items=[dict(cancel, explicit=True)])
        for edit in (
            {"summary": "private edit"},
            {"owned": False},
            {"guests": True},
            {"locked": True},
            {"description": ""},
            {"recurring_event_id": "other"},
            {"id": "copy"},
            {"start": "2032-06-11T11:00:00+03:00"},
        ):
            self.assertEqual(self.run_check({**event, **edit})["counts"], {"review": 1})
        self.assertEqual(self.run_check(event, dict(event, id="copy"))["counts"], {"review": 1})
        job = self.run_check(event, reserve=True)["jobs"][0]
        self.assertEqual((job["action"], job["event_id"]), ("cancel", event["id"]))
        self.assertEqual(self.run_check()["counts"], {"review": 1})
        self.assertEqual(self.run_check(gone=[event["id"]])["counts"], {"removed": 1})
        self.assertEqual(self.run_check()["counts"], {"unchanged": 1})
        self.assertTrue(
            self.call("receive", items=[dict(SAMPLE, version="2032-05-12T12:00:00Z")])["rolled_back"]
        )

    def test_removing_in_local_ui_is_not_external_cancellation(self):
        event = self.link()
        with store.db() as conn:
            conn.execute("UPDATE event SET status='cancelled'")
        self.assertEqual(self.run_check(event, reserve=True)["counts"], {"review": 1})

    def test_home_only_exposes_link_status_to_the_owner(self):
        event = self.link()
        with store.db() as conn:
            uid = conn.execute("SELECT account FROM sync_profile").fetchone()[0]
            page = home({"id": uid, "demo": False}, conn)
            self.assertEqual(page["calendar_links"], {page["events"][0]["id"]: "linked"})
            self.assertNotIn(event["id"], str(page))
            other = store.create(conn)
            self.assertEqual(home({"id": other, "demo": False}, conn)["calendar_links"], {})

    def test_duplicate_across_sources_or_unmanaged_calendar(self):
        self.call("receive", items=[SAMPLE])
        alias = dict(SAMPLE, key="other-key", source="moodle")
        self.assertTrue(self.call("receive", items=[alias])["rolled_back"])
        unmanaged = dict(id="existing", summary=SAMPLE["title"], start=SAMPLE["start"])
        self.assertEqual(self.run_check(unmanaged)["counts"], {"review": 1})
        self.assertEqual(len(self.call("list")), 1)

    def test_deadline_and_exam_and_private_ics_preview(self):
        content = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:sample-task
DTSTART:20320501T130000Z
SUMMARY:מטלת דוגמה
DESCRIPTION:discard
END:VEVENT
END:VCALENDAR"""
        preview = self.call(
            "candidates", content=content, kind="deadline", source="moodle", version=SAMPLE["version"]
        )
        self.assertNotIn("discard", str(preview))
        self.assertEqual(self.call("list"), [])
        self.call("receive", items=preview["candidates"] + [dict(SAMPLE, kind="exam")])
        jobs = self.run_check()["jobs"]
        self.assertEqual(len(jobs), 2)
        self.assertTrue(jobs[0]["body"]["end_time"].endswith("16:01:00+03:00"))
        self.assertIn("מבחן", jobs[1]["body"]["title"])
        for job in jobs:
            self.assertEqual(job["body"]["visibility"], "default")

    def test_fail_closed_on_invalid_account_unsafe_or_conflicting_input(self):
        with self.assertRaises(ValueError):
            self.call("list", calendar_id="other")
        for changes in (
            {"title": "https://example.invalid"},
            {"start": "2032-06-11T10:00:00"},
            {"end": SAMPLE["start"]},
            {"source": "random"},
        ):
            with self.assertRaises(ValueError):
                self.call("receive", items=[dict(SAMPLE, **changes)])
        self.assertTrue(self.call("receive", items=[SAMPLE, dict(SAMPLE, title="שינוי")])["rolled_back"])
        self.assertEqual(self.call("list"), [])
        with store.db() as conn:
            conn.execute("UPDATE account SET active=0")
        with self.assertRaises(ValueError):
            self.call("receive", items=[SAMPLE])
