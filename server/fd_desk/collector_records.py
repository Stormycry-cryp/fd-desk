import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from datetime import time as day_time
from pathlib import Path

from .collector_browser import CollectorBrowser, atomic_json
from .collector_review import review_collection
from .core import ROOT, ApiProblem

SCOPE = ROOT / "collector/scope.json"
TOOLS = ROOT / "skills/fddata/scripts"
DOM = ROOT / "collector/records_dom.js"
DOWNLOAD_PATTERN = "FD生成记录导出*.xlsx"
SECOND = timedelta(seconds=1)


def run_tool(name, *args, diagnostics):
    result = subprocess.run([sys.executable, str(TOOLS / f"{name}.py"), *map(str, args)],
                            check=False, capture_output=True, timeout=300)
    if result.returncode:
        atomic_json(diagnostics / "validation-error.json", {"tool": name, "exitCode": result.returncode,
                    "stderr": result.stderr.decode("utf-8", errors="replace")[-8192:]})
        raise ApiProblem(422, "collector_validation_failed", f"导出核验未通过（{name}）")


def download_file(browser, source, scope, downloads, pending):
    deadline = time.monotonic() + 95
    previous = None
    while time.monotonic() < deadline:
        candidates = []
        for file in downloads.glob(DOWNLOAD_PATTERN):
            stat = file.stat()
            if file.name not in pending["before"] and stat.st_mtime_ns >= pending["earliestMs"] * 1_000_000:
                candidates.append((file, stat.st_size, stat.st_mtime_ns))
        if len(candidates) > 1:
            raise ApiProblem(409, "collector_download_ambiguous", "出现多个新下载文件，无法确认导出文件归属")
        if candidates:
            candidate = candidates[0]
            if candidate[1] and candidate == previous:
                return candidate[0]
            previous = candidate
        status = browser.run(source, action="exportStatus", scope=scope)
        if (pending.get("startedMs") and status["failedAttempt"] == pending["startedMs"]
                and status["open"] and not status["busy"] and not candidates):
            pending["failed"] = True
            raise ApiProblem(503, "collector_export_failed", "页面明确报告导出失败，提交记录已保留")
        time.sleep(.5)
    raise ApiProblem(503, "collector_download_pending", "尚未确认本次下载结果，已保留提交记录以避免重复导出")


def collect_records(data, directory, day):
    directory.mkdir(parents=True, exist_ok=True)
    reports = directory / "reports"
    reports.mkdir(exist_ok=True)
    state_path = directory / "batches.json"
    state = json.loads(state_path.read_text()) if state_path.is_file() else {"done": [], "pending": None}
    scope = json.loads(SCOPE.read_text())
    bounds = datetime.combine(day, day_time.min), datetime.combine(day, day_time(23, 59, 59))
    start, end = (value.isoformat(sep=" ") for value in bounds)
    output = directory / f"FD_在约体验_{day:%Y%m%d}-{day:%Y%m%d}.csv.gz"
    report_path = output.with_suffix(".validation.json")
    if not (output.is_file() and report_path.is_file()):
        browser = CollectorBrowser(data, "records")
        source = DOM.read_text()
        downloads = Path.home() / "Downloads"

        def render(action, **options):
            browser.run(source, action=action, scope=scope, **options)
            return browser.wait(source, "state", scope=scope, seconds=50,
                                accept=lambda result: result and "result" in result)["result"]

        def finish_batch():
            pending = state["pending"]
            index = len(state["done"])
            target = directory / f"batch-{index:03}.xlsx"
            report = reports / f"batch-{index:03}.json"
            if not target.is_file():
                try:
                    file = download_file(browser, source, scope, downloads, pending)
                finally:
                    if pending.get("failed"):
                        atomic_json(state_path, state)
                partial = target.with_suffix(".partial")
                with partial.open("wb") as retained, file.open("rb") as downloaded:
                    shutil.copyfileobj(downloaded, retained)
                shutil.copystat(file, partial)
                partial.replace(target)
            if not report.is_file():
                run_tool("validate_export", target, "--expected", pending["count"], "--start", pending["start"],
                         "--end", pending["end"], "--started-ms", pending.get("startedMs", pending["earliestMs"]),
                         "--scope", SCOPE, "--report", report, diagnostics=directory)
            verified = json.loads(report.read_text())
            state["done"].append({key: pending[key] for key in ("start", "end", "count")} | {"startedMs": verified["started_ms"]})
            state["pending"] = None
            atomic_json(state_path, state)

        pending = state["pending"]
        if pending and pending.get("failed"):
            browser.run(source, action="closeFailedExport", scope=scope, startedMs=pending["startedMs"])
            browser.wait(source, "exportStatus", scope=scope, seconds=5, accept=lambda status: not status["open"])
            state["pending"] = None
            if not state["done"]:
                state.pop("independent", None)
            atomic_json(state_path, state)
        elif pending:
            finish_batch()
        filters = directory / "filters.json"
        atomic_json(filters, render("filters"))
        fresh = None
        if "independent" not in state:
            fresh = render("query", start=start, end=end)
            state["independent"] = fresh
            atomic_json(state_path, state)

        def collect_range(first, last, query=None):
            first_text, last_text = first.isoformat(sep=" "), last.isoformat(sep=" ")
            if query is None:
                query = render("query", start=first_text, end=last_text)
            if query["count"] == 0:
                if not query.get("emptyConfirmed"):
                    raise ApiProblem(422, "collector_empty_unconfirmed", "页面未确认本批次没有记录")
                state["done"].append({"start": first_text, "end": last_text, "count": 0,
                                      "startedMs": query["queriedAt"], "source": "empty_page"})
                atomic_json(state_path, state)
                return
            if query["count"] > 15000:
                if last - first < timedelta(hours=1):
                    raise ApiProblem(422, "collector_batch_size", "采集范围已缩至一小时仍超过单批上限")
                offset = timedelta(seconds=int((last - first).total_seconds()) // 2)
                collect_range(first, first + offset)
                collect_range(first + offset + SECOND, last)
                return
            browser.run(source, action="prepareExport", start=first_text, end=last_text, scope=scope, queriedAt=query["queriedAt"])
            state["pending"] = {**query, "before": sorted(path.name for path in downloads.glob(DOWNLOAD_PATTERN)),
                                "earliestMs": time.time_ns() // 1_000_000}
            atomic_json(state_path, state)
            state["pending"].update(browser.run(source, action="submit", start=first_text, end=last_text, scope=scope))
            atomic_json(state_path, state)
            finish_batch()

        first = datetime.fromisoformat(state["done"][-1]["end"]) + SECOND if state["done"] else bounds[0]
        if first <= bounds[1]:
            collect_range(first, bounds[1], fresh if first == bounds[0] else None)
        runs = directory / "runs.json"
        manifest = directory / "manifest.json"
        atomic_json(runs, state["done"])
        if not manifest.is_file():
            run_tool("build_manifest", "--runs", runs, "--reports-dir", reports, "--scope", SCOPE,
                     "--start", start, "--end", end, "--expected-total", state["independent"]["count"], "--output", manifest,
                     diagnostics=directory)
        run_tool("combine_exports", manifest, output, diagnostics=directory)

    report = json.loads(report_path.read_text())
    filters = json.loads((directory / "filters.json").read_text())
    evidence = {"type": "生成记录", "date": day.isoformat(), "filters": filters, "scope": scope,
                "independentQuery": state["independent"], "batches": state["done"],
                "validatedRows": report["actual_rows"], "duplicates": report["exact_duplicate_rows"],
                "checksum": report["csv_sha256"], "output": str(output.resolve())}
    review_collection(data, directory / "review", evidence)
    (directory / "validation-error.json").unlink(missing_ok=True)
    return output
