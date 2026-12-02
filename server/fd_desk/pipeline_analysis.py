from hashlib import sha256

from .batch_runner import partition
from .core import ApiProblem, digest, dump, now
from .model_retry import gateway_wait, next_retry
from .movements import MovementResult
from .profile_revision import profile_model_key
from .profiles import ProfileOutput, ProfileRevisionOutput, ReferencedProfileOutput


def error_detail(error):
    if isinstance(error, ApiProblem):
        return error.payload
    return {"code": "batch_job_failed", "message": f"批次任务执行失败：{type(error).__name__}"}


def input_fingerprint(item):
    inputs = dict(item["inputs"])
    if item["profile_job_id"]:
        # 同一批次的档案更新后，变动分析仍以原始证据和批次内的新档案为依据。
        inputs.pop("profile")
    if item["image_paths"]:
        inputs["images"] = [{key: value for key, value in image.items() if key not in ("input", "output")}
                            for image in inputs["images"]]
    images = [sha256(path.read_bytes()).hexdigest() for path in item["image_paths"]]
    return digest(dump([item["kind"], inputs, images, item["profile_job_id"]]))


class PipelineAnalysis:
    def __init__(self, pipeline):
        self.pipeline = pipeline
        self.context = pipeline.context
        self.repo = pipeline.repo
        self.store = pipeline.store
        self.jobs = self.context.jobs

    def select(self, batch, steps):
        run = self.repo.get("pipeline", batch["id"])
        if batch["plan"] is not None:
            return
        collected = batch.get("collectedOnly", False)
        plan = []
        for index, kind in steps:
            if kind == "profiles":
                profiles = self.context.profiles
                enterprises = profiles.collected_targets() if collected else profiles.pending(None)
                targets = [(enterprise,) for enterprise in enterprises]
            else:
                targets = self.pipeline.movement_targets(run["week"])
            for target in targets:
                key = digest(dump([batch["id"], kind, target]))[:32]
                plan.append({"step": index, "kind": kind, "target": target, "key": key})
        batch["plan"] = plan
        if collected:
            batch["requests"] = []
        self.repo.save("pipeline_analysis", batch)

    def submit(self, batch, entry):
        if "job" in entry or "error" in entry:
            return
        try:
            if entry["kind"] == "profiles":
                job = self.context.profiles.refresh(*entry["target"], batch_id=batch["id"],
                                                    job_id=entry["key"])
            else:
                job = self.context.movements.create(*entry["target"], batch_id=batch["id"],
                                                    job_id=entry["key"])
            entry["job"] = job["id"]
            entry["ready"] = job["state"] == "done"
        except ApiProblem as error:
            entry["error"] = error.payload
        self.repo.save("pipeline_analysis", batch)

    def prepare(self, batch):
        prepared = {}
        contexts = {}
        profiles = {}
        saved = batch.get("outputs")
        requested = {key for request in batch.get("requests", ()) for key in request}
        incremental = batch.get("incremental", False)
        revision_key = None
        for entry in batch["plan"]:
            if "error" in entry or entry["ready"] or entry.get("deferred"):
                continue
            key = entry["job"]
            record = self.jobs.start_batch_job(key, batch["id"])
            if record is None:
                continue
            try:
                if entry["kind"] == "profiles":
                    if incremental and revision_key is None:
                        revision_key = profile_model_key(self.store.directory)
                    profile = self.context.profiles.prepare_analysis(key, record["payload"], sample=True,
                                                                     revision_key=revision_key)
                    if profile is None:
                        self.jobs.finish_batch_job(key, batch["id"])
                        continue
                    contexts[key] = profile
                    revision = profile.revision
                    if revision and not revision.requires_model:
                        if key in requested:
                            raise ApiProblem(409, "batch_input_changed", "批次恢复时档案分析范围已经变化")
                        output = self.context.profiles.refresh_statistics(profile)
                        self.jobs.finish_batch_job(key, batch["id"], result=output)
                        continue
                    inputs = revision.inputs if revision else profile.inputs
                    output_model = ProfileRevisionOutput if revision else ProfileOutput
                    if revision and batch.get("referenceFigures"):
                        inputs = {**inputs, "referenceFigures": True}
                        output_model = ReferencedProfileOutput
                    item = {"id": key, "kind": "profile", "inputs": inputs,
                            "image_paths": revision.image_paths if revision else tuple(profile.image_paths),
                            "output_model": output_model, "profile_job_id": None}
                    profiles[entry["target"][0]] = key
                else:
                    movement, inputs, catalog = self.context.movements.prepare_analysis(record["payload"])
                    if inputs is None:
                        self.jobs.finish_batch_job(key, batch["id"], result={"movementId": key})
                        continue
                    self.context.movements.save_analysis_input(key, inputs)
                    dependency = saved[key]["profileJobId"] if saved and key in saved else profiles.get(entry["target"][0])
                    if incremental and not dependency and key not in requested:
                        reused = self.context.movements.reuse_analysis(movement, inputs, catalog, key)
                        if reused is not None:
                            self.jobs.finish_batch_job(key, batch["id"], result=reused)
                            continue
                    item = {"id": key, "kind": "movement", "inputs": inputs, "image_paths": (),
                            "output_model": MovementResult, "profile_job_id": dependency}
                    contexts[key] = (movement, catalog)
                prepared[key] = item
            except Exception as error:  # noqa: BLE001 保存单项任务失败状态，其他任务仍可提交
                self.jobs.finish_batch_job(key, batch["id"], error=error_detail(error))
        return prepared, contexts

    def select_requests(self, batch, prepared):
        if "requests" in batch:
            return
        batch["requests"] = partition(self.store.directory, prepared.values()) if prepared else []
        batch["outputs"] = {}
        self.repo.save("pipeline_analysis", batch)

    def solve(self, batch, prepared):
        self.select_requests(batch, prepared)
        if not prepared:
            return {}, None
        inputs = {key: input_fingerprint(item) for key, item in prepared.items()}
        for index, keys in enumerate(batch["requests"], 1):
            pending = [key for key in keys if key in prepared and key not in batch["outputs"]]
            if not pending:
                continue
            with self.store.connection() as conn:
                retry_at = gateway_wait(conn)
            if retry_at and retry_at > now():
                self.pipeline.defer(batch, retry_at)
                return inputs, retry_at
            request_id = batch["id"] if len(batch["requests"]) == 1 else f"{batch['id']}-{index}"
            retry = batch.get("retry", {}).get(request_id)
            attempt = retry["attempt"] if retry else 0
            fingerprints = {key: inputs[key] for key in pending}
            try:
                if pending != keys or (retry and retry["fingerprints"] != fingerprints):
                    raise ApiProblem(409, "batch_input_changed", "批次恢复时待分析任务已经变化")
                attempt_id = f"{request_id}-retry-{attempt}" if attempt else request_id
                results = self.context.model.run_batch(attempt_id, [prepared[key] for key in keys])
                if set(results) != set(keys):
                    raise ApiProblem(502, "batch_output_incomplete", "模型结果未覆盖本批任务")
            except Exception as error:  # noqa: BLE001 一个请求失败时保留已经取得的其他请求结果
                if isinstance(error, ApiProblem) and error.payload["code"] == "model_rate_limit":
                    retry_at = next_retry(error, attempt + 1)
                    batch.setdefault("retry", {})[request_id] = {"attempt": attempt + 1, "nextAttemptAt": retry_at,
                                                                "fingerprints": fingerprints}
                    self.pipeline.defer(batch, retry_at, gateway_rejected=True)
                    return inputs, retry_at
                for key in pending:
                    self.jobs.finish_batch_job(key, batch["id"], error=error_detail(error))
                if isinstance(error, ApiProblem) and error.payload["code"] == "model_quota_exceeded":
                    for key in prepared.keys() - batch["outputs"].keys():
                        self.jobs.finish_batch_job(key, batch["id"], error=error.payload)
                    break
                continue
            batch["outputs"].update({key: {"fingerprint": inputs[key],
                                          "profileJobId": prepared[key]["profile_job_id"],
                                          "result": result.model_dump(mode="json")}
                                     for key, result in results.items()})
            self.repo.save("pipeline_analysis", batch)
        return inputs, None

    def apply(self, batch, prepared, contexts, inputs):
        for key, item in prepared.items():
            saved = batch["outputs"].get(key)
            if saved is None:
                continue
            try:
                if saved["fingerprint"] != inputs[key]:
                    raise ApiProblem(409, "batch_input_changed", "分析依据已经变化，请重新提交分析")
                result = item["output_model"].model_validate(saved["result"])
                if item["kind"] == "profile":
                    output = self.context.profiles.complete_analysis(contexts[key], result)
                else:
                    dependency = item["profile_job_id"]
                    if dependency and self.jobs.get(dependency)["state"] != "done":
                        raise ApiProblem(422, "batch_profile_failed", "关联企业档案未通过校验")
                    movement, catalog = contexts[key]
                    output = self.context.movements.complete(movement, result, catalog, key)
                self.jobs.finish_batch_job(key, batch["id"], result=output)
            except Exception as error:  # noqa: BLE001 单项结果校验失败时，仍可保存其他通过校验的结果
                self.jobs.finish_batch_job(key, batch["id"], error=error_detail(error))

    def finish_steps(self, batch, steps, batch_error):
        for index, _kind in steps:
            entries = [entry for entry in batch["plan"] or () if entry["step"] == index]
            done, failed = 0, []
            deferred = 0
            for entry in entries:
                if entry.get("deferred"):
                    deferred += 1
                elif "error" in entry or "job" not in entry:
                    failed.append(entry.get("job", entry["key"]))
                elif entry["ready"]:
                    done += 1
                else:
                    key = entry["job"]
                    record = self.jobs.batch_record(key, batch["id"])
                    if record:
                        if batch_error:
                            self.jobs.finish_batch_job(key, batch["id"], error=batch_error)
                        job = self.jobs.get(key)
                    else:
                        try:
                            job = self.jobs.wait(key)
                        except ApiProblem:
                            job = self.jobs.get(key)
                    if job["state"] == "queued" and job.get("nextAttemptAt"):
                        self.pipeline.defer(batch, job["nextAttemptAt"])
                        return job["nextAttemptAt"]
                    done += job["state"] == "done"
                    if job["state"] != "done":
                        failed.append(key)
            error = batch_error if not entries else None
            if failed:
                error = {"code": "pipeline_jobs_failed",
                         "message": f"本步骤有 {len(failed)} 项任务失败，可通过任务编号查看错误：{','.join(failed)}"}
            detail = "当前范围没有完整周或没有符合条件的企业" if _kind == "movement" and not entries and not error else None
            if deferred:
                detail = f"{deferred} 项留待手动分析"
            self.pipeline.update(batch["id"], index, state="failed" if error else "done", detail=detail,
                                 progress={"done": done, "total": len(entries) - deferred}, error=error, finishedAt=now())
        return None

    def execute_collected(self, batch, steps):
        self.select(batch, steps)
        for index, kind in steps:
            entries = [entry for entry in batch["plan"] if entry["step"] == index]
            self.pipeline.update(batch["id"], index, state="running", startedAt=now(), error=None,
                                 progress={"done": 0, "total": len(entries)})
            for entry in entries:
                if "status" in entry or "error" in entry:
                    continue
                try:
                    if kind == "profiles":
                        entry["status"] = self.context.profiles.refresh_collected(entry["target"][0], entry["key"])
                    else:
                        entry["status"] = self.context.movements.refresh_collected(*entry["target"], entry["key"])
                except Exception as error:  # noqa: BLE001 记录单项错误并继续其他企业的数据更新
                    entry["error"] = error_detail(error)
                self.repo.save("pipeline_analysis", batch)
            updated = sum(entry.get("status") == "updated" for entry in entries)
            manual = sum(entry.get("status") == "manual" for entry in entries)
            failed = sum("error" in entry for entry in entries)
            error = {"code": "pipeline_jobs_failed", "message": f"本步骤有 {failed} 项更新失败"} if failed else None
            detail = f"更新 {updated} 项，{manual} 项可手动分析" if entries else "当前范围没有待更新项目"
            self.pipeline.update(batch["id"], index, state="failed" if error else "done", detail=detail,
                                 progress={"done": len(entries) - failed, "total": len(entries)}, error=error,
                                 finishedAt=now())

    def execute(self, batch, steps):
        if batch.get("collectedOnly"):
            self.execute_collected(batch, steps)
            return None
        with self.store.connection() as conn:
            retry_at = gateway_wait(conn)
        if retry_at and retry_at > now():
            self.pipeline.defer(batch, retry_at)
            return retry_at
        for index, _kind in steps:
            self.pipeline.update(batch["id"], index, state="running", startedAt=now(), error=None, detail=None)
        contexts = {}
        error = None
        retry_at = None
        try:
            self.select(batch, steps)
            for index, _kind in steps:
                total = sum(entry["step"] == index for entry in batch["plan"])
                self.pipeline.update(batch["id"], index, progress={"done": 0, "total": total})
            for entry in batch["plan"]:
                self.submit(batch, entry)
            prepared, contexts = self.prepare(batch)
            inputs, retry_at = self.solve(batch, prepared)
            self.apply(batch, prepared, contexts, inputs)
        except Exception as failure:  # noqa: BLE001 批次退出时为未完成的任务记录失败状态
            error = error_detail(failure)
        finally:
            for item in contexts.values():
                if isinstance(item, tuple):
                    continue
                self.context.profiles.cleanup_analysis(item)
        if retry_at:
            return retry_at
        retry_at = self.finish_steps(batch, steps, error)
        if retry_at:
            return retry_at
        batch.pop("outputs", None)
        self.repo.save("pipeline_analysis", batch)
        return None
