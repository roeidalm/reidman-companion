import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from app import academic, cloud, store, sync

DAY = date(2032, 5, 2)
END = DAY + timedelta(weeks=2)
CARD = dict(
    when="Sunday, May 2, 2032, 5:00 PM-7:00 PM, null",
    description="קורס לדוגמה\n0000001-02\nסגל\nחדר צפוני\n17:00-19:00",
    hours="17:00-19:00",
)


def lesson(**extra):
    entries, skipped, _ = academic.lessons([(DAY, [dict(CARD, **extra)])])
    assert not skipped
    return entries[0]


class Academics(unittest.TestCase):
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
        store.init()
        self.conn = self.enterContext(store.db())
        self.conn.executescript(cloud.SCHEMA)
        self.uid = store.create(self.conn)

    def apply(self, *rows, bootstrap=False):
        return academic.apply(self.conn, self.uid, rows, DAY, END, bootstrap=bootstrap)

    def test_adopt_prior_import_preserves_custom_title_and_changes_in_place(self):
        original = lesson()
        sync.receive(
            self.conn,
            self.uid,
            dict(original, key="prior/one", version="2020-01-01T00:00:00Z", title="כותרת מקורית"),
        )
        self.assertEqual(self.apply(original), {"review": 1})
        self.assertEqual(self.apply(original, bootstrap=True), {"linked": 1})
        self.assertEqual(self.apply(original), {"unchanged": 1})
        changed = dict(original, location="אחר", start=original["start"].replace("17:00", "16:00"))
        self.assertEqual(self.apply(changed), {"update": 1})
        self.assertEqual(self.apply(changed), {"unchanged": 1})
        (row,) = sync.events(self.conn, self.uid)
        self.assertEqual(
            (row["title"], row["location"], row["logical"]), ("כותרת מקורית", "אחר", "prior/one")
        )
        self.assertEqual(self.apply(), {"review": 1})
        self.assertEqual(self.apply(dict(changed, status="cancelled")), {"cancel": 1})
        self.assertEqual(sync.events(self.conn, self.uid)[0]["status"], "cancelled")
        self.assertEqual(self.apply(original), {"review": 1})

    def test_ambiguous_move_or_duplicate_and_other_owner(self):
        item = lesson()
        self.assertEqual(self.apply(item, item), {"review": 2})
        alias = dict(item, source="moodle", external="second-source")
        self.assertEqual(self.apply(item, alias), {"review": 2})
        self.assertEqual(self.apply(item), {"create": 1})
        moved = dict(item, external="other-day", start=item["start"].replace("05-02", "05-03"))
        self.assertTrue(self.apply(moved)["review"])
        self.assertEqual(len(sync.events(self.conn, self.uid)), 1)
        self.uid = store.create(self.conn)
        self.assertEqual(self.apply(item), {"create": 1})

    def test_period_is_not_an_exam_and_stale_dates_are_rejected(self):
        calendar = [(DAY, [dict(CARD, description="תקופת בחינות"), dict(CARD, when="unknown"), CARD])]
        rows, bad, notices = academic.lessons(calendar)
        self.assertEqual((len(rows), bad, notices), (1, 1, 1))
        self.assertEqual(academic.lessons([(END, [CARD])])[1], 1)

    def test_exam_move_and_cancellation(self):
        example = {
            "שם קורס": "לדוגמה",
            "קוד קורס": "sample",
            "מועד": "א",
            "תאריך בחינה": "05/05/2032",
            "שעת התחלה": "08:00",
            "שעת סיום": "10:00",
        }
        (old,), bad = academic.examinations([example, {"שם קורס": "לא ידוע"}])
        self.assertEqual(bad, 1)
        self.assertEqual(self.apply(old), {"create": 1})
        example["תאריך בחינה"] = "06/05/2032"
        newer = academic.examinations([example])[0][0]
        self.assertEqual(self.apply(newer), {"update": 1})
        example["סטטוס"] = "בוטל"
        self.assertEqual(self.apply(*academic.examinations([example])[0]), {"cancel": 1})

    def test_moodle_close_time_stable_id_and_feed_collision(self):
        card = dict(
            course="1",
            module="module-8",
            title="בוחן תרגול",
            dates="נפתח: 1 מאי 2032, 10:00 AM\nמסתיים: 3 מאי 2032, 11:59 PM",
        )
        (row,), bad, undated = academic.activities(
            [card, dict(card, dates=""), dict(card, dates="נפתח: 4 מאי")]
        )
        self.assertEqual((row["start"], bad, undated), ("2032-05-03T23:59:00+03:00", 1, 1))
        self.assertEqual(self.apply(row), {"create": 1})
        alias = dict(row, id="another", title="הגשה")
        self.assertEqual(cloud.stage(self.conn, self.uid, [alias], True)[0]["action"], "review")
        self.assertEqual(len(sync.events(self.conn, self.uid)), 1)
        self.assertFalse(academic.apply(self.conn, self.uid, [], DAY, END, scope={"portal"}))
        self.assertEqual(
            self.apply(
                dict(
                    row, start=academic.due("6 מאי 2032, 12:15 AM"), end=academic.due("6 מאי 2032, 12:15 AM")
                )
            ),
            {"update": 1},
        )

    def test_otp_is_account_bound_and_single_use(self):
        from queue import Queue

        queue = Queue(maxsize=1)
        cloud.CHALLENGES[self.uid] = queue
        with self.assertRaises(ValueError):
            cloud.submit_code("other", "000000")
        cloud.submit_code(self.uid, "000000")
        self.assertEqual(queue.get_nowait(), "000000")
        with self.assertRaises(ValueError):
            cloud.submit_code(self.uid, "000000")
