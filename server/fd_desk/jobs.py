import json
from concurrent.futures import ThreadPoolExecutor
from threading import Condition, RLock
from uuid import uuid4

from .core import ApiProblem, digest, now
from .model_retry import RETRYABLE_ANALYSES, extend_gateway_wait, gateway_wait, next_retry

MODEL_KINDS = {"profiles", "movement", "opportunities", "draft_write", "finding_recheck", "record_analysis", "case_analysis"}


class Jobs:
    def __init__(self, repo, store):
        self.repo = repo
        self.store = store
        self.handlers = {}
        self.active = {}
        self.lock = RLock()
        self.gate = Condition()
        self.running = 0
        self.executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="fd-analysis")
        self.utility = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fd-exports")

    def register(self, operation, handler):
        if operation in self.handlers:
            raise ValueError("任务处理器已经注册")
        self.handlers[operation] = handler

    def get(self, key):
        return self.repo.get("job", key)["job"]

    def submit(self, kind, operation, payload, *, signature=None, total=1, job_id=None, objects=(),
               batch_id=None):
        if operation not in self.handlers:
            raise ValueError("任务处理器尚未注册")
        with self.store.lock, self.lock:
            with self.store.connection() as conn:
                if batch_id is not None and job_id is not None:
                    existing = conn.execute("SELECT value FROM rework_objects WHERE kind='job' AND id=?",
                                            (job_id,)).fetchone()
                    if existing:
                        record = json.loads(existing[0])
                        if record.get("batchId") != batch_id or record["operation"] != operation:
                            raise ValueError("任务编号已由其他批次使用")
                        return record["job"]
                if signature:
                    found = conn.execute("SELECT value FROM rework_objects WHERE kind='job' AND json_extract(value,'$.signature')=? AND state IN ('queued','running','done') LIMIT 1", (signature,)).fetchone()
                    if found:
                        return json.loads(found[0])["job"]
            key = job_id or uuid4().hex
            job = {"id": key, "kind": kind, "state": "queued", "progress": {"done": 0, "total": total},
                   "result": None, "error": None, "createdAt": now(), "finishedAt": None}
            record = {"id": key, "job": job, "operation": operation, "payload": payload, "signature": signature}
            if batch_id is not None:
                record["batchId"] = batch_id
            with self.store.connection() as conn:
                if batch_id is None and operation in RETRYABLE_ANALYSES:
                    retry_at = gateway_wait(conn)
                    if retry_at and retry_at > job["createdAt"]:
                        job["nextAttemptAt"] = retry_at
                for object_kind, value in objects:
                    self.repo.save(object_kind, value, conn=conn)
                self.repo.save("job", record, state="queued", conn=conn)
            if batch_id is None and "nextAttemptAt" not in job:
                self.enqueue(key, kind)
            return job

    def batch_record(self, key, batch_id):
        record = self.repo.get("job", key)
        return record if record.get("batchId") == batch_id else None

    def start_batch_job(self, key, batch_id):
        with self.store.lock, self.lock:
            record = self.batch_record(key, batch_id)
            if record is None or record["job"]["state"] not in ("queued", "running"):
                return None
            record["job"].update(state="running", error=None, finishedAt=None)
            self.repo.save("job", record, state="running")
            return record

    def finish_batch_job(self, key, batch_id, *, result=None, error=None, cancelled=False, conn=None):
        with self.store.lock, self.lock:
            record = self.batch_record(key, batch_id)
            if record is None or record["job"]["state"] not in ("queued", "running"):
                return
            state = "cancelled" if cancelled else "failed" if error is not None else "done"
            job = record["job"]
            job.update(state=state, result=result, error=error, finishedAt=now())
            if state == "done":
                job["progress"]["done"] = job["progress"]["total"]
            self.repo.save("job", record, state=state, conn=conn)

    def _run(self, key):
        with self.gate:
            while self.running >= min(3, self.store.settings()["pipeline"]["concurrency"]):
                self.gate.wait(timeout=1)
            self.running += 1
        try:
            return self.execute(key)
        finally:
            with self.gate:
                self.running -= 1
                self.gate.notify_all()

    def enqueue(self, key, kind):
        future = self.executor.submit(self._run, key) if kind in MODEL_KINDS else self.utility.submit(self.execute, key)
        self.active[key] = future
        future.add_done_callback(lambda finished: self.forget(key))

    def forget(self, key):
        with self.lock:
            self.active.pop(key, None)

    def execute(self, key):
        with self.store.lock, self.lock:
            record = self.repo.get("job", key)
            job = record["job"]
            if record["operation"] in RETRYABLE_ANALYSES:
                with self.store.connection() as conn:
                    retry_at = gateway_wait(conn)
                    if retry_at and retry_at > now():
                        job.update(state="queued", nextAttemptAt=retry_at)
                        self.repo.save("job", record, state="queued", conn=conn)
                        return None
            job.pop("nextAttemptAt", None)
            job.update(state="running", error=None, finishedAt=None)
            self.repo.save("job", record, state="running")
        try:
            result = self.handlers[record["operation"]](key, record["payload"])
        except Exception as error:
            with self.store.lock, self.lock:
                record = self.repo.get("job", key)
                if (record["operation"] in RETRYABLE_ANALYSES and isinstance(error, ApiProblem)
                        and error.payload["code"] == "model_rate_limit"):
                    attempt = record.get("retryAttempt", 0) + 1
                    with self.store.connection() as conn:
                        retry_at = extend_gateway_wait(conn, next_retry(error, attempt))
                        record["retryAttempt"] = attempt
                        record["job"].update(state="queued", nextAttemptAt=retry_at, error=None)
                        self.repo.save("job", record, state="queued", conn=conn)
                    return None
                record["job"].update(state="failed", error=error.payload if isinstance(error, ApiProblem) else {"code": "job_failed", "message": f"任务执行失败：{type(error).__name__}"}, finishedAt=now())
                self.repo.save("job", record, state="failed")
            raise
        with self.store.lock, self.lock:
            record = self.repo.get("job", key)
            record["job"].update(state="done", result=result, finishedAt=now())
            record["job"]["progress"]["done"] = record["job"]["progress"]["total"]
            self.repo.save("job", record, state="done")
        return result

    def progress(self, key, done, total):
        if not 0 <= done <= total:
            raise ValueError("任务进度超出范围")
        with self.store.lock, self.lock:
            record = self.repo.get("job", key)
            record["job"]["progress"] = {"done": done, "total": total}
            self.repo.save("job", record, state=record["job"]["state"])

    def recover(self):
        with self.store.lock, self.lock:
            for record in self.repo.find("job"):
                if (not record.get("batchId") and record["job"]["state"] in ("queued", "running")
                        and not record["job"].get("nextAttemptAt")
                        and record["operation"] in self.handlers):
                    self.enqueue(record["id"], record["job"]["kind"])

    def resume_ready(self):
        with self.store.lock, self.lock, self.store.connection() as conn:
            stamp = now()
            retry_at = gateway_wait(conn)
            if retry_at and retry_at > stamp:
                return
            # 限流等待结束后按提交顺序恢复，避免积压任务同时再次请求。
            rows = conn.execute("""SELECT value FROM rework_objects
                WHERE kind='job' AND state='queued' AND json_extract(value,'$.job.nextAttemptAt')<=?
                  AND json_extract(value,'$.batchId') IS NULL
                ORDER BY json_extract(value,'$.job.createdAt'),id""", (stamp,))
            for row in rows:
                record = json.loads(row[0])
                if record["id"] not in self.active and record["operation"] in self.handlers:
                    self.enqueue(record["id"], record["job"]["kind"])
                    break

    def wait(self, key):
        future = self.active.get(key)
        if future is not None:
            try:
                future.result()
            except Exception:
                job = self.get(key)
                if job["state"] != "failed":
                    raise
                raise ApiProblem(422, job["error"]["code"], job["error"]["message"]) from None
        job = self.get(key)
        if job["state"] == "failed":
            raise ApiProblem(422, job["error"]["code"], job["error"]["message"])
        return job

    def shutdown(self):
        self.utility.shutdown(wait=True)
        self.executor.shutdown(wait=True)


def signature(kind, payload, revision):
    from .core import dump
    return digest(f"{kind}:{revision}:{dump(payload)}")
