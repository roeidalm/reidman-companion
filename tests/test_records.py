import unittest
from unittest.mock import Mock

from app import records


class Records(unittest.TestCase):
    def test_zero_exempt_and_unpublished_are_distinct(self):
        data = {
            "collapsedCourses": {
                "clientData": [
                    dict(
                        krs_shm="Course",
                        moed_1_zin=g,
                        moed_1_zin_mil=m,
                        __body=[dict(krs_shm="Quiz", bhnzin=0)],
                        rowkey="private",
                    )
                    for g, m in ((0, None), ("טרם נקבע ציון", ""), (None, "פטור"), ("92", None))
                ]
            }
        }
        grades = records.extract("grades", data)["rows"]
        self.assertEqual([r["grade"] for r in grades], ["0", None, "פטור", "92"])
        self.assertEqual(grades[0]["components"][0]["grade"], "0")
        self.assertNotIn("private", str(grades))
        with self.assertRaises(KeyError):
            records.extract("grades", {})

    def test_text_only_and_credential_suppression(self):
        rows = [
            dict(title=title, body=body, date="2031-11-05T09:30:00")
            for title, body in [
                (
                    "Notice",
                    "<style>secret</style><p>Text</p><a href='https://example.invalid'>more</a><img src='secret'>",
                ),
                ("Notice", "<b>קוד אימות</b> secret"),
                ("נתוני הזדהות", "secret"),
            ]
        ]
        data = records.extract("messages", dict(messages=rows))
        self.assertEqual(data["omitted"], 2)
        self.assertNotIn("secret", str(data))
        self.assertNotIn("example.invalid", str(data))
        self.assertTrue(data["rows"][1]["restricted"])
        self.assertIn("Text", data["rows"][0]["body"])
        forms = records.extract(
            "documents", dict(letters=[dict(shm="Form", path="secret"), dict(shm="נתוני הזדהות")])
        )
        self.assertEqual(forms["rows"], [{"name": "Form", "year": ""}])
        self.assertEqual(forms["omitted"], 1)

    def test_collection_denies_unrelated_actions(self):
        for url, method, allowed in [
            ("https://students.reidman.co.il/Portals/api/Messages/Data", "POST", True),
            ("https://students.reidman.co.il/Portals/api/Messages/MarkRead", "POST", False),
            ("https://students.reidman.co.il/Portals/api/StudentIshurim/Print", "POST", False),
            ("https://example.invalid/Portals/api/Grades/Data", "POST", False),
            ("https://students.reidman.co.il/Portals/api/Grades/Data", "PUT", False),
        ]:
            route = Mock()
            route.request.url = url
            route.request.method = method
            records.guard(route)
            self.assertEqual(route.continue_.called, allowed)
            self.assertEqual(route.abort.called, not allowed)
