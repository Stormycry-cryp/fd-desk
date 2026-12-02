import csv
import gzip
import json
import subprocess
import sys

from fd_desk.core import ROOT
from fd_desk.ingest import import_file, parse_rows
from fd_desk.store import Store

TOOLS = ROOT / "skills/fddata/scripts"
SCOPE = ROOT / "collector/scope.json"


def run_tool(name, *args):
    subprocess.run([sys.executable, str(TOOLS / f"{name}.py"), *map(str, args)],
                   check=True, capture_output=True, text=True, timeout=120)


def test_real_exports_merge_old_and_region_columns_without_losing_data(tmp_path):
    old_directory = ROOT / "data/collector/2026-11-18/2026-11-19"
    old_report = json.loads((old_directory / "FD_在约体验_20261118-20261118.csv.validation.json").read_text())
    old = old_report["batches"][0]
    new_directory = ROOT / "data/collector/2026-11-19/2026-11-20/program"
    state = json.loads((new_directory / "batches.json").read_text())
    new = state["pending"] or state["done"][0]
    runs = [
        {"start": old["start"], "end": old["end"], "count": old["actual_rows"], "startedMs": old["started_ms"]},
        {key: new[key] for key in ("start", "end", "count", "startedMs")},
    ]
    reports = tmp_path / "reports"
    reports.mkdir()
    sources = [old_directory / "FD生成记录导出_20261118.xlsx", new_directory / "batch-000.xlsx"]
    for index, (source, run) in enumerate(zip(sources, runs)):
        run_tool("validate_export", source, "--expected", run["count"], "--start", run["start"],
                 "--end", run["end"], "--started-ms", run["startedMs"], "--scope", SCOPE,
                 "--report", reports / f"{index}.json")
    assert len(json.loads((reports / "0.json").read_text())["headers"]) == 15
    assert json.loads((reports / "1.json").read_text())["headers"][-1] == "用户区域"
    runs_path = tmp_path / "runs.json"
    runs_path.write_text(json.dumps(runs))
    manifest = tmp_path / "manifest.json"
    run_tool("build_manifest", "--runs", runs_path, "--reports-dir", reports, "--scope", SCOPE,
             "--start", runs[0]["start"], "--end", runs[-1]["end"],
             "--expected-total", sum(run["count"] for run in runs), "--output", manifest)
    output = tmp_path / "FD_在约体验_20261118-20261119.csv.gz"
    run_tool("combine_exports", manifest, output)
    report = json.loads(output.with_suffix(".validation.json").read_text())
    assert report["columns"][-1] == "用户区域"
    with gzip.open(output, "rt", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        regions = [(row["时间"][:10], row["用户区域"]) for row in reader]
    assert all(not value for day, value in regions if day == "2026-11-18")
    assert any(value for day, value in regions if day == "2026-11-19")
    expected = {row["row_key"]: row for source in sources for row in parse_rows(source)}
    actual = {row["row_key"]: row for row in parse_rows(output)}
    for row in expected.values():
        row.pop("row_no")
    for row in actual.values():
        row.pop("row_no")
    assert actual == expected
    store = Store(tmp_path / "database")
    first = import_file(store, output, replace_range=True, scope=SCOPE)
    second = import_file(store, output, replace_range=True, scope=SCOPE)
    assert first["state"] == second["state"] == "done"
    assert first["rows"] == second["updated"] == report["actual_rows"]
    assert second["inserted"] == 0
    with store.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == first["rows"]
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE json_extract(payload, '$.user_region')<>''").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM coverage").fetchone()[0] == 4
