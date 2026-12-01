"""Extract running workouts from a local Apple Health XML snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from run_os import DEFAULT_ROOT, dedupe, import_batch, known_run, load


DISTANCE_FACTORS = {"km": Decimal("1"), "m": Decimal("0.001"), "mi": Decimal("1.609344")}
DURATION_FACTORS = {"s": Decimal("1"), "min": Decimal("60"), "hr": Decimal("3600")}


def parse_apple_time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z")


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd, temp = tempfile.mkstemp(prefix=".apple-", suffix=".json", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def workout_run(attrs: dict, statistics: list[dict], since: str) -> dict | None:
    if attrs.get("workoutActivityType") != "HKWorkoutActivityTypeRunning":
        return None
    started = parse_apple_time(attrs["startDate"])
    if started.date().isoformat() < since:
        return None
    duration_unit = attrs.get("durationUnit")
    if duration_unit not in DURATION_FACTORS:
        raise ValueError(f"Неизвестная единица времени {duration_unit}: {attrs['startDate']}")
    workout_seconds = int((Decimal(attrs["duration"]) * DURATION_FACTORS[duration_unit]).to_integral_value())
    stat = next((s for s in statistics if s.get("type") == "HKQuantityTypeIdentifierDistanceWalkingRunning" and s.get("sum")), None)
    raw_distance = stat["sum"] if stat else attrs.get("totalDistance")
    unit = stat.get("unit") if stat else attrs.get("totalDistanceUnit")
    if raw_distance is None or unit not in DISTANCE_FACTORS:
        raise ValueError(f"Нет допустимой дистанции бега: {attrs['startDate']}")
    distance = (Decimal(raw_distance) * DISTANCE_FACTORS[unit]).quantize(Decimal("0.0001"))
    if distance <= 0:
        raise ValueError(f"Неположительная дистанция бега: {attrs['startDate']}")
    ended = parse_apple_time(attrs["endDate"])
    elapsed_seconds = int((ended - started).total_seconds())
    if elapsed_seconds <= 0 or workout_seconds <= 0:
        raise ValueError(f"Некорректная длительность: {attrs['startDate']}")
    key = "|".join((attrs["startDate"], attrs["endDate"], attrs["workoutActivityType"], attrs.get("sourceName", "")))
    run_id = f"apple-{started.strftime('%Y%m%d-%H%M%S')}-{hashlib.sha256(key.encode()).hexdigest()[:10]}"
    return {
        "id": run_id,
        "date": started.date().isoformat(),
        "start_local": started.isoformat(),
        "distance_km": float(distance),
        "workout_seconds": workout_seconds,
        "elapsed_seconds": elapsed_seconds,
        "apple_source_name": attrs.get("sourceName", ""),
        "apple_source_version": attrs.get("sourceVersion", ""),
    }


def extract(xml_path: Path, since: str) -> tuple[list[dict], dict]:
    before = xml_path.stat()
    counts = Counter()
    runs = []
    seen = set()
    export = None
    context = ET.iterparse(xml_path, events=("start", "end"))
    _, root = next(context)
    depth = 1
    for event, element in context:
        if event == "start":
            depth += 1
            continue
        if depth == 2:
            if element.tag == "ExportDate":
                export = element.attrib.get("value")
            elif element.tag == "Workout":
                counts["all_workouts"] += 1
                if element.attrib.get("workoutActivityType") == "HKWorkoutActivityTypeRunning":
                    counts["all_running"] += 1
                    signature = tuple(element.attrib.get(k) for k in ("startDate", "endDate", "workoutActivityType", "duration", "sourceName"))
                    if signature in seen:
                        counts["exact_duplicates"] += 1
                    else:
                        seen.add(signature)
                        item = workout_run(element.attrib, [dict(child.attrib) for child in element if child.tag == "WorkoutStatistics"], since)
                        if item:
                            runs.append(item)
                        else:
                            counts["running_before_since"] += 1
            root.remove(element)
            element.clear()
        depth -= 1
    after = xml_path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError("Apple XML изменился во время чтения")
    runs.sort(key=lambda run: (run["date"], run["start_local"], run["id"]))
    metadata = {
        "kind": "apple_xml_snapshot",
        "source_path": str(xml_path),
        "source_bytes": before.st_size,
        "source_mtime_ns": before.st_mtime_ns,
        "export_date": export,
        "since": since,
        "counts": dict(counts),
        "imported_running": len(runs),
    }
    return runs, metadata


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def prepare_batch(root: Path, xml_path: Path, since: str) -> tuple[Path, dict]:
    runs, metadata = extract(xml_path, since)
    before = xml_path.stat()
    metadata["source_sha256"] = sha256_file(xml_path)
    after = xml_path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError("Apple XML изменился во время контрольного хеша")
    # Пробежки, которые уже есть в журнале (из прошлой выгрузки или со скрина), пропускаем: журнал их уже знает.
    # Одну пробежку могли записать два приложения (часы и Strava): оставляем запись часов.
    runs, dropped = dedupe(runs, prefer=lambda run: 0 if "watch" in run.get("apple_source_name", "").lower() else 1)
    metadata["duplicates_in_export"] = [f"{extra['id']} ({extra.get('apple_source_name')}) = {kept['id']}" for extra, kept in dropped]
    journal = load(root)
    fresh = [run for run in runs if known_run(journal, run) is None]
    metadata["already_in_journal"] = len(runs) - len(fresh)
    day = parse_apple_time(metadata["export_date"]).date().isoformat() if metadata["export_date"] else "undated"
    stem = f"apple-{day}-{metadata['source_sha256'][:8]}"
    manifest = root / "run-os" / f"{stem}-manifest.json"
    batch_path = root / "run-os" / f"{stem}-batch.json"
    relative = str(manifest.relative_to(root))
    for run in fresh:
        run["sources"] = [relative]
    if not manifest.exists():  # манифест – источник уже записанных пробежек, его не переписываем
        atomic_json(manifest, {k: v for k, v in metadata.items() if k not in ("already_in_journal", "duplicates_in_export")})
    atomic_json(batch_path, {"schema": 1, "runs": fresh})
    return batch_path, metadata


def main() -> None:
    parser = argparse.ArgumentParser(description="Импорт беговых тренировок из Apple Health XML")
    parser.add_argument("--xml", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--since", default="2025-01-01")
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    root, xml_path = args.root.expanduser().resolve(), args.xml.expanduser().resolve()
    batch, metadata = prepare_batch(root, xml_path, args.since)
    summary = {"batch": str(batch), "export_date": metadata["export_date"], "counts": metadata["counts"], "running_in_export": metadata["imported_running"], "already_in_journal": metadata["already_in_journal"], "duplicates_in_export": metadata["duplicates_in_export"]}
    if not args.prepare_only:
        summary["journal"] = import_batch(root, json.loads(batch.read_text()))
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
