"""Сценарии первого месяца: повторная выгрузка, план наперёд, усилие словами, пути пакетов."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from import_apple import prepare_batch
from run_os import import_batch, load, set_plan_status, state, update_checkin

SCRIPTS = Path(__file__).resolve().parents[1]


def export_xml(export_date: str, workouts: list[tuple[str, str, int]]) -> str:
    body = "".join(
        f'<Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="{minutes}" durationUnit="min" sourceName="Watch" '
        f'startDate="{start}" endDate="{end}"><WorkoutStatistics type="HKQuantityTypeIdentifierDistanceWalkingRunning" sum="5000" unit="m"/></Workout>'
        for start, end, minutes in workouts
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><HealthData locale="en_US"><ExportDate value="{export_date}"/>{body}</HealthData>'


def plan(plan_id: str, start: str, end: str, status: str = "active", **extra) -> dict:
    item = {"id": plan_id, "week_start": start, "week_end": end, "status": status,
            "sessions": [{"id": start, "planned_date": start, "label": "5 км легко", "status": "planned"}], "sources": ["plans/week.md"]}
    item.update(extra)
    return item


class KitFlowsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "running"
        (self.root / "inbox").mkdir(parents=True)
        (self.root / "plans").mkdir()
        (self.root / "plans" / "week.md").write_text("план")
        (self.root / "inbox" / "shot.jpg").write_text("скрин")

    def tearDown(self):
        self.temp.cleanup()

    def test_second_health_export_adds_only_new_runs(self):
        first = Path(self.temp.name) / "export1.xml"
        first.write_text(export_xml("2030-01-10 20:00:00 -0300", [("2030-01-05 07:00:00 -0300", "2030-01-05 07:31:00 -0300", 30)]))
        batch, _ = prepare_batch(self.root, first, "2030-01-01")
        self.assertEqual(import_batch(self.root, json.loads(batch.read_text()))["added"], 1)
        # пробежка 12-го уже внесена со скрина, время старта на скрине округлено до минуты
        shot = {"id": "2030-01-12-screenshot", "date": "2030-01-12", "start_local": "2030-01-12T07:00:00-03:00", "distance_km": 5.0, "sources": ["inbox/shot.jpg"]}
        import_batch(self.root, {"schema": 1, "runs": [shot]})
        second = Path(self.temp.name) / "export2.xml"
        second.write_text(export_xml("2030-01-20 20:00:00 -0300", [
            ("2030-01-05 07:00:00 -0300", "2030-01-05 07:31:00 -0300", 30),
            ("2030-01-12 07:00:40 -0300", "2030-01-12 07:31:00 -0300", 30),
            ("2030-01-15 07:00:00 -0300", "2030-01-15 07:31:00 -0300", 30),
        ]))
        batch, metadata = prepare_batch(self.root, second, "2030-01-01")
        self.assertEqual(metadata["already_in_journal"], 2)
        self.assertEqual(import_batch(self.root, json.loads(batch.read_text()))["added"], 1)
        self.assertEqual(len(load(self.root)["runs"]), 3)
        # обе выгрузки удалены: это не ошибка журнала
        first.unlink()
        second.unlink()
        summary = state(self.root, date(2030, 1, 20))
        self.assertIn("Файлы-источники на месте", summary)
        self.assertIn("удалены или заменены", summary)

    def test_next_week_plan_ahead_and_draft_activation(self):
        import_batch(self.root, {"schema": 1, "plans": [plan("w1", "2030-01-06", "2030-01-12"), plan("w2", "2030-01-13", "2030-01-19")]})
        summary = state(self.root, date(2030, 1, 8))
        self.assertIn("Действующий план: w1", summary)
        self.assertIn("Следующий план: w2", summary)
        with self.assertRaisesRegex(ValueError, "Два активных плана"):
            import_batch(self.root, {"schema": 1, "plans": [plan("w2b", "2030-01-13", "2030-01-19")]})
        import_batch(self.root, {"schema": 1, "plans": [plan("w3", "2030-01-20", "2030-01-26", status="draft")]})
        self.assertTrue(set_plan_status(self.root, "w3", "active"))
        self.assertTrue(set_plan_status(self.root, "w2", "superseded"))
        import_batch(self.root, {"schema": 1, "plans": [plan("w2-v2", "2030-01-13", "2030-01-19", supersedes="w2")]})

    def test_effort_in_words_and_repeat_batch_after_checkin(self):
        run = {"id": "2030-01-05-screenshot", "date": "2030-01-05", "distance_km": 5.0, "sources": ["inbox/shot.jpg"]}
        checkin = {"run_id": run["id"], "pain": "unknown", "next_day": "unknown", "sources": ["inbox/shot.jpg"]}
        batch = {"schema": 1, "runs": [run], "checkins": [checkin]}
        import_batch(self.root, batch)
        self.assertTrue(update_checkin(self.root, run["id"], "no", "normal", "ноги норм", effort=4))
        item = load(self.root)["checkins"][run["id"]]
        self.assertEqual((item["effort_low"], item["effort_high"], item["pain"]), (4, 4, "no"))
        self.assertEqual(import_batch(self.root, batch), {"added": 0, "unchanged": 2})
        self.assertIn("Усилие: 4/10", state(self.root, date(2030, 1, 6)))

    def test_cli_finds_batch_inside_journal_folder(self):
        batches = self.root / "run-os" / "batches"
        batches.mkdir(parents=True)
        run = {"id": "2030-01-05-screenshot", "date": "2030-01-05", "distance_km": 5.0, "sources": ["inbox/shot.jpg"]}
        (batches / "run.json").write_text(json.dumps({"schema": 1, "runs": [run]}))
        env = dict(os.environ, RUN_OS_ROOT=str(self.root))
        result = subprocess.run([sys.executable, str(SCRIPTS / "run_os.py"), "import-batch", "run-os/batches/run.json"],
                                cwd=self.temp.name, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"added": 1', result.stdout)

    def test_wrong_offset_on_screenshot_is_not_counted_twice(self):
        shot = {"id": "2030-01-12-screenshot", "date": "2030-01-12", "start_local": "2030-01-12T06:58:00+00:00", "distance_km": 5.21, "sources": ["inbox/shot.jpg"]}
        import_batch(self.root, {"schema": 1, "runs": [shot]})
        xml = Path(self.temp.name) / "export.xml"
        xml.write_text(export_xml("2030-01-20 20:00:00 -0300", [("2030-01-12 06:58:30 -0300", "2030-01-12 07:38:00 -0300", 39)]).replace('sum="5000"', 'sum="5210"'))
        batch, metadata = prepare_batch(self.root, xml, "2030-01-01")
        self.assertEqual(metadata["already_in_journal"], 1)
        self.assertEqual(json.loads(batch.read_text())["runs"], [])

    def test_same_run_from_watch_and_strava_keeps_watch_copy(self):
        watch = '<Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min" sourceName="My Apple Watch" startDate="2030-01-05 07:00:00 -0300" endDate="2030-01-05 07:31:00 -0300"><WorkoutStatistics type="HKQuantityTypeIdentifierDistanceWalkingRunning" sum="5000" unit="m"/></Workout>'
        strava = watch.replace("My Apple Watch", "Strava").replace("07:00:00", "07:00:04")
        xml = Path(self.temp.name) / "export.xml"
        xml.write_text(f'<?xml version="1.0" encoding="UTF-8"?><HealthData locale="en_US"><ExportDate value="2030-01-10 20:00:00 -0300"/>{strava}{watch}</HealthData>')
        batch, metadata = prepare_batch(self.root, xml, "2030-01-01")
        runs = json.loads(batch.read_text())["runs"]
        self.assertEqual([r["apple_source_name"] for r in runs], ["My Apple Watch"])
        self.assertEqual(len(metadata["duplicates_in_export"]), 1)
        self.assertEqual(import_batch(self.root, json.loads(batch.read_text()))["added"], 1)

    def test_draft_plan_is_visible_in_summary(self):
        import_batch(self.root, {"schema": 1, "plans": [plan("w9", "2030-01-13", "2030-01-19", status="draft")]})
        self.assertIn("Черновик плана: w9", state(self.root, date(2030, 1, 8)))


if __name__ == "__main__":
    unittest.main()
