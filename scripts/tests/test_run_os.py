import tempfile
import unittest
from datetime import date
from pathlib import Path

from run_os import import_batch, journal_path, load, set_plan_status, state, update_checkin


class RunOsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "reports").mkdir()
        (self.root / "reports" / "run.md").write_text("confirmed source")
        (self.root / "plans").mkdir()
        (self.root / "plans" / "week.md").write_text("revised plan")
        self.run = {
            "id": "2026-09-26-am",
            "date": "2026-09-26",
            "start_local": "2026-09-26T07:06:00-03:00",
            "distance_km": 8.01,
            "workout_seconds": 3598,
            "elapsed_seconds": 3697,
            "results_seconds": 3587,
            "sources": ["reports/run.md"],
        }
        self.plan = {
            "id": "week-v2",
            "week_start": "2026-09-21",
            "week_end": "2026-09-27",
            "status": "closed",
            "sessions": [
                {"id": "quality", "planned_date": "2026-09-24", "label": "отрезки", "status": "skipped"},
                {"id": "old-long", "planned_date": "2026-09-27", "label": "9,5 км", "status": "cancelled"},
            ],
            "sources": ["plans/week.md"],
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_repeat_import_and_unknown_remain_unknown(self):
        batch = {"schema": 1, "runs": [self.run], "plans": [self.plan]}
        self.assertEqual(import_batch(self.root, batch), {"added": 2, "unchanged": 0})
        before = journal_path(self.root).read_bytes()
        self.assertEqual(import_batch(self.root, batch), {"added": 0, "unchanged": 2})
        self.assertEqual(journal_path(self.root).read_bytes(), before)
        result = state(self.root, date(2026, 9, 28))
        self.assertIn("Боль: unknown. Следующее утро: unknown", result)
        self.assertIn("на эту дату нет", result)
        self.assertNotIn("9,5 км (planned)", result)

    def test_conflict_is_atomic_and_source_change_is_visible(self):
        import_batch(self.root, {"schema": 1, "runs": [self.run]})
        before = journal_path(self.root).read_bytes()
        duplicate = dict(self.run, id="second-id")
        with self.assertRaisesRegex(ValueError, "Возможный дубль"):
            import_batch(self.root, {"schema": 1, "runs": [duplicate]})
        self.assertEqual(journal_path(self.root).read_bytes(), before)
        (self.root / "reports" / "run.md").write_text("changed source")
        self.assertIn("Изменились или исчезли файлы-источники", state(self.root, date(2026, 9, 28)))
        with self.assertRaisesRegex(ValueError, "Источник изменился"):
            import_batch(self.root, {"schema": 1, "runs": [self.run]})
        self.assertEqual(journal_path(self.root).read_bytes(), before)

    def test_explicit_checkin_updates_without_inventing_other_fields(self):
        import_batch(self.root, {"schema": 1, "runs": [self.run]})
        self.assertTrue(update_checkin(self.root, self.run["id"], "no", None, None))
        self.assertFalse(update_checkin(self.root, self.run["id"], "no", None, None))
        self.assertIn("Боль: no. Следующее утро: unknown", state(self.root, date(2026, 9, 28)))
        self.assertEqual(len(load(self.root)["checkins"][self.run["id"]]["revisions"]), 1)

    def test_plan_can_be_closed_with_status_history(self):
        active = dict(self.plan, status="active")
        import_batch(self.root, {"schema": 1, "plans": [active]})
        self.assertTrue(set_plan_status(self.root, active["id"], "closed"))
        self.assertFalse(set_plan_status(self.root, active["id"], "closed"))
        plan = load(self.root)["plans"][active["id"]]
        self.assertEqual(plan["status_revisions"][0]["from"], "active")
        self.assertEqual(plan["status"], "closed")

    def test_missing_source_or_two_active_plans_does_not_write(self):
        missing = dict(self.run, sources=["reports/missing.md"])
        with self.assertRaises(ValueError):
            import_batch(self.root, {"schema": 1, "runs": [missing]})
        self.assertFalse(journal_path(self.root).exists())
        first = dict(self.plan, id="a", status="active")
        second = dict(self.plan, id="b", status="active")
        with self.assertRaisesRegex(ValueError, "Два активных плана"):
            import_batch(self.root, {"schema": 1, "plans": [first, second]})
        self.assertFalse(journal_path(self.root).exists())

    def test_completed_session_requires_a_real_run(self):
        plan = dict(self.plan)
        plan["sessions"] = [{"id": "long", "planned_date": "2026-09-26", "label": "лонг", "status": "completed", "run_id": "missing"}]
        with self.assertRaisesRegex(ValueError, "без записи пробежки"):
            import_batch(self.root, {"schema": 1, "plans": [plan]})
        self.assertFalse(journal_path(self.root).exists())


if __name__ == "__main__":
    unittest.main()
