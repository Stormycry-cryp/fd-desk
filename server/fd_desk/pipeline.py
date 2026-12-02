import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from .core import LINES, ROOT, ApiProblem, now, validate_week
from .model_capacity import ModelCapacity
from .model_retry import extend_gateway_wait
from .pipeline_analysis import PipelineAnalysis, error_detail
from .views import meta

STEPS = ("facts", "profiles", "movement", "opportunities", "followups", "monitor")


class PipelineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: list[str] | None = None
    week: str | None = None


class Pipeline:
    def __init__(self, context):
        self.context = context
        self.repo = context.repo
        self.store = context.store
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fd-pipeline")
        self.analysis = PipelineAnalysis(self)
        self.active = {}

    def status(self):
        with self.store.connection() as conn:
            history = [json.loads(row[0]) for row in conn.execute("""SELECT value FROM rework_objects
                WHERE kind='pipeline' ORDER BY json_extract(value,'$.startedAt') DESC LIMIT 30""")]
        latest = next(iter(self.unfinished()), history[0] if history else None)
        settings = self.store.settings()["pipeline"]
        initialization = self.repo.find("profile_initialization")
        return {"latest": latest, "history": history,
                "accounts": self.context.engine.accounts.status(),
                "initialization": {**initialization[0], **self.context.profiles.initialization_counts()} if initialization else None,
                "capacity": ModelCapacity(ROOT / "data").status(),
                "limits": {"concurrency": min(3, settings["concurrency"])}}

    def unfinished(self):
        with self.store.connection() as conn:
            return [json.loads(row[0]) for row in conn.execute("""SELECT value FROM rework_objects
                WHERE kind='pipeline' AND json_extract(value,'$.finishedAt') IS NULL ORDER BY rowid DESC""")]

    def blocking_runs(self, collected):
        runs = self.unfinished()
        if not collected:
            return runs
        stamp = now()
        return [run for run in runs if (run["trigger"] == "collector" or not run.get("nextAttemptAt")
                                        or run["nextAttemptAt"] <= stamp)]

    def create(self, steps=None, week=None, trigger="manual", *, initialize=False):
        selected = list(STEPS) if steps is None else steps
        if not selected or len(set(selected)) != len(selected) or set(selected) - set(STEPS):
            raise ApiProblem(422, "invalid_pipeline_steps", "流水线步骤必须来自事实、档案、变动、机会、跟进和监控，且不能重复")
        selected = [kind for kind in STEPS if kind in selected]
        collected = trigger == "collector" and not initialize
        if "opportunities" in selected and (collected or self.context.templates.opportunities_paused):
            selected.remove("opportunities")
            if not selected:
                self.context.templates.require_opportunity_analysis()
        if week:
            week = validate_week(week)
        with self.store.lock:
            current = next(iter(self.blocking_runs(collected)), None)
            if current:
                with self.store.connection() as conn:
                    initial_run = conn.execute("SELECT 1 FROM rework_objects WHERE kind='profile_init' AND id=?",
                                               (current["id"],)).fetchone() is not None
                if (current["trigger"] != trigger or [step["kind"] for step in current["steps"]] != selected
                        or current["week"] != week or initial_run != initialize):
                    raise ApiProblem(409, "pipeline_running", "已有流水线正在执行，请等待完成后提交所选步骤")
                return current
            item = {"id": uuid4().hex, "trigger": trigger, "week": week,
                    "steps": [{"kind": kind, "state": "queued", "progress": {"done": 0, "total": 0}, "detail": None,
                               "error": None, "startedAt": None, "finishedAt": None} for kind in selected],
                    "startedAt": now(), "finishedAt": None}
            with self.store.connection() as conn:
                self.repo.save("pipeline", item, conn=conn)
                if any(kind in ("profiles", "movement") for kind in selected):
                    self.repo.save("pipeline_analysis", {"id": item["id"], "plan": None, "incremental": True,
                                                          "collectedOnly": collected, "referenceFigures": True}, conn=conn)
                if initialize:
                    self.repo.save("profile_init", {"id": item["id"]}, conn=conn)
                    self.repo.save("profile_initialization", {"id": "all", "state": "running",
                        "requestedAt": item["startedAt"], "nextAttemptAt": None}, conn=conn)
            self.schedule(item["id"])
            return item

    def schedule(self, run_id):
        future = self.executor.submit(self.execute, run_id)
        self.active[run_id] = future
        future.add_done_callback(lambda _: self.forget(run_id))

    def forget(self, run_id):
        with self.store.lock:
            self.active.pop(run_id, None)

    def update(self, run_id, index, **changes):
        with self.store.lock:
            item = self.repo.get("pipeline", run_id)
            item["steps"][index].update(changes)
            self.repo.save("pipeline", item)

    def defer(self, batch, retry_at, *, gateway_rejected=False):
        with self.store.lock, self.store.connection() as conn:
            if gateway_rejected:
                retry_at = extend_gateway_wait(conn, retry_at)
            run = self.repo.get("pipeline", batch["id"])
            run["nextAttemptAt"] = retry_at
            for step in run["steps"]:
                if step["kind"] in ("profiles", "movement") and step["state"] in ("queued", "running"):
                    step.update(state="queued", detail=f"网关限流，{retry_at[:10]} {retry_at[11:19]} 后继续")
            self.repo.save("pipeline_analysis", batch, conn=conn)
            self.repo.save("pipeline", run, conn=conn)

    def execute(self, run_id):
        run = self.repo.get("pipeline", run_id)
        with self.store.connection() as conn:
            present = conn.execute("SELECT 1 FROM rework_objects WHERE kind='pipeline_analysis' AND id=?",
                                   (run_id,)).fetchone()
        batch = self.repo.get("pipeline_analysis", run_id) if present else None
        group = [(index, step["kind"]) for index, step in enumerate(run["steps"])
                 if step["kind"] in ("profiles", "movement") and step["state"] in ("queued", "running")]
        for index, step in enumerate(run["steps"]):
            if step["state"] in ("done", "failed", "cancelled"):
                continue
            if batch is not None and step["kind"] in ("profiles", "movement"):
                if group and index == group[0][0]:
                    try:
                        if self.analysis.execute(batch, group):
                            return
                    except Exception as error:  # noqa: BLE001 保留执行错误并结束关联步骤
                        for group_index, _kind in group:
                            self.update(run_id, group_index, state="failed", finishedAt=now(), error=error_detail(error))
                continue
            self.update(run_id, index, state="running", startedAt=now(), error=None)
            try:
                self.execute_step(run_id, index, step["kind"], run["week"])
            except Exception as error:  # noqa: BLE001 记录独立步骤错误，继续执行后续步骤
                self.update(run_id, index, state="failed", finishedAt=now(), error=error.payload if isinstance(error, ApiProblem) else {"code": "pipeline_failed", "message": f"流水线步骤失败：{type(error).__name__}"})
                continue
            item = self.repo.get("pipeline", run_id)["steps"][index]
            self.update(run_id, index, state="done", finishedAt=now(), progress={"done": item["progress"]["total"], "total": item["progress"]["total"]})
        with self.store.lock, self.store.connection() as conn:
            run = self.repo.get("pipeline", run_id)
            run["finishedAt"] = now()
            run.pop("nextAttemptAt", None)
            self.repo.save("pipeline", run, conn=conn)
            if conn.execute("SELECT 1 FROM rework_objects WHERE kind='profile_init' AND id=?", (run_id,)).fetchone():
                initial = self.repo.get("profile_initialization", "all")
                counts = self.context.profiles.initialization_counts()
                initial.update(state="manual" if counts["remaining"] else "complete", nextAttemptAt=None)
                self.repo.save("profile_initialization", initial, conn=conn)

    def movement_targets(self, week):
        context = self.context
        with self.store.lock:
            context.engine.refresh()
            metadata = meta(context.engine)
            chosen = {(enterprise, line, target_week): trigger
                      for enterprise, line, target_week, trigger in context.movements.refresh_targets(week)}
            for line in LINES:
                complete = [value["week"] for value in metadata["coverage"]
                            if value["line"] == line and value["complete"] and (week is None or value["week"] == week)]
                if not complete:
                    continue
                target_week = max(complete)
                candidates = context.movements.candidates(line, target_week)
                for candidate in candidates["up"] + candidates["down"]:
                    chosen.setdefault((candidate["enterprise"], line, target_week), "auto")
        return [(*target, trigger) for target, trigger in chosen.items()]

    def execute_step(self, run_id, index, kind, week):
        context = self.context
        if kind == "opportunities" and context.templates.opportunities_paused:
            self.update(run_id, index, detail="模板机会分析已暂停", progress={"done": 0, "total": 0})
            return
        with self.store.lock:
            context.engine.refresh()
            metadata = meta(context.engine)
        complete = {line: [value["week"] for value in metadata["coverage"] if value["line"] == line and value["complete"] and (week is None or value["week"] == week)] for line in LINES}
        targets = {line: max(values) for line, values in complete.items() if values}
        if kind == "facts":
            with self.store.connection() as conn:
                enterprises = [row[0] for row in conn.execute("SELECT DISTINCT enterprise_id FROM tasks")]
            total = len(enterprises)
            self.update(run_id, index, progress={"done": 0, "total": total})
            for done, enterprise in enumerate(enterprises, 1):
                with self.store.lock:
                    context.profiles.facts(enterprise)
                self.update(run_id, index, progress={"done": done, "total": total})
            return
        if kind == "profiles":
            with self.store.lock:
                batches = [item for item in self.repo.find("profile_batch") if item["id"] == run_id]
                if batches:
                    batch = batches[0]
                else:
                    batch = {"id": run_id, "enterprises": context.profiles.pending(self.store.settings()["pipeline"]["profilesPerRun"]), "jobs": {}}
                    self.repo.save("profile_batch", batch)
            pending = batch["enterprises"]
            self.update(run_id, index, progress={"done": 0, "total": len(pending)})
            for offset in range(0, len(pending), 10):
                jobs = []
                try:
                    for enterprise in pending[offset:offset + 10]:
                        with self.store.lock:
                            if enterprise not in batch["jobs"]:
                                run = self.repo.get("pipeline", run_id)
                                previous = next((item for item in self.repo.find("job") if item.get("operation") == "profile" and item.get("payload", {}).get("enterprise") == enterprise and item["job"]["createdAt"] >= run["startedAt"]), None)
                                job = previous["job"] if previous else context.profiles.refresh(enterprise)
                                batch["jobs"][enterprise] = job["id"]
                                self.repo.save("profile_batch", batch)
                            jobs.append(batch["jobs"][enterprise])
                finally:
                    self.wait_jobs(run_id, index, jobs, offset, len(pending))
            return
        if kind in ("movement", "opportunities"):
            jobs = []
            try:
                if kind == "movement":
                    with self.store.lock:
                        movement_targets = {(enterprise, line, target_week): trigger
                                            for enterprise, line, target_week, trigger in context.movements.refresh_targets(week)}
                for line, target_week in targets.items():
                    if kind == "movement":
                        with self.store.lock:
                            selected = context.movements.candidates(line, target_week)
                        for candidate in selected["up"] + selected["down"]:
                            movement_targets.setdefault((candidate["enterprise"], line, target_week), "auto")
                    else:
                        jobs.append(context.templates.refresh_opportunities(line, target_week)["id"])
                if kind == "movement":
                    for (enterprise, line, target_week), trigger in movement_targets.items():
                        with self.store.lock:
                            item = context.movements.create(enterprise, line, target_week, trigger)
                        jobs.append(item["id"])
            finally:
                self.update(run_id, index, progress={"done": 0, "total": len(jobs)})
                self.wait_jobs(run_id, index, jobs, 0, len(jobs))
            if not jobs:
                self.update(run_id, index, detail="当前范围没有完整周或没有符合条件的企业")
            return
        if kind in ("followups", "monitor"):
            self.update(run_id, index, progress={"done": 0, "total": len(LINES)})
            for done, line in enumerate(LINES, 1):
                with self.store.lock:
                    if kind == "followups" and line in targets:
                        context.followups.suggest(line, targets[line])
                    elif kind == "monitor":
                        context.templates.monitor(line)
                self.update(run_id, index, progress={"done": done, "total": len(LINES)})

    def wait_jobs(self, run_id, index, jobs, offset, total):
        failures = []
        for number, job_id in enumerate(jobs, offset + 1):
            try:
                self.context.jobs.wait(job_id)
            except ApiProblem:
                failures.append(job_id)
            self.update(run_id, index, progress={"done": number, "total": total})
        if failures:
            raise ApiProblem(422, "pipeline_jobs_failed", f"本步骤有{len(failures)}项任务失败，可通过任务编号查看错误：{','.join(failures)}")

    def consume_event(self):
        with self.store.lock:
            with self.store.connection() as conn:
                row = conn.execute("SELECT value FROM metadata WHERE key='pipeline_pending'").fetchone()
            if row is None or self.blocking_runs(collected=True):
                return
            self.create(trigger="collector")
            with self.store.connection() as conn:
                conn.execute("DELETE FROM metadata WHERE key='pipeline_pending' AND value=?", (row[0],))

    def resume_ready(self):
        with self.store.lock:
            stamp = now()
            for item in self.unfinished():
                if item["id"] not in self.active and (not item.get("nextAttemptAt") or item["nextAttemptAt"] <= stamp):
                    self.schedule(item["id"])

    def recover(self):
        with self.store.lock:
            for initial in self.repo.find("profile_initialization"):
                if initial["state"] in ("waiting", "daily_limit"):
                    initial.update(state="manual", nextAttemptAt=None)
                    self.repo.save("profile_initialization", initial)
        self.resume_ready()

    def shutdown(self):
        self.executor.shutdown(wait=True)


def queue_event(store, *, event_key=None):
    with store.lock, store.connection() as conn:
        if event_key is not None:
            inserted = conn.execute("INSERT OR IGNORE INTO metadata VALUES (?,?)",
                                    (f"pipeline_event:{event_key}", now()))
            if not inserted.rowcount:
                return
        conn.execute("INSERT OR REPLACE INTO metadata VALUES ('pipeline_pending',?)",
                     (f"{now()}#{uuid4().hex}",))


def mount(app: FastAPI, context):
    @app.post("/api/profiles/init")
    def initialize_profiles():
        return context.pipeline.create(["profiles"], initialize=True)

    @app.get("/api/pipeline")
    def get_pipeline():
        return context.pipeline.status()

    @app.post("/api/pipeline/run")
    def run_pipeline(body: PipelineInput):
        return context.pipeline.create(body.steps, body.week)

    @app.get("/api/jobs/{key}")
    def get_job(key: str):
        return context.jobs.get(key)
