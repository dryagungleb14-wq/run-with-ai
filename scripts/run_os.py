"""Local, source-linked running journal and current-state view."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path


DEFAULT_ROOT = Path(os.environ.get("RUN_OS_ROOT", "~/running")).expanduser()  # папка журнала; можно задать RUN_OS_ROOT
STATE_DIR = "run-os"
JOURNAL_NAME = "journal.json"
ALLOWED_PAIN = {"unknown", "yes", "no"}
ALLOWED_RECOVERY = {"unknown", "normal", "unusual", "not_recovered"}
ALLOWED_PLAN = {"draft", "active", "closed", "superseded"}
ALLOWED_SESSION = {"planned", "completed", "skipped", "cancelled"}


def today() -> date:
    return datetime.now().astimezone().date()


def empty_journal() -> dict:
    return {"schema": 1, "runs": {}, "checkins": {}, "plans": {}}


def journal_path(root: Path) -> Path:
    return root / STATE_DIR / JOURNAL_NAME


def load(root: Path) -> dict:
    path = journal_path(root)
    data = json.loads(path.read_text()) if path.exists() else empty_journal()
    if data.get("schema") != 1 or any(not isinstance(data.get(k), dict) for k in ("runs", "checkins", "plans")):
        raise ValueError("Неподдерживаемая схема журнала")
    return data


def save(root: Path, data: dict) -> None:
    target = journal_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.parent.chmod(0o700)
    fd, name = tempfile.mkstemp(prefix=".journal-", suffix=".json", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def parse_day(value: str) -> date:
    return date.fromisoformat(value)


def source_hashes(root: Path, paths: list[str]) -> dict[str, str]:
    if not paths or len(paths) != len(set(paths)):
        raise ValueError("Нужен непустой список уникальных источников")
    output = {}
    for relative in paths:
        path = (root / relative).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError(f"Источник вне папки бега или отсутствует: {relative}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        output[relative] = digest.hexdigest()
    return output


def normalize_run(root: Path, raw: dict) -> dict:
    run = copy.deepcopy(raw)
    if not isinstance(run.get("id"), str) or not run["id"] or "/" in run["id"]:
        raise ValueError("Нужен устойчивый id пробежки")
    parse_day(run["date"])
    if run.get("start_local"):
        started = datetime.fromisoformat(run["start_local"])
        if started.tzinfo is None or started.date().isoformat() != run["date"]:
            raise ValueError(f"Некорректное местное время: {run['id']}")
    if Decimal(str(run["distance_km"])) <= 0:
        raise ValueError(f"Некорректная дистанция или время: {run['id']}")
    if run.get("workout_seconds") is not None and int(run["workout_seconds"]) <= 0:
        raise ValueError(f"Некорректное время: {run['id']}")
    for key in ("elapsed_seconds", "results_seconds"):
        if run.get(key) is not None and int(run[key]) <= 0:
            raise ValueError(f"Некорректное {key}: {run['id']}")
    if run.get("avg_hr_bpm") is not None and not 20 <= int(run["avg_hr_bpm"]) <= 250:
        raise ValueError(f"Некорректный пульс: {run['id']}")
    if run.get("metric_sources"):
        if not set(run["metric_sources"].values()).issubset(set(run["sources"])):
            raise ValueError(f"Неизвестный источник метрики: {run['id']}")
    run["source_hashes"] = source_hashes(root, run.pop("sources"))
    return run


def normalize_checkin(root: Path, raw: dict) -> dict:
    item = copy.deepcopy(raw)
    if item.get("pain", "unknown") not in ALLOWED_PAIN or item.get("next_day", "unknown") not in ALLOWED_RECOVERY:
        raise ValueError(f"Некорректное состояние: {item.get('run_id')}")
    low, high = item.get("effort_low"), item.get("effort_high")
    if (low is None) != (high is None) or (low is not None and not (1 <= low <= high <= 10)):
        raise ValueError(f"Некорректное усилие: {item.get('run_id')}")
    item["source_hashes"] = source_hashes(root, item.pop("sources"))
    return item


def normalize_plan(root: Path, raw: dict) -> dict:
    item = copy.deepcopy(raw)
    start, end = parse_day(item["week_start"]), parse_day(item["week_end"])
    if end < start or item["status"] not in ALLOWED_PLAN:
        raise ValueError(f"Некорректный план: {item['id']}")
    ids = set()
    for session in item["sessions"]:
        if session["status"] not in ALLOWED_SESSION:
            raise ValueError(f"Некорректный статус тренировки: {session['id']}")
        if session["id"] in ids:
            raise ValueError(f"Повтор id тренировки: {session['id']}")
        ids.add(session["id"])
        if not start <= parse_day(session["planned_date"]) <= end:
            raise ValueError(f"Тренировка вне недели: {session['id']}")
    item["source_hashes"] = source_hashes(root, item.pop("sources"))
    return item


def possible_duplicate(a: dict, b: dict) -> bool:
    """Same workout: starts within 2 minutes (any time zone), or same day and distance when a start time is unknown.

    A wrong time-zone offset on a screenshot entry is also caught: same wall-clock start and almost the same distance.
    """
    close_distance = abs(Decimal(str(a["distance_km"])) - Decimal(str(b["distance_km"]))) <= Decimal("0.1")
    if a.get("start_local") and b.get("start_local"):
        left = datetime.fromisoformat(a["start_local"])
        right = datetime.fromisoformat(b["start_local"])
        if abs((left - right).total_seconds()) < 120:
            return True
        same_wall_clock = abs((left.replace(tzinfo=None) - right.replace(tzinfo=None)).total_seconds()) < 120
        return same_wall_clock and close_distance
    if a["date"] != b["date"]:
        return False
    return abs(Decimal(str(a["distance_km"])) - Decimal(str(b["distance_km"]))) <= Decimal("0.05")


def dedupe(runs: list[dict], prefer=lambda run: 0) -> tuple[list[dict], list[tuple[dict, dict]]]:
    """Drop copies of the same workout inside one import (e.g. the watch and Strava both wrote it).

    `prefer` ranks which copy to keep (lower wins). Returns kept runs and (dropped, kept) pairs."""
    kept: list[dict] = []
    dropped: list[tuple[dict, dict]] = []
    for run in sorted(runs, key=lambda r: (r["date"], prefer(r), r.get("start_local") or "")):
        twin = next((other for other in kept if possible_duplicate(run, other)), None)
        if twin is None:
            kept.append(run)
        else:
            dropped.append((run, twin))
    return kept, dropped


def known_run(data: dict, run: dict) -> dict | None:
    """The journal's copy of this run, if any: same id or the same workout from another source."""
    if run["id"] in data["runs"]:
        return data["runs"][run["id"]]
    return next((other for other in data["runs"].values() if possible_duplicate(run, other)), None)


def plans_overlap(a: dict, b: dict) -> bool:
    return parse_day(a["week_start"]) <= parse_day(b["week_end"]) and parse_day(b["week_start"]) <= parse_day(a["week_end"])


def check_active_plans(plans: dict) -> None:
    active = sorted((p for p in plans.values() if p["status"] == "active"), key=lambda p: p["week_start"])
    for index, left in enumerate(active):
        for right in active[index + 1:]:
            if plans_overlap(left, right):
                raise ValueError(f"Два активных плана на одни и те же дни: {left['id']} и {right['id']}. Старый переведи в superseded")


def import_batch(root: Path, batch: dict) -> dict:
    if batch.get("schema") != 1:
        raise ValueError("Неподдерживаемый формат пакета")
    updated = copy.deepcopy(load(root))
    counts = {"added": 0, "unchanged": 0}
    transforms = (("runs", normalize_run, "id"), ("checkins", normalize_checkin, "run_id"), ("plans", normalize_plan, "id"))
    for kind, normalize, key in transforms:
        for raw in batch.get(kind, []):
            item = normalize(root, raw)
            item_id = item[key]
            if kind == "checkins" and item_id not in updated["runs"]:
                raise ValueError(f"Check-in без пробежки: {item_id}")
            previous = updated[kind].get(item_id)
            if previous is not None:
                if kind == "checkins" and previous.get("revisions"):
                    counts["unchanged"] += 1  # человек уже дополнил ощущения командой checkin: его слова новее пакета
                    continue
                if previous != item:
                    raise ValueError(f"Источник изменился или запись конфликтует: {kind}/{item_id}")
                counts["unchanged"] += 1
                continue
            if kind == "runs":
                for other in updated["runs"].values():
                    if possible_duplicate(item, other):
                        raise ValueError(f"Возможный дубль {item_id} и {other['id']}; нужна сверка")
            updated[kind][item_id] = item
            counts["added"] += 1
    check_active_plans(updated["plans"])
    for plan in updated["plans"].values():
        if plan.get("supersedes") and plan["supersedes"] not in updated["plans"]:
            raise ValueError(f"Не найдена предыдущая версия плана: {plan['id']}")
        for session in plan["sessions"]:
            if session["status"] == "completed" and session.get("run_id") not in updated["runs"]:
                raise ValueError(f"Выполненная тренировка без записи пробежки: {session['id']}")
    if counts["added"]:
        save(root, updated)
    return counts


def update_checkin(root: Path, run_id: str, pain: str | None, next_day: str | None, note: str | None, effort: int | None = None) -> bool:
    data = load(root)
    if run_id not in data["runs"]:
        raise ValueError(f"Пробежка не найдена: {run_id}")
    if pain is not None and pain not in ALLOWED_PAIN:
        raise ValueError("pain: unknown, yes или no")
    if next_day is not None and next_day not in ALLOWED_RECOVERY:
        raise ValueError("next-day: unknown, normal, unusual или not_recovered")
    if effort is not None and not 1 <= effort <= 10:
        raise ValueError("effort: число от 1 до 10")
    before = copy.deepcopy(data["checkins"].get(run_id, {"run_id": run_id}))
    item = copy.deepcopy(before)
    updates =(("pain", pain), ("next_day", next_day), ("note", note), ("effort_low", effort), ("effort_high", effort))
    for key, value in updates:
        if value is not None:
            item[key] = value
    keys = [key for key, _ in updates]
    if all(item.get(key) == before.get(key) for key in keys):
        return False
    changed = {key: {"old": before.get(key), "new": item.get(key)} for key in keys if before.get(key) != item.get(key)}
    recorded_at = datetime.now().astimezone().isoformat(timespec="seconds")
    item.setdefault("revisions", []).append({"recorded_at": recorded_at, "source": "user_input", "changes": changed})
    item["updated_at"] = recorded_at
    item["updated_by"] = "user_input"
    data["checkins"][run_id] = item
    save(root, data)
    return True


PLAN_TRANSITIONS = {("active", "closed"), ("active", "superseded"), ("draft", "active"), ("draft", "superseded")}


def set_plan_status(root: Path, plan_id: str, status: str) -> bool:
    data = load(root)
    if plan_id not in data["plans"]:
        raise ValueError(f"План не найден: {plan_id}")
    plan = data["plans"][plan_id]
    if plan["status"] == status:
        return False
    if (plan["status"], status) not in PLAN_TRANSITIONS:
        raise ValueError(f"Нельзя перевести план {plan_id} из {plan['status']} в {status}")
    plan.setdefault("status_revisions", []).append({"recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"), "from": plan["status"], "to": status})
    plan["status"] = status
    check_active_plans(data["plans"])
    save(root, data)
    return True


def stale_sources(root: Path, data: dict) -> list[str]:
    """Local sources (screenshots, plans, manifests) that changed or vanished after they were recorded."""
    stale = []
    for kind in ("runs", "checkins", "plans"):
        for item_id, item in data[kind].items():
            for relative, expected in item.get("source_hashes", {}).items():
                try:
                    actual = source_hashes(root, [relative])[relative]
                except ValueError:
                    actual = None
                if actual != expected:
                    stale.append(f"{kind}/{item_id}: {relative}")
    return stale


def export_notes(root: Path, data: dict) -> list[str]:
    """Apple exports change or get deleted after import; the runs are already in the journal, so this is information, not an error."""
    notes = []
    manifests = {relative for run in data["runs"].values() for relative in run.get("source_hashes", {}) if relative.endswith("-manifest.json")}
    for relative in sorted(manifests):
        path = root / relative
        if not path.is_file():
            continue
        manifest = json.loads(path.read_text())
        if manifest.get("kind") != "apple_xml_snapshot":
            continue
        try:
            current = Path(manifest["source_path"]).stat()
            unchanged = (current.st_size, current.st_mtime_ns) == (manifest["source_bytes"], manifest["source_mtime_ns"])
        except FileNotFoundError:
            unchanged = False
        if not unchanged:
            notes.append(manifest.get("export_date") or "без даты")
    if not notes:
        return []
    return [f"Выгрузки «Здоровья» после импорта удалены или заменены ({len(notes)}, последняя от {max(notes)}). Пробежки из них уже в журнале, это не ошибка."]


def plural(count: int, one: str, few: str, many: str) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} {one}"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} {few}"
    return f"{count} {many}"


def clock(seconds: int | None) -> str:
    if seconds is None:
        return "неизвестно"
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def plan_lines(plan: dict) -> list[str]:
    return [f"- {s['planned_date']}: {s['label']}" for s in sorted(plan["sessions"], key=lambda s: s["planned_date"]) if s["status"] == "planned"]


def state(root: Path, as_of: date) -> str:
    data = load(root)
    recent_start = as_of - timedelta(days=41)
    history = [r for r in data["runs"].values() if parse_day(r["date"]) <= as_of]
    runs = sorted((r for r in data["runs"].values() if recent_start <= parse_day(r["date"]) <= as_of), key=lambda r: (r["date"], r.get("start_local") or ""))
    week_start = as_of - timedelta(days=as_of.weekday())
    this_week = [r for r in runs if parse_day(r["date"]) >= week_start]
    total = sum((Decimal(str(r["distance_km"])) for r in this_week), Decimal(0))
    active = sorted((p for p in data["plans"].values() if p["status"] == "active"), key=lambda p: p["week_start"])
    current = next((p for p in active if parse_day(p["week_start"]) <= as_of <= parse_day(p["week_end"])), None)
    upcoming = [p for p in active if parse_day(p["week_start"]) > as_of]
    manifests = {relative for run in data["runs"].values() for relative in run.get("source_hashes", {}) if relative.endswith("-manifest.json")}
    apple = [json.loads((root / relative).read_text()) for relative in manifests if (root / relative).is_file()]
    apple = [item for item in apple if item.get("kind") == "apple_xml_snapshot"]
    coverage = "Данные: пробежки, внесённые со скринов и из отчётов; полная выгрузка «Здоровья» не подключена."
    if apple:
        latest = max(apple, key=lambda item: item.get("export_date") or "")
        coverage = f"Данные: выгрузка «Здоровья» от {latest['export_date']} (пробежки с {latest['since']}), после неё – скрины и отчёты."
    hae_runs = [r for r in history if r.get("hae_id")]
    if hae_runs:
        coverage += f" Health Auto Export: последняя пробежка из него {max(r['date'] for r in hae_runs)}."
    history_km = sum((Decimal(str(r["distance_km"])) for r in history), Decimal(0))
    history_range = f"{min(r['date'] for r in history)} – {max(r['date'] for r in history)}" if history else "нет записей"
    lines = [
        f"# Бег: сводка на {as_of.isoformat()}", "", coverage, "",
        f"В журнале: {plural(len(history), 'пробежка', 'пробежки', 'пробежек')} ({history_range}), {history_km:.2f} км.",
        f"Эта неделя: {plural(len(this_week), 'пробежка', 'пробежки', 'пробежек')}, {total:.2f} км.",
        f"Последние 6 недель: {plural(len(runs), 'пробежка', 'пробежки', 'пробежек')}.",
    ]
    if runs:
        last = runs[-1]
        check = data["checkins"].get(last["id"], {})
        effort = "неизвестно"
        if check.get("effort_low") is not None:
            low, high = check["effort_low"], check["effort_high"]
            effort = f"{low}/10" if low == high else f"{low}–{high}/10"
        lines += ["", f"Последняя пробежка: {last['date']}, {last['distance_km']} км, время тренировки {clock(last.get('workout_seconds'))}; источник: {', '.join(last['source_hashes'])}.",
                  f"Усилие: {effort}. Боль: {check.get('pain', 'unknown')}. Следующее утро: {check.get('next_day', 'unknown')}."]
    lines += ["", f"Действующий план: {current['id'] if current else 'на эту дату нет'}."]
    if current:
        lines += plan_lines(current)
    for plan in upcoming:
        lines += [f"Следующий план: {plan['id']} (с {plan['week_start']})."] + plan_lines(plan)
    drafts = sorted((p for p in data["plans"].values() if p["status"] == "draft" and parse_day(p["week_end"]) >= as_of), key=lambda p: p["week_start"])
    for plan in drafts:
        lines += [f"Черновик плана: {plan['id']} (с {plan['week_start']}), включить: set-plan-status {plan['id']} active."] + plan_lines(plan)
    stale = stale_sources(root, data)
    lines += ["", "Изменились или исчезли файлы-источники:" if stale else "Файлы-источники на месте."]
    lines.extend(f"- {item}" for item in stale)
    if stale:
        lines.append("Сверь эти записи до нового совета. Правки плана делай новой версией в новом файле, старый файл не меняй.")
    notes = export_notes(root, data)
    if notes:
        lines += [""] + notes
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальный журнал и сводка бега")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import-batch", help="Импорт проверенного JSON-пакета")
    imp.add_argument("path", type=Path)
    check = sub.add_parser("checkin", help="Дополнить ощущения после пробежки")
    check.add_argument("run_id")
    check.add_argument("--pain", choices=sorted(ALLOWED_PAIN))
    check.add_argument("--next-day", choices=sorted(ALLOWED_RECOVERY))
    check.add_argument("--note")
    check.add_argument("--effort", type=int, help="Усилие от 1 до 10 со слов человека")
    plan = sub.add_parser("set-plan-status", help="Сменить статус плана: active (из draft), closed, superseded")
    plan.add_argument("plan_id")
    plan.add_argument("status", choices=["active", "closed", "superseded"])
    view = sub.add_parser("state", help="Показать или записать текущую сводку")
    view.add_argument("--as-of", type=parse_day, default=today())
    view.add_argument("--write", action="store_true")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if args.command == "import-batch":
        path = args.path.expanduser()
        if not path.is_file() and (root / path).is_file():
            path = root / path  # путь внутри папки журнала, например run-os/batches/...
        print(json.dumps(import_batch(root, json.loads(path.read_text())), ensure_ascii=False))
    elif args.command == "checkin":
        print("Обновлено" if update_checkin(root, args.run_id, args.pain, args.next_day, args.note, args.effort) else "Без изменений")
    elif args.command == "set-plan-status":
        print("Обновлено" if set_plan_status(root, args.plan_id, args.status) else "Без изменений")
    else:
        output = state(root, args.as_of)
        if args.write:
            path = root / STATE_DIR / "state.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.parent.chmod(0o700)
            path.write_text(output)
            path.chmod(0o600)
            print(path)
        else:
            print(output, end="")


if __name__ == "__main__":
    main()
