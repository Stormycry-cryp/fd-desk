import json
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from .core import ApiProblem, Line, dump, now, validate_week
from .engine import ref


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=120)
    evidenceId: str


class MovementResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    headline: str = Field(min_length=1, max_length=40)
    reasons: list[Reason] = Field(min_length=2, max_length=3)
    action: str = Field(min_length=1, max_length=100)
    confidence: Literal["high", "medium", "low"]


class MovementCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enterprise: str
    line: Line
    week: str


class Movements:
    def __init__(self, context):
        self.context = context
        self.store = context.store
        self.repo = context.repo
        self.engine = context.engine
        context.jobs.register("movement", self.analyze)

    def candidates(self, line, week):
        self.engine.refresh()
        if not self.engine.coverage(line, week)["complete"]:
            return {"up": [], "down": []}
        current, previous, days = self.engine.comparable(line, week)
        if not days:
            return {"up": [], "down": []}
        before_tasks = previous.groupby("enterprise_id").size()
        eligible = before_tasks[before_tasks >= self.engine.settings["thresholds"][line]["moverBase"]].index
        before = previous.groupby("enterprise_id").points.sum() if line == "video" else before_tasks
        after = current.groupby("enterprise_id").points.sum() if line == "video" else current.groupby("enterprise_id").size()
        changes = []
        for enterprise in eligible:
            a, b = int(after.get(enterprise, 0)), int(before.get(enterprise, 0))
            if b and a != b:
                changes.append({"enterprise": str(enterprise), "current": a, "previous": b, "relative": (a - b) / b})
        return {
            "up": sorted((item for item in changes if item["relative"] > 0), key=lambda item: (-item["relative"], item["enterprise"]))[:5],
            "down": sorted((item for item in changes if item["relative"] < 0), key=lambda item: (item["relative"], item["enterprise"]))[:5],
        }

    def list(self, line=None, week=None, trigger=None, *, enterprise=None):
        values = self.repo.find("movement", line=line, week=week, enterprise=enterprise)
        return [self.present(item) for item in values
                if item["state"] != "cancelled" and (trigger is None or item["trigger"] == trigger)
                and self.engine.movement_facts.current(item)]

    def get(self, key):
        item = self.repo.get("movement", key)
        if item["state"] == "cancelled":
            return self.present(item)
        if not self.engine.movement_facts.current(item):
            facts, _ = self.engine.movement_facts.snapshot(item["enterprise"]["id"], item["line"], item["week"])
            metric = "points" if item["line"] == "video" else "tasks"
            current = int(facts["evidenceCatalog"][f"current.{metric}"]["value"])
            previous = int(facts["evidenceCatalog"][f"previous.{metric}"]["value"])
            item = {**item, "state": "failed", "error": self.outdated().payload,
                    "headline": "", "reasons": [], "action": None, "confidence": "low",
                    "change": {"current": current, "previous": previous},
                    "direction": "up" if current > previous else "down"}
        return self.present(item)

    def present(self, item):
        item = {key: value for key, value in item.items() if key not in ("_sourceFingerprint", "_reusedFrom", "_localRefresh")}
        if item["state"] in ("queued", "running"):
            job = self.context.jobs.get(item["id"])
            item.update(state=job["state"], error=job["error"])
        return item

    @staticmethod
    def outdated():
        return ApiProblem(409, "movement_data_changed", "分析依据的数据已经更新，请重新分析")

    def refresh_targets(self, week=None):
        latest = {}
        for item in self.repo.find("movement", week=week):
            if item["state"] != "cancelled":
                latest.setdefault((item["enterprise"]["id"], item["line"], item["week"]), item)
        result = []
        for (enterprise, line, target_week), item in latest.items():
            if self.engine.movement_facts.current(item):
                continue
            facts, _ = self.engine.movement_facts.snapshot(enterprise, line, target_week)
            metric = "points" if line == "video" else "tasks"
            catalog = facts["evidenceCatalog"]
            if facts["comparableWeekdays"] and catalog[f"current.{metric}"]["value"] != catalog[f"previous.{metric}"]["value"]:
                result.append((enterprise, line, target_week, item["trigger"]))
        return result

    def create(self, enterprise, line, week, trigger="manual", *, batch_id=None, job_id=None):
        week = validate_week(week)
        with self.store.lock:
            previous = self.active_analysis(enterprise, line, week)
            if previous:
                return previous
            key = job_id or uuid4().hex
            item = self.candidate(enterprise, line, week, trigger, key)
            self.context.jobs.submit("movement", "movement", {"movement": key}, job_id=key,
                                     objects=(("movement", item),), batch_id=batch_id)
        return self.present(item)

    def active_analysis(self, enterprise, line, week):
        return next((item for item in self.list(line, week, enterprise=enterprise)
                     if item["state"] in ("queued", "running", "done")), None)

    def candidate(self, enterprise, line, week, trigger, key):
        entity = self.store.enterprise(enterprise)
        current, before, days = self.engine.comparable(line, week, enterprise)
        if not days:
            raise ApiProblem(422, "no_comparable_data", "所选周没有可比较的同星期数据")
        value = lambda group: int(group.points.sum()) if line == "video" else len(group)
        a, b = value(current), value(before)
        if a == b:
            raise ApiProblem(422, "no_movement", "所选范围的用量没有变化")
        return {"id": key, "enterprise": ref(entity), "line": line, "week": week, "direction": "up" if a > b else "down",
                "change": {"current": a, "previous": b}, "headline": "", "reasons": [], "action": None,
                "confidence": "low", "trigger": trigger, "state": "queued", "error": None, "createdAt": now(),
                "_sourceFingerprint": self.engine.movement_facts.snapshot(enterprise, line, week)[1]}

    def refresh_collected(self, enterprise, line, week, trigger, operation_id):
        with self.store.lock:
            previous = self.active_analysis(enterprise, line, week)
            if previous:
                return "updated" if previous["id"] == operation_id else "current"
            if not self.repo.find("movement", line=line, week=week, enterprise=enterprise, state="done"):
                return "manual"
            item = self.candidate(enterprise, line, week, trigger, operation_id)
            inputs, catalog = self.input(item)
            result = self.reuse_analysis(item, inputs, catalog, operation_id, local=True)
            return "updated" if result is not None else "manual"

    def save_analysis_input(self, key, inputs):
        directory = self.store.directory / "analysis" / key
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / "input.json"
        if not path.is_file():
            staged = directory / "input.partial"
            staged.write_text(dump(inputs))
            staged.replace(path)
        elif json.loads(path.read_text()) != inputs:
            raise self.outdated()

    def input(self, item):
        enterprise, line, week = item["enterprise"]["id"], item["line"], item["week"]
        facts, _ = self.engine.movement_facts.snapshot(enterprise, line, week)
        catalog = dict(facts["evidenceCatalog"])

        def evidence(key, label, amount, section, task=None):
            target = {"page": "enterprise", "enterprise": enterprise, "line": line, "week": week, "tab": "data", "section": section}
            if task:
                target.update(tab="tasks", task=task)
            catalog[key] = {"label": label, "value": str(amount), "target": target}

        profiles = self.context.profiles
        profile = profiles.record(enterprise)
        cutoff = (date.fromisoformat(week) + timedelta(days=6)).isoformat() + "T23:59:59+08:00"
        account = self.engine.accounts.get(enterprise, at=cutoff)
        latest_account = self.engine.accounts.get(enterprise)
        for prefix, snapshot in (("account", account), ("latestAccount", latest_account)):
            if snapshot:
                for field, label in (("remaining", "剩余点数"), ("used7d", "近七日消耗"), ("usedYesterday", "昨日消耗"), ("daysLeft", "预计可用天数"), ("takenAt", "账户采集时间")):
                    if snapshot[field] is not None:
                        evidence(f"{prefix}.{field}", ("所选周末之前账户：" if prefix == "account" else "当前账户：") + label, snapshot[field], "account")
        return {**facts, "enterprise": item["enterprise"], "line": line, "week": week,
                "account": account, "latestAccount": latest_account,
                "profile": {"headline": profile["headline"], "insights": profile["insights"],
                            "tags": profiles.profile_tags(profile, profiles.facts(enterprise)["all"])},
                "annotations": profiles.annotations(enterprise), "evidenceCatalog": catalog}, catalog

    def prepare_analysis(self, payload):
        with self.store.lock:
            item = self.repo.get("movement", payload["movement"])
            if not self.engine.movement_facts.current(item):
                raise self.outdated()
            if item["state"] == "done":
                return item, None, None
            item["state"] = "running"
            self.repo.save("movement", item)
            original = self.engine.movement_facts.original_input(item["id"])
            inputs, catalog = self.input(item) if original is None else (original, original["evidenceCatalog"])
            return item, inputs, catalog

    def analyze(self, job_id, payload):
        item, inputs, catalog = self.prepare_analysis(payload)
        if inputs is None:
            return {"movementId": item["id"]}
        result = self.context.model.run("movement", inputs, MovementResult, job_id)
        return self.complete(item, result, catalog, job_id)

    def reusable_inputs(self, previous, current, texts):
        fields = {"enterprise", "line", "week", "comparableWeekdays", "history", "daily",
                  "unresolvedChains", "account", "latestAccount", "profile", "annotations", "evidenceCatalog"}
        if set(previous) != fields or set(current) != fields:
            return False
        fixed = fields - {"history", "daily", "evidenceCatalog"}
        if any(previous[key] != current[key] for key in fixed):
            return False
        if current["comparableWeekdays"] != list(range(7)):
            return False
        for inputs in (previous, current):
            if (not isinstance(inputs["history"], list) or not isinstance(inputs["daily"], list) or
                    not isinstance(inputs["evidenceCatalog"], dict) or
                    any(not isinstance(point, dict) for point in inputs["history"] + inputs["daily"])):
                return False
        start = date.fromisoformat(current["week"])
        weeks = [(start + timedelta(weeks=offset)).isoformat() for offset in range(-7, 1)]
        days = [(start + timedelta(days=offset)).isoformat() for offset in range(-7, 7)]
        if any(not self.engine.coverage(current["line"], week)["complete"] for week in weeks):
            return False
        for inputs in (previous, current):
            if [point.get("week") for point in inputs["history"]] != weeks:
                return False
            if [point.get("date") for point in inputs["daily"]] != days:
                return False
            if any(point.get("covered") is not True for point in inputs["daily"]):
                return False

        old_catalog, new_catalog = previous["evidenceCatalog"], current["evidenceCatalog"]
        if old_catalog.keys() != new_catalog.keys():
            return False
        rates = {"current.downloadRate", "previous.downloadRate"}
        changed_rates = set()
        for key, old in old_catalog.items():
            new = new_catalog[key]
            if (not isinstance(old, dict) or not isinstance(new, dict) or
                    set(old) != {"label", "value", "target"} or set(new) != set(old)):
                return False
            if old["label"] != new["label"]:
                return False
            old_target, new_target = old["target"], new["target"]
            if not isinstance(old_target, dict) or not isinstance(new_target, dict):
                return False
            if {k: v for k, v in old_target.items() if k != "task"} != {
                k: v for k, v in new_target.items() if k != "task"
            }:
                return False
            if ("task" in old_target) != ("task" in new_target):
                return False
            if old["value"] != new["value"]:
                if key not in rates:
                    return False
                changed_rates.add(key)

        comparisons = []
        for name, before, after in (("history", previous["history"], current["history"]),
                                    ("daily", previous["daily"], current["daily"])):
            for index, (old, new) in enumerate(zip(before, after, strict=True)):
                required = ({"week", "tasks", "points", "downloadRate", "days"} if name == "history" else
                            {"date", "covered", "tasks", "points", "enterprises", "downloadRate"})
                if not required <= old.keys() or old.keys() != new.keys():
                    return False
                if {k: v for k, v in old.items() if k != "downloadRate"} != {
                    k: v for k, v in new.items() if k != "downloadRate"
                }:
                    return False
                old_rate, new_rate = old["downloadRate"], new["downloadRate"]
                if old_rate is None or new_rate is None:
                    if name == "history" or old_rate != new_rate:
                        return False
                    continue
                if (not isinstance(old_rate, (int, float)) or isinstance(old_rate, bool) or
                        not isinstance(new_rate, (int, float)) or isinstance(new_rate, bool) or
                        not 0 <= old_rate <= 1 or not 0 <= new_rate <= 1):
                    return False
                if old_rate != new_rate:
                    period = "previous" if (name == "history" and index == 6) or (name == "daily" and index < 7) else "current"
                    if (name == "history" and index < 6) or f"{period}.downloadRate" not in changed_rates:
                        return False
                comparisons.append((name, index, old_rate, new_rate))

        for period, index in (("previous", 6), ("current", 7)):
            key = f"{period}.downloadRate"
            if any(f"{inputs['history'][index]['downloadRate']:.1%}" != inputs["evidenceCatalog"][key]["value"]
                   for inputs in (previous, current)):
                return False
        if not changed_rates:
            return True

        # 下载率必须保持风险门槛、周间方向以及每日和历史排序。
        settings = self.engine.settings
        thresholds = {settings["alerts"]["stuck"]["downloadRate"], settings["alerts"]["waste"]["downloadRate"],
                      settings["pools"]["help"]["downloadRate"], settings["pools"]["unreliable"]["downloadRate"]}
        for _, _, old_rate, new_rate in comparisons:
            if (old_rate == 0) != (new_rate == 0) or (old_rate == 1) != (new_rate == 1):
                return False
            if any((old_rate < threshold) != (new_rate < threshold) for threshold in thresholds):
                return False
        for name in ("history", "daily"):
            points = [(old, new) for section, _, old, new in comparisons if section == name]
            for index, (old, new) in enumerate(points):
                for other_old, other_new in points[index + 1:]:
                    if (old > other_old) - (old < other_old) != (new > other_new) - (new < other_new):
                        return False
        names = [current["enterprise"]["name"], *self.engine.frame.model.dropna().unique()]
        trend = re.compile(r"下载(?:率|表现)(?:(?:较|比)(?:上周|前周))?(上升|增加|回升|下降|减少|回落|下滑|提升|降低)")
        followup = re.compile(r"(?:跟进|观察|关注|检查|复核|了解|分析|核查|核对|确认|跟踪|查看|记录)(?:当前|后续)?(?:的)?下载(?:率|行为|情况|结果)")
        undownloaded = re.compile(r"(?:未|没有|无)下载(?:的)?(?:任务|尝试|记录|行为|样本|结果|情况)")
        current_rate = current["history"][-1]["downloadRate"]
        previous_rate = current["history"][-2]["downloadRate"]
        for text in texts:
            for name in sorted((str(value) for value in names if value), key=len, reverse=True):
                text = text.replace(name, "")
            if re.search(r"每日|每天|日内|当天|当日|单日|周[一二三四五六日天]|星期|礼拜", text):
                return False
            if re.search(r"略|明显|显著|骤|急|微|猛|激|暴|锐|迅速|快速|加快|较快|更快|过快|缓慢|更慢|过慢|高|低|强|弱|大|小|多|少|差|好|幅度|波动|速度|加深|接近|不足|充足|寥|稀|不佳|欠佳|不理想|糟糕", text):
                return False
            if re.search(r"相比|对比|超过|低于|高于|多于|少于|更高|更低|最高|最低|大于|小于|优于|劣于|领先|落后", text):
                return False
            for match in trend.finditer(text):
                increasing = match.group(1) in ("上升", "增加", "回升", "提升")
                if (increasing and current_rate <= previous_rate) or (not increasing and current_rate >= previous_rate):
                    return False
            remaining = undownloaded.sub("", followup.sub("", trend.sub("", text)))
            if "下载" in remaining or re.search(r"download", remaining, flags=re.IGNORECASE):
                return False
            for phrase in ("近七日消耗", "近7日消耗", "进一步", "一致"):
                text = text.replace(phrase, "")
            if re.search(r"[0-9零〇一二两三四五六七八九十百千万亿半]", text):
                return False
        return True

    def reusable_source(self, item, inputs):
        if item.get("_localRefresh"):
            return bool(item.get("_reusedFrom"))
        with self.store.connection() as conn:
            row = conn.execute("SELECT value FROM rework_objects WHERE kind='job' AND id=?", (item["id"],)).fetchone()
        if row is None:
            return False
        job = json.loads(row[0])
        if (job.get("operation") != "movement" or job.get("payload", {}).get("movement") != item["id"] or
                job.get("job", {}).get("state") != "done"):
            return False
        batch_id = job.get("batchId")
        if not batch_id or item.get("_reusedFrom"):
            return True
        if not isinstance(batch_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", batch_id):
            return False
        with self.store.connection() as conn:
            row = conn.execute("SELECT value FROM rework_objects WHERE kind='pipeline_analysis' AND id=?",
                               (batch_id,)).fetchone()
        if row is None:
            return False
        requests = json.loads(row[0]).get("requests")
        if not isinstance(requests, list):
            return False
        matches = [index for index, keys in enumerate(requests, 1) if isinstance(keys, list) and item["id"] in keys]
        if len(matches) != 1:
            return False
        request_id = batch_id if len(requests) == 1 else f"{batch_id}-{matches[0]}"
        root = (self.store.directory / "analysis" / "batches").resolve()
        path = (root / request_id / "input.json").resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return False
        manifest = json.loads(path.read_text())
        if not isinstance(manifest, dict) or not isinstance(manifest.get("items"), list):
            return False
        entries = [entry for entry in manifest["items"] if isinstance(entry, dict) and entry.get("id") == item["id"]]
        return (len(entries) == 1 and entries[0].get("kind") == "movement" and
                "profile_job_id" in entries[0] and entries[0]["profile_job_id"] is None and
                entries[0].get("inputs") == inputs)

    def reuse_analysis(self, item, inputs, catalog, job_id, *, local=False):
        if (not local and item["trigger"] != "auto") or item["id"] != job_id or inputs["evidenceCatalog"] != catalog:
            return None
        with self.store.lock:
            if not self.engine.movement_facts.current(item):
                return None
            current, current_catalog = self.input(item)
            if current != inputs or current_catalog != catalog:
                return None
            return self._reuse_analysis(item, inputs, catalog, job_id, local=local)

    def _reuse_analysis(self, item, inputs, catalog, job_id, *, local):
        enterprise, line, week = item["enterprise"]["id"], item["line"], item["week"]
        if (inputs["enterprise"] != item["enterprise"] or inputs["line"] != line or inputs["week"] != week):
            return None
        metric = "points" if line == "video" else "tasks"
        values = {period: int(catalog[f"{period}.{metric}"]["value"]) for period in ("current", "previous")}
        if values["current"] == values["previous"] or item["change"] != values:
            return None
        if item["direction"] != ("up" if values["current"] > values["previous"] else "down"):
            return None
        for old in self.repo.find("movement", enterprise=enterprise, line=line, week=week, state="done"):
            if old["id"] == job_id or old.get("enterprise") != item["enterprise"]:
                continue
            if old.get("change") != values or old.get("direction") != item["direction"]:
                continue
            original = self.engine.movement_facts.original_input(old["id"])
            if (not isinstance(original, dict) or not isinstance(original.get("evidenceCatalog"), dict) or
                    not {"comparableWeekdays", "history", "daily", "unresolvedChains"} <= original.keys()):
                continue
            if not self.reusable_source(old, original):
                continue
            reasons = old.get("reasons")
            headline, action, confidence = old.get("headline"), old.get("action"), old.get("confidence")
            if (not isinstance(reasons, list) or not 2 <= len(reasons) <= 3 or
                    not isinstance(headline, str) or not 1 <= len(headline) <= 40 or
                    not isinstance(action, str) or not 1 <= len(action) <= 100 or
                    confidence not in ("high", "medium", "low")):
                continue
            texts = [headline, action]
            selected = []
            for reason in reasons:
                if not isinstance(reason, dict) or set(reason) != {"text", "evidence"}:
                    break
                text = reason["text"]
                if not isinstance(text, str) or not 1 <= len(text) <= 120:
                    break
                if not isinstance(reason["evidence"], dict) or not isinstance(reason["evidence"].get("value"), str):
                    break
                matches = [key for key, evidence in original["evidenceCatalog"].items() if evidence == reason["evidence"]]
                if len(matches) != 1 or matches[0] not in catalog:
                    break
                key = matches[0]
                if not self.numbers_valid(text, reason["evidence"]["value"], item):
                    break
                if not self.numbers_valid(text, catalog[key]["value"], item):
                    break
                selected.append({"text": text, "evidenceId": key})
                texts.append(text)
            if len(selected) != len(reasons) or len({reason["evidenceId"] for reason in selected}) < 2:
                continue
            if not self.reusable_inputs(original, inputs, texts):
                continue
            fingerprint = old.get("_sourceFingerprint")
            if fingerprint is not None and self.engine.movement_facts.fingerprint(original) != fingerprint:
                continue
            available = " ".join(catalog[reason["evidenceId"]]["value"] for reason in selected)
            if not all(self.numbers_valid(text, available, item) for text in (headline, action)):
                continue
            result = MovementResult(headline=headline, reasons=selected, action=action, confidence=confidence)
            item["_reusedFrom"] = old["id"]
            if local:
                self.save_analysis_input(job_id, inputs)
                item["_localRefresh"] = True
            return self.complete(item, result, catalog, job_id)
        return None

    def complete(self, item, result, catalog, job_id):
        with self.store.lock:
            if not self.engine.movement_facts.current(item):
                from .pipeline import queue_event
                queue_event(self.store)
                raise self.outdated()
            _, current_catalog = self.input(item)
            discarded = []
            reasons = []
            for reason in result.reasons:
                if reason.evidenceId not in catalog or current_catalog.get(reason.evidenceId) != catalog[reason.evidenceId]:
                    discarded.append({"evidenceId": reason.evidenceId, "reason": "证据不存在或数据已经变化"})
                elif not self.numbers_valid(reason.text, catalog[reason.evidenceId]["value"], item):
                    discarded.append({"evidenceId": reason.evidenceId, "reason": "原因文字包含无法由关联证据复算的数字"})
                else:
                    reasons.append({"text": reason.text, "evidence": catalog[reason.evidenceId]})
            available = " ".join(reason["evidence"]["value"] for reason in reasons)
            for field in ("headline", "action"):
                if not self.numbers_valid(getattr(result, field), available, item):
                    discarded.append({"field": field, "reason": "结论或建议包含无法由关联证据复算的数字"})
            self.context.model.discarded(job_id, discarded)
            if len(reasons) < 2:
                raise ApiProblem(422, "insufficient_evidence", "模型原因缺少两项可复算的证据")
            if any("field" in entry for entry in discarded):
                raise ApiProblem(422, "unverified_number", "模型结论或建议包含无法核验的数字")
            item.update(headline=result.headline, reasons=reasons, action=result.action, confidence=result.confidence, state="done", error=None)
            self.repo.save("movement", item)
        return {"movementId": item["id"]}

    def numbers_valid(self, text, evidence, item):
        names = [item["enterprise"]["name"], *self.engine.frame.model.dropna().unique()]
        for name in sorted((str(value) for value in names), key=len, reverse=True):
            text = text.replace(name, "")
        def amounts(value):
            return {Decimal(token.rstrip("%")) / (100 if token.endswith("%") else 1) for token in re.findall(r"\d+(?:\.\d+)?%?", value)}
        return amounts(text) <= amounts(evidence or "")


def mount(app: FastAPI, context):
    movements = context.movements

    @app.get("/api/movements")
    @context.cache.cached
    def get_movements(line: Line, week: str, trigger: Literal["auto", "manual"] | None = None):
        with context.store.lock:
            return [movements.get(item["id"]) for item in movements.list(line, validate_week(week), trigger)]

    @app.post("/api/movements")
    def create_movement(body: MovementCreate):
        with context.store.lock:
            return movements.create(body.enterprise, body.line, body.week)

    @app.get("/api/movements/{key}")
    def get_movement(key: str):
        with context.store.lock:
            return movements.get(key)
