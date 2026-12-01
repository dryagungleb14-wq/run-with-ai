import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from import_hae import apply_import, plan_import
from run_os import import_batch, load, state


KM_IN_DEG_LAT = 1 / 111.195  # one kilometre along a meridian


def route(start_hour: int, kilometres: float, seconds_per_km: int) -> list[dict]:
    points = []
    steps = int(kilometres * 10)
    for i in range(steps + 1):
        total = i * seconds_per_km // 10
        points.append({
            "latitude": -27.0 + i * KM_IN_DEG_LAT / 10,
            "longitude": -48.0,
            "horizontalAccuracy": 5,
            "timestamp": f"2030-01-0{1 + total // 86400} {start_hour + total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d} -0300",
        })
    return points


def workout(uid: str, start: str, end: str, km: float, seconds: int, **extra) -> dict:
    item = {"id": uid, "name": "Outdoor Run", "start": start, "end": end, "duration": seconds, "distance": {"qty": km, "units": "km"}, "isIndoor": False}
    item.update(extra)
    return item


def write_export(folder: Path, name: str, workouts: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps({"data": {"workouts": workouts}}))


class HealthAutoExportImportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "running"
        self.export = Path(self.temp.name) / "Workouts"

    def tearDown(self):
        self.temp.cleanup()

    def test_new_run_with_splits_effort_and_repeat(self):
        run = workout(
            "AAAA1111-0000-0000-0000-000000000001", "2030-01-01 06:00:00 -0300", "2030-01-01 06:11:00 -0300", 2.05, 615,
            route=route(6, 2.2, 300), avgHeartRate={"qty": 138.6, "units": "count/min"}, effortScore={"qty": 4, "units": "appleEffortScore"},
        )
        write_export(self.export, "HealthAutoExport-2030-01-01.json", [run, {"id": "X", "name": "Hiking", "start": run["start"], "end": run["end"], "duration": 10}])
        plan = plan_import(self.root, [self.export], None)
        self.assertEqual(len(plan["new"]), 1)
        self.assertEqual(apply_import(self.root, plan)["added"], 2)
        data = load(self.root)
        record = data["runs"]["hae-20300101-060000-aaaa1111"]
        self.assertEqual(record["distance_km"], 2.05)
        self.assertEqual(record["avg_hr_bpm"], 139)
        self.assertEqual(record["route_km_splits_s"], [300, 300])
        self.assertEqual(data["checkins"][record["id"]]["effort_low"], 4)
        snapshot = (self.root / next(iter(record["source_hashes"]))).read_text()
        self.assertNotIn("latitude", snapshot)
        again = plan_import(self.root, [self.export], None)
        self.assertEqual((len(again["new"]), len(again["already_in_journal"])), (0, 1))
        self.assertEqual(apply_import(self.root, again), {"added": 0, "unchanged": 0})
        self.assertIn("Health Auto Export: последняя пробежка", state(self.root, date(2030, 1, 1)))

    def test_same_instant_in_other_time_zone_is_known(self):
        (self.root / "src.md").parent.mkdir(parents=True, exist_ok=True)
        (self.root / "src.md").write_text("xml")
        import_batch(self.root, {"schema": 1, "runs": [{"id": "apple-1", "date": "2030-01-01", "start_local": "2030-01-01T23:43:38-03:00", "distance_km": 10.27, "sources": ["src.md"]}]})
        write_export(self.export, "a.json", [workout("BBBB", "2030-01-02 06:43:38 +0400", "2030-01-02 08:06:57 +0400", 10.27, 4844)])
        plan = plan_import(self.root, [self.export], None)
        self.assertEqual((len(plan["new"]), plan["already_in_journal"]), (0, ["apple-1"]))

    def test_same_day_screenshot_without_time_is_held(self):
        (self.root / "shot.jpg").parent.mkdir(parents=True, exist_ok=True)
        (self.root / "shot.jpg").write_text("img")
        import_batch(self.root, {"schema": 1, "runs": [{"id": "2030-01-03-screenshot", "date": "2030-01-03", "distance_km": 4.0, "sources": ["shot.jpg"]}]})
        write_export(self.export, "a.json", [workout("CCCC", "2030-01-03 06:00:00 -0300", "2030-01-03 06:40:00 -0300", 5.0, 2400)])
        plan = plan_import(self.root, [self.export], None)
        self.assertEqual(len(plan["new"]), 0)
        self.assertEqual(len(plan["held_for_review"]), 1)

    def test_effort_rated_after_first_sync(self):
        first = workout("DDDD", "2030-01-04 06:00:00 -0300", "2030-01-04 06:30:00 -0300", 4.0, 1800)
        write_export(self.export, "1.json", [first])
        apply_import(self.root, plan_import(self.root, [self.export], None))
        write_export(self.export, "2.json", [{**first, "effortScore": {"qty": 3, "units": "appleEffortScore"}}])
        plan = plan_import(self.root, [self.export], None)
        self.assertEqual(len(plan["effort_later"]), 1)
        apply_import(self.root, plan)
        data = load(self.root)
        self.assertEqual(data["checkins"]["hae-20300104-060000-dddd"]["effort_high"], 3)
        self.assertNotIn("Изменились или исчезли источники", state(self.root, date(2030, 1, 4)))

    def test_native_watch_splits_win_over_gps(self):
        def item(seconds, hr, partial=False):
            return {"activeDuration": seconds, "isPartial": partial, "metrics": {"heartRateAverage": {"qty": hr, "units": "bpm"}}}
        splits = [{"targetDistance": {"units": "km", "qty": 1}, "items": [item(420.4, 140.6), item(410.0, 150.2), item(60, 155, partial=True)]},
                  {"targetDistance": {"units": "mi", "qty": 1}, "items": [item(700, 145)]}]
        run = workout("EEEE", "2030-01-05 06:00:00 -0300", "2030-01-05 06:16:00 -0300", 2.15, 890, splits=splits, route=route(6, 2.2, 300))
        write_export(self.export, "a.json", [run])
        record = plan_import(self.root, [self.export], None)["new"][0][0]
        self.assertEqual(record["km_splits_s"], [420, 410])
        self.assertEqual(record["km_splits_hr"], [141, 150])
        self.assertNotIn("route_km_splits_s", record)


if __name__ == "__main__":
    unittest.main()
