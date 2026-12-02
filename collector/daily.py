import argparse
import fcntl
import hashlib
import json
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from fd_desk.account_collection import collect_accounts
from fd_desk.accounts import Accounts
from fd_desk.collector_records import collect_records
from fd_desk.core import ROOT, ZONE, ApiProblem, digest, dump, now
from fd_desk.ingest import fingerprint, import_file, load_validation
from fd_desk.store import Store

START = date(2026, 9, 10)
SCOPE = ROOT / "collector/scope.json"


class ExportResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: str
    outputFile: str | None
    reason: str | None


def write_state(path, state):
    temporary = path.with_suffix(".partial")
    temporary.write_text(dump(state))
    temporary.replace(path)


def days_between(start, end):
    return [start + timedelta(days=index) for index in range(max(0, (end - start).days + 1))]


def plan(store, state, today):
    yesterday = today - timedelta(days=1)
    with store.connection() as conn:
        coverage = {line: {row[0] for row in conn.execute("SELECT day FROM coverage WHERE line=?", (line,))} for line in ("inspiration", "video")}
    known = coverage["inspiration"] & coverage["video"]
    missing = {day for day in days_between(START, yesterday) if day.isoformat() not in known}
    yesterday_due = yesterday >= START and state.get("days", {}).get(yesterday.isoformat(), {}).get("refreshedFor") != today.isoformat()
    due = [yesterday] if yesterday_due or yesterday in missing else []
    dates = due + sorted(missing - {yesterday}, reverse=True)
    return sorted(dates, key=lambda day: not export_pending(store, state, day))


def export_pending(store, state, day):
    entry = state.get("days", {}).get(day.isoformat(), {})
    active = entry.get("activeRun")
    if not active:
        return False
    run = Path(active).resolve()
    root = (store.directory / "collector" / day.isoformat()).resolve()
    if run.name != "program" or run.parent.parent != root:
        return False
    state_path = run / "batches.json"
    if not state_path.is_file():
        return False
    batches = json.loads(state_path.read_text())
    pending = batches["pending"]
    return bool(pending and not pending.get("failed")
                and not (run / f"batch-{len(batches['done']):03}.xlsx").is_file())


def scheduled_plan(store, state, current):
    return plan(store, state, current.date()) if current.hour >= 1 else []


def record_failure(state, state_path, day, detail):
    attempted = now()
    state.setdefault("days", {}).setdefault(day.isoformat(), {}).update(
        state="blocked", error=detail, lastAttemptAt=attempted)
    state.update(lastError=detail, lastAttemptAt=attempted)
    write_state(state_path, state)


def coverage_version(store, day):
    first = day.isoformat()
    last = (day + timedelta(days=1)).isoformat()
    hashes = []
    with store.connection() as conn:
        covered = sorted(row[0] for row in conn.execute("SELECT line FROM coverage WHERE day=?", (first,)))
        rows = conn.execute("SELECT payload FROM tasks WHERE line IN ('inspiration','video','other') AND created_at>=? AND created_at<?", (first, last))
        for row in rows:
            payload = json.loads(row[0])
            payload.pop("row_no", None)
            payload.pop("row_key", None)
            hashes.append(hashlib.sha256(dump(payload).encode()).digest())
    value = hashlib.sha256(dump([first, covered]).encode())
    for item in sorted(hashes):
        value.update(item)
    return value.hexdigest()


def queue_ready_collection(store, state, state_path, today):
    target = today - timedelta(days=1)
    entry = state.get("days", {}).get(target.isoformat(), {})
    if entry.get("state") != "done" or entry.get("refreshedFor", "") < today.isoformat():
        return False
    with store.connection() as conn:
        covered = {row[0] for row in conn.execute("SELECT line FROM coverage WHERE day=?", (target.isoformat(),))}
        account = conn.execute("SELECT taken_at,fingerprint FROM account_runs WHERE state='done' ORDER BY taken_at DESC,rowid DESC LIMIT 1").fetchone()
    if not {"inspiration", "video"} <= covered or not account or not account["taken_at"] or account["taken_at"][:10] != today.isoformat() or not account["fingerprint"]:
        return False
    if "analysisVersion" not in entry:
        entry["analysisVersion"] = coverage_version(store, target)
        write_state(state_path, state)
    versions = sorted((day, value["analysisVersion"]) for day, value in state["days"].items() if value.get("analysisVersion"))
    event_key = "collector:" + digest(dump([target.isoformat(), account["fingerprint"], versions]))
    from fd_desk.pipeline import queue_event
    queue_event(store, event_key=event_key)
    return True


def seed_verified_freshness(store, state):
    checked = set(state.get("checkedSources", []))
    inbox = store.directory / "inbox"
    for path in inbox.glob("*.csv.gz"):
        report_path = path.with_suffix(".validation.json")
        if not report_path.is_file():
            continue
        report = json.loads(report_path.read_text())
        checksum = report["csv_sha256"]
        if checksum in checked:
            continue
        with store.connection() as conn:
            imported = conn.execute("SELECT value FROM metadata WHERE key=?", (f"source:{checksum}",)).fetchone()
        if not imported:
            continue
        validated = load_validation(path, fingerprint(path), SCOPE)
        for batch in validated["batches"]:
            if not batch.get("started_ms") or not batch["start"].endswith("00:00:00") or not batch["end"].endswith("23:59:59"):
                continue
            extracted = datetime.fromtimestamp(batch["started_ms"] / 1000, ZONE).date().isoformat()
            for day in days_between(date.fromisoformat(batch["start"][:10]), date.fromisoformat(batch["end"][:10])):
                entry = state.setdefault("days", {}).setdefault(day.isoformat(), {})
                if entry.get("refreshedFor", "") < extracted:
                    entry.update(state="done", refreshedFor=extracted, source=str(path.resolve()), sha256=checksum, rows=validated["days"].get(day.isoformat(), 0))
                    entry.pop("analysisVersion", None)
        checked.add(checksum)
    state["checkedSources"] = sorted(checked)


def collect_day(store, state, state_path, day, today):
    key = day.isoformat()
    entry = state.setdefault("days", {}).setdefault(key, {})
    if "analysisBefore" not in entry:
        entry["analysisBefore"] = coverage_version(store, day)
        write_state(state_path, state)
    day_directory = (store.directory / "collector" / key).resolve()
    directory = day_directory / today.isoformat()
    prior = entry.get("activeRun") or (entry.get("lastRun") if entry.get("state") == "blocked" else None)
    if prior and Path(prior).name.startswith("codex-"):
        previous = Path(prior).resolve()
        if not previous.is_relative_to(day_directory) or not previous.name.startswith("codex-") or previous.parent.parent != day_directory:
            raise ApiProblem(422, "invalid_collector_state", "上次采集目录不属于目标日期")
        directory = previous.parent
    directory.mkdir(parents=True, exist_ok=True)
    process_path = Path(prior) / "process.json" if prior and Path(prior).name.startswith("codex-") else None
    if process_path and process_path.is_file():
        process = json.loads(process_path.read_text())
        started = subprocess.run(["ps", "-p", str(process["pid"]), "-o", "lstart="], check=False, capture_output=True, text=True).stdout.strip()
        if started and started == process.get("processStart"):
            raise ApiProblem(409, "collection_still_running", "上次 Codex CLI 进程仍在执行，需要等待原任务完成")
    answer = Path(prior) / "answer.json" if process_path else None
    result = None
    if answer and answer.is_file():
        result = ExportResult.model_validate_json(answer.read_text())
    if result is None or result.state != "done":
        existing = Path(prior).resolve() if prior and Path(prior).name == "program" else None
        if existing and (not existing.is_relative_to(day_directory) or existing.parent.parent != day_directory):
            raise ApiProblem(422, "invalid_collector_state", "上次采集目录不属于目标日期")
        run_directory = existing or directory / "program"
        directory = run_directory.parent
        entry.update(state="running", activeRun=str(run_directory), lastRun=str(run_directory), startedAt=now())
        write_state(state_path, state)
        source = collect_records(store.directory, run_directory, day).resolve()
    else:
        if not result.outputFile:
            raise ApiProblem(422, "invalid_collector_output", "历史采集缺少已完成文件")
        source = Path(result.outputFile).resolve()
    if not source.is_relative_to(directory.resolve()) or not source.name.endswith(".csv.gz"):
        raise ApiProblem(422, "invalid_collector_output", "采集结果超出本次数据目录")
    checksum = fingerprint(source)
    report = load_validation(source, checksum, SCOPE)
    if not report or report["requested_start"] != key + " 00:00:00" or report["requested_end"] != key + " 23:59:59":
        raise ApiProblem(422, "invalid_collector_output", "采集报告未覆盖目标完整日期")
    if report.get("expected_total_ui") != report["actual_rows"]:
        raise ApiProblem(422, "independent_count_required", "每日采集必须具有独立页面总数并与导出相符")
    extraction_times = [batch.get("started_ms") for batch in report["batches"]]
    current_ms = int(datetime.now(ZONE).timestamp() * 1000)
    if not extraction_times or any(type(value) is not int or not 0 < value <= current_ms for value in extraction_times):
        raise ApiProblem(422, "invalid_extraction_time", "采集报告缺少有效的实际提取时间")
    refreshed_for = datetime.fromtimestamp(min(extraction_times) / 1000, ZONE).date().isoformat()
    inbox = store.directory / "inbox"
    inbox.mkdir(exist_ok=True)
    targets = [(inbox / path.name, path) for path in (source, source.with_suffix(".validation.json"))]
    for target, _ in targets:
        if target.is_symlink():
            if not target.resolve().is_relative_to((store.directory / "collector").resolve()):
                raise ApiProblem(409, "inbox_conflict", "每日导入路径已有其他来源的引用")
        elif target.exists():
            raise ApiProblem(409, "inbox_conflict", "每日导入路径已有文件")
    with store.connection() as conn:
        recorded = conn.execute("SELECT value FROM metadata WHERE key=?", (f"source:{checksum}",)).fetchone()
        import_id = json.loads(recorded[0]).get("importId") if recorded and prior else None
        imported = conn.execute("SELECT job FROM imports WHERE id=?", (import_id,)).fetchone() if import_id else None
    job = json.loads(imported[0]) if imported else import_file(store, source, replace_range=True, scope=SCOPE)
    for target, path in targets:
        if target.is_symlink() and target.resolve() == path:
            continue
        temporary = target.with_name(target.name + ".collector-link")
        if temporary.is_symlink() and temporary.resolve().is_relative_to((store.directory / "collector").resolve()):
            temporary.unlink()
        temporary.symlink_to(path)
        temporary.replace(target)
    version = coverage_version(store, day)
    if version != entry["analysisBefore"] or day == today - timedelta(days=1):
        entry["analysisVersion"] = version
    entry.pop("analysisBefore")
    entry.update(state="done", refreshedFor=refreshed_for, completedAt=now(), source=str(source), sha256=checksum, importId=job["id"], rows=job["rows"])
    entry.pop("activeRun", None)
    entry.pop("error", None)
    write_state(state_path, state)
    return {"day": key, "rows": job["rows"], "state": "done"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--scheduled", action="store_true")
    args = parser.parse_args()
    current = datetime.now(ZONE)
    if args.scheduled and current.hour < 1 and not args.plan:
        print(dump({"state": "waiting", "nextCollection": current.date().isoformat() + "T01:00:00+08:00"}))
        return
    store = Store()
    directory = store.directory / "collector"
    directory.mkdir(exist_ok=True)
    os.environ["TMPDIR"] = str(store.directory / "work")
    state_path = directory / "state.json"
    today = current.date()
    with (directory / "collector.lock").open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(dump({"state": "already_running"}))
            return
        for name in ("daily.log", "error.log"):
            log = directory / "logs" / name
            if log.is_file() and not log.is_symlink() and log.stat().st_size > 1024 * 1024:
                with log.open("rb") as source:
                    source.seek(-65536, os.SEEK_END)
                    retained = source.read()
                log.write_bytes(retained)
        state = json.loads(state_path.read_text()) if state_path.is_file() else {"days": {}}
        seed_verified_freshness(store, state)
        dates = [args.date] if args.date else (scheduled_plan(store, state, current) if args.scheduled else plan(store, state, today))
        if any(day < START or day >= today for day in dates):
            parser.error("采集日期必须在 2026-09-10 至昨天之间")
        if args.plan:
            print(dump({"days": [day.isoformat() for day in dates], "reviewMethod": "program"}))
            return
        latest_accounts = Accounts(store).status()["lastSuccessAt"]
        if not dates and latest_accounts and latest_accounts[:10] >= today.isoformat():
            queue_ready_collection(store, state, state_path, today)
            print(dump({"state": "up_to_date", "through": (today - timedelta(days=1)).isoformat()}))
            return
        failed = False
        for day in dates:
            try:
                print(dump(collect_day(store, state, state_path, day, today)), flush=True)
            except ApiProblem as error:
                record_failure(state, state_path, day, error.payload)
                print(dump({"day": day.isoformat(), **error.payload}), flush=True)
                failed = True
                if export_pending(store, state, day):
                    break
            except Exception as error:
                record_failure(state, state_path, day, {"code": "collector_execution_failed",
                    "message": f"采集执行失败：{type(error).__name__}"})
                raise
        if not failed:
            state.update(lastSuccessAt=now(), lastError=None)
            write_state(state_path, state)
        try:
            account_result = collect_accounts(store)
        except Exception as error:  # noqa: BLE001 账户采集单独记录失败，保留已经完成的生成记录导入。
            detail = error.payload if isinstance(error, ApiProblem) else {"code": "accounts_collection_failed", "message": f"账户采集失败：{type(error).__name__}"}
            state.update(accountsError=detail, accountsAttemptAt=now())
            write_state(state_path, state)
            print(dump({"accounts": detail}), flush=True)
            queue_ready_collection(store, state, state_path, today)
            raise SystemExit(1) from None
        state.update(accountsError=None, accountsAttemptAt=now())
        write_state(state_path, state)
        print(dump({"accounts": account_result}), flush=True)
        queue_ready_collection(store, state, state_path, today)
        if failed:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
