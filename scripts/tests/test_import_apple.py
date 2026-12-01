import tempfile
import unittest
from pathlib import Path

from import_apple import extract, prepare_batch
from datetime import date

from run_os import import_batch, load, state


XML = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
  <ExportDate value="2026-09-04 20:53:21 -0300"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" startDate="2026-09-01 07:00:00 -0300"/>
  <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min" sourceName="Watch" startDate="2026-09-01 07:00:00 -0300" endDate="2026-09-01 07:31:00 -0300">
    <WorkoutStatistics type="HKQuantityTypeIdentifierDistanceWalkingRunning" sum="5000" unit="m"/>
  </Workout>
  <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30" durationUnit="min" sourceName="Watch" startDate="2026-09-01 07:00:00 -0300" endDate="2026-09-01 07:31:00 -0300">
    <WorkoutStatistics type="HKQuantityTypeIdentifierDistanceWalkingRunning" sum="5000" unit="m"/>
  </Workout>
  <Workout workoutActivityType="HKWorkoutActivityTypeWalking" duration="15" durationUnit="min" sourceName="Watch" startDate="2026-09-02 08:00:00 -0300" endDate="2026-09-02 08:15:00 -0300"/>
</HealthData>"""


class AppleImportTest(unittest.TestCase):
    def test_extract_only_running_and_repeat_import(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            xml = root / "export.xml"
            xml.write_text(XML)
            runs, metadata = extract(xml, "2025-01-01")
            self.assertEqual(len(runs), 1)
            self.assertEqual(metadata["counts"]["exact_duplicates"], 1)
            self.assertEqual(runs[0]["distance_km"], 5)
            self.assertEqual(runs[0]["workout_seconds"], 1800)
            self.assertEqual(runs[0]["elapsed_seconds"], 1860)
            batch, manifest = prepare_batch(root, xml, "2025-01-01")
            import json
            data = json.loads(batch.read_text())
            self.assertEqual(import_batch(root, data)["added"], 1)
            self.assertEqual(import_batch(root, data)["unchanged"], 1)
            self.assertEqual(len(load(root)["runs"]), 1)
            self.assertEqual(len(manifest["source_sha256"]), 64)
            self.assertNotIn("HeartRate", (root / "run-os" / "journal.json").read_text())
            xml.write_text(XML + "\n")
            self.assertIn("Apple XML изменён или недоступен", state(root, date(2026, 9, 4)))


if __name__ == "__main__":
    unittest.main()
