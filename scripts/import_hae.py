"""Import running workouts from Health Auto Export JSON files (iCloud Drive automation).

The app writes one JSON file per sync into its iCloud container. Each workout is
matched against the journal first: runs already imported from Apple XML or added
from screenshots are skipped, ambiguous same-day runs are held for manual review,
and only new runs get a trimmed local copy (without the GPS route) as their source.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from import_apple import atomic_json, parse_apple_time
from run_os import DEFAULT_ROOT, STATE_DIR, import_batch, load, possible_duplicate, state, today


DEFAULT_DIR = Path.home() / "Library/Mobile Documents/iCloud~com~ifunography~HealthExport/Documents/Workouts"  # автоматизация Health Auto Export с именем Workouts
# Shortcut "Export Workouts" (Health Auto Export action + Save File) writes to iCloud Drive/Shortcuts.
SHORTCUTS_DIR = Path.home() / "Library/Mobile Documents/iCloud~is~workflow~my~workflows/Documents"
SF_DATALESS = 0x40000000  # iCloud placeholder: reading it blocks until the file is downloaded
SNAPSHOT_DIR = Path(STATE_DIR) / "hae"
DISTANCE_FACTORS = {"km": Decimal("1"), "m": Decimal("0.001"), "mi": Decimal("1.609344")}
STALE_DAYS = 3
RECENT_DAYS = 21
MAX_GPS_ERROR_M = 50


def quantity(field) -> tuple[float | None, str | None]:
    if isinstance(field, dict) and field.get("qty") is not None:
        return float(field["qty"]), field.get("units")
    return None, None


def is_run(workout: dict) -> bool:
    return "run" in (workout.get("name") or "").lower()


def distance_km(workout: dict) -> Decimal | None:
    value, unit = quantity(workout.get("distance"))
    if value is None or unit not in DISTANCE_FACTORS:
        return None
    return (Decimal(str(value)) * DISTANCE_FACTORS[unit]).quantize(Decimal("0.0001"))


def avg_hr(workout: dict) -> int | None:
    value, _ = quantity(workout.get("avgHeartRate"))
    if value is None and isinstance(workout.get("heartRate"), dict):
        value, _ = quantity(workout["heartRate"].get("avg"))
    return None if value is None else int(round(value))


def effort(workout: dict) -> int | None:
    value, _ = quantity(workout.get("effortScore"))
    if value is None:
        return None
    rounded = int(round(value))
    return rounded if 1 <= rounded <= 10 else None


def haversine_m(a: dict, b: dict) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(h))


def route_splits(route: list | None, started: datetime) -> tuple[list[int], float | None]:
    """Full-kilometre splits in seconds from GPS points; pauses stay inside the split."""
    points = [
        p for p in route or []
        if p.get("latitude") is not None and p.get("longitude") is not None and p.get("timestamp")
        and (p.get("horizontalAccuracy") is None or p["horizontalAccuracy"] <= MAX_GPS_ERROR_M)
    ]
    if len(points) < 2:
        return [], None
    splits, total, mark = [], 0.0, 1000.0
    split_start = min(started, parse_apple_time(points[0]["timestamp"]))
    for left, right in zip(points, points[1:]):
        t0, t1 = parse_apple_time(left["timestamp"]), parse_apple_time(right["timestamp"])
        step = haversine_m(left, right)
        while step > 0 and total + step >= mark:
            moment = t0 + (t1 - t0) * ((mark - total) / step)
            splits.append(int(round((moment - split_start).total_seconds())))
            split_start = moment
            mark += 1000.0
        total += step
    return splits, round(total / 1000, 3)


def native_splits(workout: dict) -> tuple[list[int], list[int | None]]:
    """Apple's own full-kilometre splits: active seconds and average heart rate per km."""
    for group in workout.get("splits") or []:
        target = group.get("targetDistance") or {}
        if target.get("units") == "km" and target.get("qty") == 1:
            items = [i for i in group.get("items") or [] if not i.get("isPartial")]
            seconds = [int(round(i["activeDuration"])) for i in items if i.get("activeDuration")]
            heart = [quantity(i.get("metrics", {}).get("heartRateAverage"))[0] for i in items if i.get("activeDuration")]
            return seconds, [None if h is None else int(round(h)) for h in heart]
    return [], []


def file_day(path: Path) -> str | None:
    """HealthAutoExport-2026-11-29.json -> 2026-11-29 (the day the file covers)."""
    tail = path.stem[-10:]
    try:
        return datetime.strptime(tail, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def ensure_downloaded(files: list[Path], timeout_s: int = 120) -> None:
    """Ask iCloud to download placeholder files and wait for them, so json reading does not hang."""
    pending = [f for f in files if getattr(f.stat(), "st_flags", 0) & SF_DATALESS]
    for path in pending:
        subprocess.run(["brctl", "download", str(path)], check=False, capture_output=True)
    deadline = time.monotonic() + timeout_s
    while pending and time.monotonic() < deadline:
        time.sleep(2)
        pending = [f for f in pending if f.stat().st_flags & SF_DATALESS]
    if pending:
        raise SystemExit(f"iCloud не скачал {len(pending)} файлов за {timeout_s} с, например {pending[0].name}")


def read_workouts(folders: list[Path], from_day: str | None = None) -> tuple[dict[str, tuple[dict, Path]], list[Path]]:
    files = [f for folder in folders for f in folder.glob("*.json")]
    if from_day:
        files = [f for f in files if (file_day(f) or from_day) >= from_day]
    ensure_downloaded(files)
    files.sort(key=lambda f: (f.stat().st_mtime_ns, f.name))
    found: dict[str, tuple[dict, Path]] = {}
    for path in files:
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue  # чужой файл в общей папке «Команд»
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            continue
        for workout in data["data"].get("workouts", []):
            if is_run(workout) and workout.get("id"):
                found[workout["id"]] = (workout, path)  # newer file wins: it may carry a later effort rating
    return found, files


def run_record(workout: dict, source: Path) -> dict | None:
    started, ended = parse_apple_time(workout["start"]), parse_apple_time(workout["end"])
    distance = distance_km(workout)
    seconds = int(round(float(workout.get("duration") or 0)))
    if distance is None or distance <= 0 or seconds <= 0:
        return None
    record = {
        "id": f"hae-{started.strftime('%Y%m%d-%H%M%S')}-{workout['id'][:8].lower()}",
        "date": started.date().isoformat(),
        "start_local": started.isoformat(),
        "distance_km": float(distance),
        "workout_seconds": seconds,
        "elapsed_seconds": int((ended - started).total_seconds()),
        "hae_id": workout["id"],
        "hae_name": workout.get("name"),
        "provenance_note": f"Health Auto Export, файл {source.name}. km_splits_s – сплиты часов по активному времени; route_km_splits_s (если нет первых) – по GPS-треку, паузы внутри.",
    }
    optional = {
        "avg_hr_bpm": avg_hr(workout),
        "elevation_gain_m": quantity(workout.get("elevationUp"))[0],
        "temperature_c": quantity(workout.get("temperature"))[0] if quantity(workout.get("temperature"))[1] == "degC" else None,
        "humidity_percent": quantity(workout.get("humidity"))[0],
        "is_indoor": workout.get("isIndoor"),
    }
    for key, value in optional.items():
        if value is not None:
            record[key] = round(value, 1) if isinstance(value, float) else value
    seconds, heart = native_splits(workout)
    if seconds:
        record["km_splits_s"] = seconds
        if any(h is not None for h in heart):
            record["km_splits_hr"] = heart
    else:
        splits, route_km = route_splits(workout.get("route"), started)
        if splits:
            record["route_km_splits_s"] = splits
            record["route_distance_km"] = route_km
    return record


def snapshot(root: Path, workout: dict, source: Path, suffix: str = "") -> str:
    started = parse_apple_time(workout["start"])
    relative = SNAPSHOT_DIR / f"{started.date().isoformat()}-{workout['id']}{suffix}.json"
    trimmed = {k: v for k, v in workout.items() if k != "route"}
    trimmed["_source_file"] = source.name
    trimmed["_route_points"] = len(workout.get("route") or [])
    atomic_json(root / relative, trimmed)
    return str(relative)


def same_run(record: dict, run: dict) -> bool:
    """Same workout, even if one copy is stored in another time zone or with a wrong offset."""
    return possible_duplicate(record, run)


def plan_import(root: Path, folders: list[Path], since: str | None, from_day: str | None = None) -> dict:
    journal = load(root)
    existing = list(journal["runs"].values())
    by_hae = {run["hae_id"]: run for run in existing if run.get("hae_id")}
    found, files = read_workouts(folders, from_day)
    result = {"files": len(files), "runs_in_files": 0, "already_in_journal": [], "held_for_review": [], "skipped": [], "new": [], "effort_later": []}
    for hae_id, (workout, source) in sorted(found.items(), key=lambda item: item[1][0]["start"]):
        record = run_record(workout, source)
        if record is None:
            result["skipped"].append(f"{workout.get('start')} {workout.get('name')}: нет дистанции или времени")
            continue
        if since and record["date"] < since:
            continue
        result["runs_in_files"] += 1
        known = by_hae.get(hae_id)
        if known is None:
            known = next((run for run in existing if same_run(record, run)), None)
        if known is not None:
            result["already_in_journal"].append(known["id"])
            if known.get("hae_id") and effort(workout) and known["id"] not in journal["checkins"]:
                result["effort_later"].append((known["id"], workout, source))
            continue
        same_day = [run for run in existing if run["date"] == record["date"] and not run.get("start_local")]
        if same_day:
            result["held_for_review"].append(f"{record['id']}: в тот же день есть {', '.join(r['id'] for r in same_day)} без времени старта")
            continue
        twin = next((kept for kept, _, _ in result["new"] if same_run(record, kept)), None)
        if twin is not None:  # одну пробежку записали два приложения: оставляем первую (обычно часы)
            result["skipped"].append(f"{record['id']}: та же пробежка, что {twin['id']}, записана другим приложением")
            continue
        result["new"].append((record, workout, source))
    result["newest_file"] = files[-1].name if files else None
    result["newest_file_time"] = datetime.fromtimestamp(files[-1].stat().st_mtime).isoformat(timespec="minutes") if files else None
    return result


def apply_import(root: Path, plan: dict) -> dict:
    runs, checkins = [], []
    for record, workout, source in plan["new"]:
        relative = snapshot(root, workout, source)
        runs.append({**record, "sources": [relative]})
        if effort(workout):
            checkins.append({"run_id": record["id"], "effort_low": effort(workout), "effort_high": effort(workout), "pain": "unknown", "next_day": "unknown", "note": "Усилие из оценки на часах (effortScore).", "sources": [relative]})
    for run_id, workout, source in plan["effort_later"]:
        relative = snapshot(root, workout, source, suffix="-effort")
        checkins.append({"run_id": run_id, "effort_low": effort(workout), "effort_high": effort(workout), "pain": "unknown", "next_day": "unknown", "note": "Усилие из оценки на часах (effortScore), пришло позже пробежки.", "sources": [relative]})
    if not runs and not checkins:
        return {"added": 0, "unchanged": 0}
    batch = {"schema": 1, "runs": runs, "checkins": checkins}
    atomic_json(root / SNAPSHOT_DIR / f"batch-{today().isoformat()}.json", batch)
    counts = import_batch(root, batch)
    path = root / STATE_DIR / "state.md"
    path.write_text(state(root, today()))
    path.chmod(0o600)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Импорт пробежек из Health Auto Export (iCloud Drive)")
    parser.add_argument("--dir", type=Path, action="append", help=f"Папка автоматизации; по умолчанию {DEFAULT_DIR}")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--since", help="Только пробежки с этой даты, YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Показать, что будет добавлено, ничего не записывая")
    parser.add_argument("--all", action="store_true", help=f"Читать все файлы, а не только за последние {RECENT_DAYS} дней (долго: история весит сотни МБ)")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    folders = [d.expanduser() for d in (args.dir or [DEFAULT_DIR, SHORTCUTS_DIR])]
    existing = [d for d in folders if d.is_dir()]
    if not existing:
        raise SystemExit("Нет ни одной папки автоэкспорта: " + ", ".join(str(d) for d in folders))
    folders = existing
    from_day = None if args.all or args.since else (today() - timedelta(days=RECENT_DAYS)).isoformat()
    plan = plan_import(root, folders, args.since, from_day)
    summary = {
        "files": plan["files"],
        "newest_file": plan["newest_file"],
        "newest_file_time": plan["newest_file_time"],
        "runs_in_files": plan["runs_in_files"],
        "already_in_journal": len(plan["already_in_journal"]),
        "new": [r["id"] for r, _, _ in plan["new"]],
        "effort_later": [run_id for run_id, _, _ in plan["effort_later"]],
        "held_for_review": plan["held_for_review"],
        "skipped": plan["skipped"],
    }
    if plan["newest_file_time"] and datetime.fromisoformat(plan["newest_file_time"]) < datetime.now() - timedelta(days=STALE_DAYS):
        summary["warning"] = f"Автоэкспорт не обновлялся больше {STALE_DAYS} дней: проверь автоматизацию в приложении на iPhone"
    if not args.dry_run:
        summary["journal"] = apply_import(root, plan)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
