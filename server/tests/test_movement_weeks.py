import json
import shutil
import sqlite3
from contextlib import closing
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from fd_desk.core import ROOT, ApiProblem, shift_week
from fd_desk.engine import Engine
from fd_desk.exports import Exports
from fd_desk.jobs import Jobs
from fd_desk.model_runner import ModelRunner
from fd_desk.movements import MovementResult, Movements
from fd_desk.movements import mount as mount_movements
from fd_desk.pipeline import Pipeline
from fd_desk.profiles import Profiles, mount
from fd_desk.query_cache import QueryCache
from fd_desk.rework_store import Repo
from fd_desk.store import Store


@pytest.fixture
def movement_workspace(tmp_path):
    source = ROOT / "data/fd-desk.db"
    if not source.is_file():
        pytest.skip("需要真实生成记录和已完成的变动分析")
    store = Store(tmp_path)
    repo = Repo(store)
    jobs = Jobs(repo, store)
    context = SimpleNamespace(store=store, repo=repo, jobs=jobs, engine=Engine(store), cache=QueryCache(store))
    try:
        with closing(sqlite3.connect(store.path, uri=True)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("ATTACH DATABASE ? AS original", (f"{source.as_uri()}?mode=ro",))
            candidate = conn.execute("""
                SELECT enterprise_id FROM original.rework_objects
                WHERE kind='movement' AND state='done'
                GROUP BY enterprise_id HAVING COUNT(DISTINCT week)>1
                ORDER BY enterprise_id LIMIT 1
            """).fetchone()
            if candidate is None:
                pytest.skip("需要同一家企业在两个周的真实变动分析")
            enterprise = candidate[0]
            conn.execute("INSERT INTO enterprises SELECT * FROM original.enterprises WHERE id=?", (enterprise,))
            conn.execute("""
                INSERT INTO tasks(row_key,enterprise_id,line,week,created_at,file_order,row_no,payload)
                SELECT row_key,enterprise_id,line,week,created_at,file_order,row_no,payload
                FROM original.tasks WHERE enterprise_id=?
            """, (enterprise,))
            conn.execute("INSERT INTO coverage SELECT * FROM original.coverage")
            conn.execute("""
                INSERT INTO rework_objects SELECT * FROM original.rework_objects
                WHERE enterprise_id=? AND kind IN ('profile','annotation')
            """, (enterprise,))
            conn.execute("INSERT INTO notes SELECT * FROM original.notes WHERE enterprise_id=?", (enterprise,))
            analyses = [json.loads(row[0]) for row in conn.execute("""
                SELECT value FROM original.rework_objects
                WHERE kind='movement' AND enterprise_id=? AND state='done' ORDER BY week,id
            """, (enterprise,))]
        context.profiles = Profiles(context)
        context.movements = Movements(context)
        context.model = ModelRunner(store)
        for item in analyses:
            original = source.parent / "analysis" / item["id"]
            if original.is_dir():
                destination = store.directory / "analysis" / item["id"]
                destination.mkdir(parents=True)
                for filename in ("input.json", "answer.json"):
                    if (original / filename).is_file():
                        shutil.copyfile(original / filename, destination / filename)
        app = FastAPI()

        @app.exception_handler(ApiProblem)
        async def api_problem(request, error):
            return JSONResponse(error.payload, status_code=error.status)

        mount(app, context)
        mount_movements(app, context)
        with TestClient(app) as client:
            yield client, context, enterprise, analyses
    finally:
        jobs.shutdown()
        store.close()


def test_profile_week_selection_and_completed_result_visibility(movement_workspace):
    client, context, enterprise, analyses = movement_workspace
    endpoint = f"/api/profiles/{enterprise}"
    before = client.get(endpoint).json()
    assert before["movements"] == []
    for item in analyses:
        context.repo.save("movement", item)
    unscoped = client.get(endpoint).json()
    fresh = [item for item in analyses if context.engine.movement_facts.current(item)]
    assert fresh
    assert {item["id"] for item in unscoped["movements"]} == {item["id"] for item in fresh}
    for week in sorted({item["week"] for item in analyses}) + [shift_week(max(item["week"] for item in analyses), 1)]:
        expected = [item for item in unscoped["movements"] if item["week"] == week]
        response = client.get(endpoint, params={"week": week})
        assert response.status_code == 200
        assert response.json() == {**unscoped, "movements": expected}
        batch = client.get("/api/profiles", params={"ids": enterprise, "week": week})
        assert batch.status_code == 200 and batch.json() == [response.json()]
        for line in ("inspiration", "video"):
            roster = client.get("/api/profiles/roster", params={"line": line, "week": week})
            assert roster.status_code == 200
            row = next(row for row in roster.json() if row["enterpriseId"] == enterprise)
            visible = [item for item in expected if item["line"] == line]
            assert (row["movement"] is None) == (not visible)
            if visible:
                assert row["movement"]["id"] in {item["id"] for item in visible}
    assert context.profiles.record(enterprise)["headline"] == before["headline"]
    assert client.get(endpoint).json() == unscoped


@pytest.mark.parametrize("week", ("2026-11-10", "invalid"))
def test_profile_week_validation(movement_workspace, week):
    client, _, enterprise, _ = movement_workspace
    for endpoint, params in ((f"/api/profiles/{enterprise}", {"week": week}),
                             ("/api/profiles", {"ids": enterprise, "week": week})):
        response = client.get(endpoint, params=params)
        assert response.status_code == 422
        assert response.json()["code"] == "invalid_week"


def fresh_analysis(context, analyses):
    item = next(item for item in reversed(analyses) if context.engine.movement_facts.current(item))
    context.repo.save("movement", item)
    return item


def remove_real_task(context, item):
    with context.store.connection() as conn:
        row = conn.execute("""
            SELECT row_key,enterprise_id,line,week,created_at,file_order,row_no,payload
            FROM tasks WHERE enterprise_id=? AND line=? AND week=? ORDER BY created_at DESC LIMIT 1
        """, (item["enterprise"]["id"], item["line"], item["week"])).fetchone()
        assert row is not None
        conn.execute("DELETE FROM tasks WHERE row_key=?", (row["row_key"],))
        return tuple(row)


def test_updated_records_hide_completed_analysis_everywhere(movement_workspace):
    from fd_desk.views import mover_reason

    client, context, enterprise, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    query = {"line": item["line"], "week": item["week"]}
    assert client.get("/api/movements", params=query).json()[0]["id"] == item["id"]
    before_roster = client.get("/api/profiles/roster", params=query).json()
    assert next(row for row in before_roster if row["enterpriseId"] == enterprise)["movement"]["id"] == item["id"]
    before = context.profiles.record(enterprise)
    row = remove_real_task(context, item)
    revision = context.store.revisions()
    assert not context.engine.movement_facts.current(item)
    assert client.get("/api/movements", params=query).json() == []
    assert client.get(f"/api/profiles/{enterprise}", params={"week": item["week"]}).json()["movements"] == []
    roster = client.get("/api/profiles/roster", params=query).json()
    assert next(row for row in roster if row["enterpriseId"] == enterprise)["movement"] is None
    detail = client.get(f"/api/movements/{item['id']}").json()
    assert detail["state"] == "failed" and detail["error"]["code"] == "movement_data_changed"
    assert detail["headline"] == "" and detail["reasons"] == [] and detail["action"] is None
    assert "_sourceFingerprint" not in detail
    assert mover_reason(context.engine, item["line"], item["week"],
                        {"enterprise": item["enterprise"], **detail["change"]}) != item["headline"]
    content, _ = Exports(context).render("movements", query)
    book = load_workbook(BytesIO(content), read_only=True)
    try:
        assert len(list(book.active.iter_rows(values_only=True))) == 1
    finally:
        book.close()
    assert context.profiles.record(enterprise) == before
    assert context.store.revisions() == revision
    assert context.repo.find("job") == []
    with context.store.connection() as conn:
        conn.execute("INSERT INTO tasks(row_key,enterprise_id,line,week,created_at,file_order,row_no,payload) VALUES (?,?,?,?,?,?,?,?)", row)
    assert context.engine.movement_facts.current(item)
    assert client.get(f"/api/movements/{item['id']}").json() == context.movements.present(item)
    assert client.get("/api/profiles/roster", params=query).json() == before_roster


def test_coverage_changes_invalidate_analysis_without_changing_task_counts(movement_workspace):
    _, context, _, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    facts, fingerprint = context.engine.movement_facts.snapshot(item["enterprise"]["id"], item["line"], item["week"])
    with context.store.connection() as conn:
        covered = conn.execute("SELECT * FROM coverage WHERE line=? AND day>=? ORDER BY day LIMIT 1",
                               (item["line"], item["week"])).fetchone()
        conn.execute("DELETE FROM coverage WHERE line=? AND day=?", (covered["line"], covered["day"]))
    changed, changed_fingerprint = context.engine.movement_facts.snapshot(item["enterprise"]["id"], item["line"], item["week"])
    assert changed["history"] == facts["history"]
    assert changed_fingerprint != fingerprint
    assert not context.engine.movement_facts.current(item)
    with context.store.connection() as conn:
        conn.execute("INSERT INTO coverage(line,day,refreshed_at) VALUES (?,?,?)", tuple(covered))
    assert context.engine.movement_facts.current(item)


def test_identical_refresh_and_unrelated_records_preserve_analysis(movement_workspace):
    _, context, enterprise, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    first, fingerprint = context.engine.movement_facts.snapshot(enterprise, item["line"], item["week"])
    context.store.changed()
    assert context.engine.movement_facts.snapshot(enterprise, item["line"], item["week"])[0] is first
    with context.store.connection() as conn:
        conn.execute("UPDATE tasks SET payload=payload WHERE enterprise_id=? AND line=? AND week=?",
                     (enterprise, item["line"], item["week"]))
        conn.execute("UPDATE coverage SET refreshed_at=refreshed_at")
    assert context.engine.movement_facts.current(item)
    with context.store.connection() as conn:
        unrelated = conn.execute("""
            SELECT row_key FROM tasks WHERE enterprise_id=? AND
            (line<>? OR week<? OR week>?) LIMIT 1
        """, (enterprise, item["line"], shift_week(item["week"], -7), item["week"])).fetchone()
        assert unrelated is not None
        conn.execute("DELETE FROM tasks WHERE row_key=?", (unrelated[0],))
    assert context.engine.movement_facts.snapshot(enterprise, item["line"], item["week"])[1] == fingerprint
    assert context.engine.movement_facts.current(item)


def test_create_reuses_fresh_result_and_creates_new_job_after_change(movement_workspace):
    client, context, enterprise, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    body = {"enterprise": enterprise, "line": item["line"], "week": item["week"]}
    assert client.post("/api/movements", json=body).json()["id"] == item["id"]
    remove_real_task(context, item)
    response = client.post("/api/movements", json=body)
    assert response.status_code == 200
    created = response.json()
    assert created["id"] != item["id"] and "_sourceFingerprint" not in created
    with pytest.raises(ApiProblem, match="data/runtime.json"):
        context.jobs.wait(created["id"])
    saved = context.repo.get("movement", created["id"])
    rows = client.get("/api/profiles/roster", params={"line": item["line"], "week": item["week"]}).json()
    assert next(row for row in rows if row["enterpriseId"] == enterprise)["movement"]["state"] == "failed"
    assert context.engine.movement_facts.current(saved)
    assert saved["_sourceFingerprint"] == context.engine.movement_facts.snapshot(enterprise, item["line"], item["week"])[1]
    original = json.loads((context.store.directory / "analysis" / created["id"] / "input.json").read_text())
    assert context.engine.movement_facts.fingerprint(original) == saved["_sourceFingerprint"]


def test_changed_source_cannot_publish_saved_real_model_output(movement_workspace):
    _, context, _, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    directory = context.store.directory / "analysis" / item["id"]
    result = MovementResult.model_validate_json((directory / "answer.json").read_text())
    inputs = json.loads((directory / "input.json").read_text())
    remove_real_task(context, item)
    with pytest.raises(ApiProblem) as error:
        context.movements.complete(item, result, inputs["evidenceCatalog"], item["id"])
    assert error.value.payload["code"] == "movement_data_changed"
    assert context.repo.get("movement", item["id"]) == item
    assert context.movements.list(item["line"], item["week"]) == []
    with context.store.connection() as conn:
        assert conn.execute("SELECT value FROM metadata WHERE key='pipeline_pending'").fetchone() is not None


def test_pipeline_refreshes_changed_historical_analysis(movement_workspace):
    _, context, enterprise, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    remove_real_task(context, item)
    assert (enterprise, item["line"], item["week"], item["trigger"]) in context.movements.refresh_targets()
    pipeline = Pipeline(context)
    try:
        run = pipeline.create(["movement"])
        pipeline.executor.submit(lambda: None).result(timeout=60)
        jobs = context.repo.find("job")
        refreshed = [context.repo.get("movement", job["payload"]["movement"]) for job in jobs]
        assert any(value["enterprise"]["id"] == enterprise and value["line"] == item["line"]
                   and value["week"] == item["week"] and value["id"] != item["id"] for value in refreshed)
        assert all(context.jobs.get(value["id"])["error"]["code"] == "codex_unconfigured" for value in refreshed)
        finished = context.repo.get("pipeline", run["id"])
        assert finished["finishedAt"] is not None
        assert finished["steps"][0]["error"]["code"] == "pipeline_jobs_failed"
    finally:
        pipeline.shutdown()


def test_collected_movement_refresh_keeps_new_analysis_available(movement_workspace):
    client, context, enterprise, analyses = movement_workspace
    item = fresh_analysis(context, analyses)
    remove_real_task(context, item)
    pipeline = Pipeline(context)
    try:
        run = pipeline.create(["movement"], week=item["week"], trigger="collector")
        pipeline.executor.submit(lambda: None).result(timeout=60)
        finished = context.repo.get("pipeline", run["id"])
        batch = context.repo.get("pipeline_analysis", run["id"])
        assert batch["requests"] == []
        assert finished["steps"][0]["state"] == "done"
        assert "可手动分析" in finished["steps"][0]["detail"]
        pending = [entry for entry in batch["plan"] if entry.get("status") == "manual"]
        assert any(entry["target"][:3] == [enterprise, item["line"], item["week"]] for entry in pending)
        assert context.repo.find("job") == []
        assert context.movements.list(item["line"], item["week"]) == []

        response = client.post("/api/movements", json={"enterprise": enterprise, "line": item["line"], "week": item["week"]})
        assert response.status_code == 200
        manual = response.json()
        assert manual["trigger"] == "manual"
        assert "batchId" not in context.repo.get("job", manual["id"])
        with pytest.raises(ApiProblem, match="data/runtime.json"):
            context.jobs.wait(manual["id"])
    finally:
        pipeline.shutdown()
