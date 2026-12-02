import hashlib
import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import pandas as pd
from fastapi import FastAPI, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .accounts import is_low
from .core import ROOT, ZONE, ApiProblem, Line, digest, dump, now, shift_week, validate_week, week_key
from .engine import ref
from .media import ALLOWED_HOSTS
from .profile_evidence_text import render_facts
from .profile_facts import calculate
from .profile_image_observations import ImageObservation, merge_observations
from .profile_revision import (
    PROFILE_BASIS_VERSION,
    TAG_INSIGHTS,
    ProfileRevision,
    check_review_scope,
    prepare_revision,
    profile_model_key,
    requires_review,
)
from .profile_signals import profile_signals
from .views import roster as customer_roster

OPTIONS = {"category": ["女装", "男装", "童装", "内衣泳装", "面料辅料", "鞋包配饰", "综合"], "role": ["品牌商家", "工厂", "面料商", "设计工作室"], "purpose": ["换色出款", "印花面料", "上身图", "改款设计", "视频展示", "详情图"], "rhythm": ["连续", "按批次", "偶尔"], "skill": ["熟手", "一般", "新手"]}
Dimension = Literal["category", "role", "purpose", "rhythm", "skill"]
Kind = Literal["followup", "special", "other"]
PROFILE_CACHE_VERSION = 3
PROFILE_INPUT_ERRORS = {"insufficient_profile_images", "invalid_media_url", "invalid_evidence"}
PROFILE_MEDIA_PREFIX = re.compile(
    r"^https://(?:" + "|".join(re.escape(host) for host in sorted(ALLOWED_HOSTS)) + r")(?::0*443)?(?:[/?#]|$)",
    re.IGNORECASE,
)


@dataclass
class PreparedProfile:
    job_id: str
    enterprise: str
    inputs: dict
    image_paths: list[Path]
    directory: Path
    profile_version: int
    snapshot: dict
    calculation_key: tuple
    revision: ProfileRevision | None = None


def profile_image_source(urls):
    if not isinstance(urls, list):
        return None
    for url in urls:
        if not isinstance(url, str) or not PROFILE_MEDIA_PREFIX.match(url):
            continue
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.hostname in ALLOWED_HOSTS
                and not parsed.username and not parsed.password and parsed.port in (None, 443)
                and not parsed.path.lower().endswith((".mp4", ".mov", ".webm", ".m4v"))):
            return url
    return None


def select_profile_sample(candidates, limit):
    remaining = [row for _, row in candidates.iterrows()]
    selected = []
    seen = set()
    for annotated in (True, False):
        group = [row for row in remaining if bool(row.annotated) == annotated]
        while group and len(selected) < limit:
            index = next((index for index, row in enumerate(group) if str(row.stratum) not in seen), 0)
            row = group.pop(index)
            selected.append(row)
            seen.add(str(row.stratum))
    return selected


def read_profile_images(media, sources, *, sample, cached_only=False):
    if cached_only:
        data = []
        with media.lock:
            for source in sources:
                name = hashlib.sha256(f"{source}|480".encode()).hexdigest() + ".webp"
                path = media.directory / name
                if path.is_symlink():
                    raise ApiProblem(500, "invalid_cache", "缓存文件类型异常")
                if not path.is_file():
                    return None
                if name not in media.owned:
                    raise ApiProblem(500, "invalid_cache", "缓存文件不在本服务的清单中")
                data.append(path.read_bytes())
        return data
    fetch = partial(media.get, width=480)
    if sample and sources:
        with ThreadPoolExecutor(max_workers=min(4, len(sources))) as executor:
            return list(executor.map(fetch, sources))
    return [fetch(source) for source in sources]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InsightOutput(Strict):
    key: Literal["business", "usage", "workflow", "skill", "pain", "opportunity"]
    text: str = Field(min_length=1, max_length=60)
    confidence: Literal["high", "medium", "low"]
    evidenceIds: list[str] = Field(min_length=1)

    @field_validator("text")
    @classmethod
    def check_sentences(cls, value):
        if len([sentence for sentence in re.split(r"[。！？!?]+", value) if sentence.strip()]) > 2:
            raise ValueError("判断不能超过两句")
        return value


class TagsOutput(Strict):
    category: Literal["女装", "男装", "童装", "内衣泳装", "面料辅料", "鞋包配饰", "综合"] | None
    role: Literal["品牌商家", "工厂", "面料商", "设计工作室"] | None
    purpose: Literal["换色出款", "印花面料", "上身图", "改款设计", "视频展示", "详情图"] | None
    skill: Literal["熟手", "一般", "新手"] | None


class ProfileOutput(Strict):
    headline: str | None = Field(max_length=30)
    insights: list[InsightOutput]
    tags: TagsOutput
    change: str | None = Field(max_length=60)

    @model_validator(mode="after")
    def check_counts(self):
        counts = Counter(item.key for item in self.insights)
        if any(count > (2 if key in ("pain", "opportunity") else 1) for key, count in counts.items()):
            raise ValueError("判断项数量超出限制")
        return self


class ProfileRevisionOutput(ProfileOutput):
    observations: list[ImageObservation]


class ReferencedInsightOutput(InsightOutput):
    text: str = Field(min_length=1, max_length=960)


class ReferencedProfileOutput(ProfileRevisionOutput):
    headline: str | None = Field(max_length=480)
    insights: list[ReferencedInsightOutput]
    change: str | None = Field(max_length=960)

    def render(self, catalog):
        values = self.model_dump(exclude={"observations"})
        for field in ("headline", "change"):
            values[field] = render_facts(values[field], catalog)
        for insight in values["insights"]:
            insight["text"] = render_facts(insight["text"], catalog, allowed=set(insight["evidenceIds"]))
        return ProfileOutput.model_validate(values)


def validate_profile_evidence(result, catalog, evidence_ids=None):
    known_numbers = set(re.findall(r"\d+(?:\.\d+)?%?", " ".join(str(entry["value"] or "") for entry in catalog.values())))
    discarded = []
    for field, text in (("headline", result.headline), ("change", result.change)):
        if text and set(re.findall(r"\d+(?:\.\d+)?%?", text)) - known_numbers:
            discarded.append({"field": field, "value": text, "reason": "数字无法由事实目录核验"})
    insights = []
    for item in result.insights:
        if any(key not in catalog for key in item.evidenceIds):
            discarded.append({"insight": item.model_dump(), "reason": "判断引用了不存在的证据"})
            continue
        evidence = [catalog[key] for key in item.evidenceIds]
        numbers = set(re.findall(r"\d+(?:\.\d+)?%?", item.text))
        available = set(re.findall(r"\d+(?:\.\d+)?%?", " ".join(str(entry["value"] or "") for entry in evidence)))
        if numbers - available:
            discarded.append({"insight": item.model_dump(), "reason": "判断中的数字无法由证据核验"})
            continue
        key = uuid4().hex
        insights.append({"id": key, "key": item.key, "text": item.text, "confidence": item.confidence, "evidence": evidence, "opportunityId": None})
        if evidence_ids is not None:
            evidence_ids[key] = item.evidenceIds
    return discarded, insights


class Text(Strict):
    text: str = Field(min_length=1, max_length=10000)


class TagInput(Strict):
    dimension: Dimension
    value: str | None


class AnchorInput(Strict):
    block: str
    insightId: str | None = None
    quote: str | None = None


class AnnotationInput(Text):
    enterprise: str
    kind: Kind | None = None
    anchor: AnchorInput | None = None


class AnnotationPatch(Strict):
    kind: Kind | None = None
    resolved: bool | None = None


class Profiles:
    def __init__(self, context):
        self.context = context
        self.store = context.store
        self.repo = context.repo
        self.engine = context.engine
        self.facts_cache = {}
        self.snapshot_cache = {}
        self.roster_ids_cache = {}
        with self.store.lock, self.store.connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS profile_calculation_cache (
                enterprise TEXT NOT NULL, kind TEXT NOT NULL, version INTEGER NOT NULL,
                facts_revision INTEGER NOT NULL, week TEXT NOT NULL, thresholds TEXT NOT NULL,
                value TEXT NOT NULL, PRIMARY KEY (enterprise, kind)
            )""")
        context.jobs.register("profile", self.analyze)
        self.migrate_notes()

    def migrate_notes(self):
        with self.store.lock, self.store.connection() as conn:
            rows = list(conn.execute("SELECT notes.*, enterprises.name, enterprises.kind FROM notes JOIN enterprises ON enterprises.id=notes.enterprise_id"))
            for row in rows:
                key = "note-" + row["id"]
                if conn.execute("SELECT 1 FROM rework_objects WHERE kind='note_migration' AND id=?", (key,)).fetchone():
                    continue
                stamp = row["created_at"]
                item = {"id": key, "enterprise": {"id": row["enterprise_id"], "name": row["name"], "kind": row["kind"]}, "kind": None, "anchor": None, "entries": [{"id": row["id"], "text": row["text"], "createdAt": stamp, "editedAt": None}], "resolved": False, "createdAt": stamp, "updatedAt": stamp}
                self.repo.save("annotation", item, conn=conn)
                self.repo.save("note_migration", {"id": key}, conn=conn)

    def calculation_key(self, enterprise):
        self.engine.refresh()
        dependencies = {key: self.engine.settings[key] for key in ("thresholds", "trends")}
        return (enterprise, PROFILE_CACHE_VERSION, self.store.profile_facts_revision(enterprise), week_key(datetime.now(ZONE)), json.dumps(dependencies, sort_keys=True))

    def cached_calculation(self, kind, key, memory, compute):
        with self.store.lock:
            if key not in memory:
                with self.store.connection() as conn:
                    row = conn.execute("SELECT value FROM profile_calculation_cache WHERE enterprise=? AND kind=? AND version=? AND facts_revision=? AND week=? AND thresholds=?", (key[0], kind, *key[1:])).fetchone()
                value = json.loads(row[0]) if row else compute()
                if row is None:
                    with self.store.connection() as conn:
                        conn.execute("""INSERT INTO profile_calculation_cache VALUES (?,?,?,?,?,?,?)
                            ON CONFLICT(enterprise,kind) DO UPDATE SET version=excluded.version,
                            facts_revision=excluded.facts_revision,week=excluded.week,
                            thresholds=excluded.thresholds,value=excluded.value""", (key[0], kind, *key[1:], json.dumps(value, ensure_ascii=False)))
                for old in list(memory):
                    if old[0] == key[0] and old != key:
                        del memory[old]
                memory[key] = value
            return memory[key]

    def facts(self, enterprise):
        with self.store.lock:
            key = self.calculation_key(enterprise)
            facts = self.cached_calculation("facts", key, self.facts_cache, lambda: calculate(self.engine, enterprise))
            account = self.engine.accounts.get(enterprise)
            return {scope: {**value, "account": account} if value and account else value for scope, value in facts.items()}

    def record(self, enterprise):
        try:
            return self.repo.get("profile", enterprise)
        except ApiProblem as error:
            if error.status != 404:
                raise
            return {"id": enterprise, "version": 0, "generatedAt": None, "headline": None, "insights": [], "tags": [], "manualTags": [], "change": None, "snapshot": None}

    def annotations(self, enterprise=None, from_=None, to=None, resolved=None):
        items = self.repo.find("annotation", enterprise=enterprise)
        migrated = [item["id"][5:] for item in items if item["id"].startswith("note-")]
        if migrated:
            with self.store.connection() as conn:
                existing = {row[0] for row in conn.execute("SELECT id FROM notes")}
            items = [item for item in items if not item["id"].startswith("note-") or item["id"][5:] in existing]
        return sorted((item for item in items if (from_ is None or item["createdAt"][:10] >= from_) and (to is None or item["createdAt"][:10] <= to) and (resolved is None or item["resolved"] == resolved)), key=lambda item: item["updatedAt"], reverse=True)

    def add_annotation(self, enterprise, text, kind=None, anchor=None):
        entity = self.store.enterprise(enterprise)
        stamp = now()
        if anchor:
            block = anchor["block"]
            if block.startswith("record:"):
                with self.store.connection() as conn:
                    record = conn.execute("SELECT 1 FROM tasks WHERE row_key=? AND enterprise_id=? AND line IN ('inspiration','video')", (block.removeprefix("record:"), enterprise)).fetchone()
                if record is None:
                    raise ApiProblem(422, "invalid_record_anchor", "记录批注必须关联当前企业的真实记录")
            if block.startswith("case:"):
                fact = self.context.cases.fact(block.removeprefix("case:"))
                if fact.enterprise != enterprise:
                    raise ApiProblem(422, "invalid_case_anchor", "Case 批注必须关联当前企业的真实记录")
            anchor = {**anchor, "insightId": anchor.get("insightId"), "quote": anchor.get("quote"), "stale": False}
        item = {"id": uuid4().hex, "enterprise": ref(entity), "kind": kind, "anchor": anchor, "entries": [{"id": uuid4().hex, "text": text, "createdAt": stamp, "editedAt": None}], "resolved": False, "createdAt": stamp, "updatedAt": stamp}
        self.repo.save("annotation", item)
        return item

    def snapshot(self, enterprise, annotations=None):
        annotations = self.annotations(enterprise) if annotations is None else annotations
        account = self.engine.accounts.get(enterprise)
        return self.snapshot_stats(enterprise) | {"annotations": digest(json.dumps(annotations, ensure_ascii=False, sort_keys=True)),
                                                  "account": digest(dump(account)) if account else None,
                                                  "accountLow": is_low(account)}

    def snapshot_stats(self, enterprise):
        with self.store.lock:
            key = self.calculation_key(enterprise)
            return self.cached_calculation("snapshot", key, self.snapshot_cache, lambda: self.calculate_snapshot_stats(enterprise))

    def calculate_snapshot_stats(self, enterprise):
        frame = self.engine.frame.iloc[self.engine.enterprise_all_indices.get(enterprise, [])]
        current = week_key(datetime.now(ZONE))
        weeks = [shift_week(current, offset) for offset in range(-5, 0)]
        parts = [frame[frame.week == week] for week in weeks]
        def types(part):
            return Counter(str(row.intent or row.mode) for row in part.itertuples() if row.intent or row.mode)
        counts = [len(part) for part in parts]
        with self.store.connection() as conn:
            other = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM tasks WHERE enterprise_id=? AND line='other'", (enterprise,))]
        for index, week in enumerate(weeks):
            counts[index] += sum(item["week"] == week for item in other)
        recent_types = types(parts[-1])
        previous_types = types(frame[frame.week < weeks[-1]])
        recent_models = Counter(str(value) for value in parts[-1].model.dropna() if value)
        previous_models = Counter(str(value) for value in frame[frame.week < weeks[-1]].model.dropna() if value)
        for item in other:
            label = item.get("mode") or item.get("scene")
            if label and item["week"] == weeks[-1]:
                recent_types[str(label)] += 1
            elif label and item["week"] < weeks[-1]:
                previous_types[str(label)] += 1
            model = item.get("model")
            if model and item["week"] == weeks[-1]:
                recent_models[str(model)] += 1
            elif model and item["week"] < weeks[-1]:
                previous_models[str(model)] += 1
        result = {"weeks": counts, "model": recent_models.most_common(1)[0][0] if recent_models else None, "previousModel": previous_models.most_common(1)[0][0] if previous_models else None, "types": dict(recent_types), "previousTypes": dict(previous_types)}
        return result

    def is_pending(self, enterprise, record=None, snapshot=None, facts=None, settings=None):
        record = record or self.record(enterprise)
        facts = facts if facts is not None else self.facts(enterprise)["all"]
        settings = settings or self.store.settings()["pipeline"]
        if not facts or facts["totals"]["tasks"] < settings["profileMinTasks"]:
            return False
        if not record["generatedAt"]:
            return True
        if record.get("_reviewRequired"):
            return True
        basis = record.get("_analysisBasis") or {}
        checked_at = basis.get("validatedAt") if basis.get("profileVersion") == record["version"] else None
        if datetime.now(ZONE) - datetime.fromisoformat(checked_at or record["generatedAt"]) > timedelta(days=settings["profileMaxAgeDays"]):
            return True
        snapshot = snapshot or self.snapshot(enterprise)
        old = record.get("snapshot") or {}
        if snapshot["annotations"] != old.get("annotations"):
            return True
        if snapshot["accountLow"] != old.get("accountLow", False) or (snapshot["account"] is not None and old.get("account") is None):
            return True
        if snapshot == old:
            return False
        weeks = snapshot["weeks"]
        baseline = sum(weeks[:4]) / 4
        changed = (weeks[-1] > 0 if baseline == 0 else abs(weeks[-1] - baseline) / baseline > .5)
        model_changed = snapshot["model"] and snapshot["previousModel"] and snapshot["model"] != snapshot["previousModel"]
        new_type = any(count / weeks[-1] > .2 and key not in snapshot["previousTypes"] for key, count in snapshot["types"].items()) if weeks[-1] else False
        return bool(changed or model_changed or new_type or (weeks[-1] and not weeks[-2] and not weeks[-3]))

    def profile_state(self, enterprise, record, facts, running, settings, annotations=None):
        count = facts["totals"]["tasks"] if facts else 0
        snapshot = None
        if annotations is not None and record["generatedAt"]:
            snapshot = self.snapshot(enterprise, annotations)
        state = "facts_only" if count < settings["profileMinTasks"] else "none" if not record["version"] else "stale" if self.is_pending(enterprise, record, snapshot, facts, settings) else "ready"
        if running and running["job"]["state"] in ("queued", "running"):
            state = "generating"
        elif running and running["job"]["state"] == "failed" and not record["version"]:
            state = "failed"
        return state

    def profile_tags(self, record, facts):
        tags = [tag for tag in record["tags"] if tag["dimension"] != "rhythm"]
        if facts and "rhythm" not in record.get("manualTags", []):
            tags.append({"dimension": "rhythm", "value": {"continuous": "连续", "batch": "按批次", "occasional": "偶尔"}[facts["rhythm"]["kind"]], "source": "rule"})
        else:
            tags.extend(tag for tag in record["tags"] if tag["dimension"] == "rhythm")
        return tags

    def get(self, enterprise, week=None):
        if week is not None:
            week = validate_week(week)
        entity = self.store.enterprise(enterprise)
        record = self.record(enterprise)
        facts = self.facts(enterprise)
        with self.store.connection() as conn:
            row = conn.execute("SELECT value FROM rework_objects WHERE kind='job' AND json_extract(value,'$.operation')='profile' AND json_extract(value,'$.payload.enterprise')=? ORDER BY rowid DESC LIMIT 1", (enterprise,)).fetchone()
        running = json.loads(row[0]) if row else None
        annotations = self.annotations(enterprise)
        state = self.profile_state(enterprise, record, facts["all"], running, self.store.settings()["pipeline"], annotations)
        tags = self.profile_tags(record, facts["all"])
        self.engine.refresh()
        frame = self.engine.frame.iloc[self.engine.enterprise_all_indices.get(enterprise, [])].tail(8)
        return {"enterprise": ref(entity), "adminPhone": entity["admin_phone"], "state": state, "version": record["version"], "generatedAt": record["generatedAt"], "headline": record["headline"], "insights": record["insights"], "tags": tags, "change": record["change"], "facts": facts, "samples": [self.engine.task(row) for _, row in frame.iterrows()], "annotations": annotations, "movements": self.context.movements.list(week=week, enterprise=enterprise)}

    def pending(self, limit):
        if limit is not None and limit <= 0:
            return []
        with self.store.lock:
            self.engine.refresh()
            enterprises = list(self.engine.enterprises)
        with self.store.connection() as conn:
            initializing = conn.execute("SELECT 1 FROM rework_objects p JOIN rework_objects i ON i.kind='profile_init' AND i.id=p.id WHERE p.kind='pipeline' AND json_extract(p.value,'$.finishedAt') IS NULL LIMIT 1").fetchone() is not None
        latest = {}
        with self.store.connection() as conn:
            for row in conn.execute("""SELECT value FROM rework_objects WHERE kind='job'
                    AND json_extract(value,'$.operation')='profile' ORDER BY rowid"""):
                item = json.loads(row[0])
                latest[item["payload"]["enterprise"]] = item
        if initializing and limit is not None:
            limit = min(limit, 10)
        instant = datetime.now(ZONE)
        result = []
        for enterprise in enterprises:
            with self.store.lock:
                record = self.record(enterprise)
                previous = latest.get(enterprise)
                if previous:
                    job = previous["job"]
                    if job["state"] in ("queued", "running"):
                        continue
                    if job["state"] == "failed" and job["finishedAt"]:
                        error = (job.get("error") or {}).get("code")
                        if error in PROFILE_INPUT_ERRORS:
                            include_context = error == "invalid_evidence"
                            key = "inputVersion" if include_context else "mediaVersion"
                            if previous["payload"].get(key) == self.input_version(enterprise, include_context=include_context):
                                continue
                        else:
                            finished = datetime.fromisoformat(job["finishedAt"])
                            if instant - finished < timedelta(hours=1):
                                continue
                if (not initializing or not record["version"]) and self.is_pending(enterprise, record):
                    result.append(enterprise)
                    if limit is not None and len(result) >= limit:
                        break
        return result

    def collected_targets(self):
        with self.store.lock:
            self.engine.refresh()
            enterprises = set(self.engine.enterprises)
            with self.store.connection() as conn:
                active = {row[0] for row in conn.execute("""SELECT json_extract(value,'$.payload.enterprise')
                    FROM rework_objects WHERE kind='job' AND state IN ('queued','running')
                    AND json_extract(value,'$.operation')='profile'""")}
            result = []
            for record in self.repo.find("profile"):
                enterprise = record["id"]
                if (enterprise not in enterprises or enterprise in active or not record["version"]
                        or not record["generatedAt"]):
                    continue
                basis = record.get("_analysisBasis") or {}
                valid_basis = (basis.get("format") == PROFILE_BASIS_VERSION
                               and basis.get("profileVersion") == record["version"])
                if valid_basis or self.is_pending(enterprise, record):
                    result.append(enterprise)
            return result

    def refresh_collected(self, enterprise, operation_id, revision_key=None):
        if (not isinstance(operation_id, str) or not operation_id or Path(operation_id).name != operation_id
                or operation_id in (".", "..")):
            raise ValueError("档案分析任务目录无效")
        with self.store.lock:
            record = self.record(enterprise)
            if not record["version"] or not record["generatedAt"]:
                return "current"
            with self.store.connection() as conn:
                active = conn.execute("""SELECT 1 FROM rework_objects WHERE kind='job'
                    AND state IN ('queued','running') AND json_extract(value,'$.operation')='profile'
                    AND json_extract(value,'$.payload.enterprise')=? LIMIT 1""", (enterprise,)).fetchone()
            if active:
                return "current"
            basis = record.get("_analysisBasis") or {}
            if basis.get("format") != PROFILE_BASIS_VERSION or basis.get("profileVersion") != record["version"]:
                return "manual" if self.is_pending(enterprise, record) else "current"
            revision_key = revision_key or profile_model_key(self.store.directory)
            sample = basis.get("imageSelection", "sample") == "sample"
            try:
                prepared = self.prepare_analysis(operation_id, {"enterprise": enterprise}, sample=sample,
                                                 revision_key=revision_key, local_only=True)
            except ApiProblem as error:
                if error.payload["code"] not in ("insufficient_profile_images", "invalid_media_url"):
                    raise
                prepared = "manual"
            if prepared == "manual":
                record["_reviewRequired"] = True
                self.repo.save("profile", record, enterprise=enterprise)
                return "manual"
            if prepared is None:
                return "current"
            try:
                if prepared.revision.requires_model:
                    record["_reviewRequired"] = True
                    self.repo.save("profile", record, enterprise=enterprise)
                    return "manual"
                updated_basis = {**prepared.revision.basis, "profileVersion": record["version"],
                                 "validatedAt": basis.get("validatedAt")}
                if (prepared.snapshot == record.get("snapshot") and updated_basis == basis
                        and not self.is_pending(enterprise, record, prepared.snapshot)):
                    return "current"
                self.refresh_statistics(prepared)
                return "updated"
            finally:
                self.cleanup_analysis(prepared)

    def media_version(self, enterprise):
        with self.store.connection() as conn:
            rows = list(conn.execute("SELECT row_key,payload FROM tasks WHERE enterprise_id=? ORDER BY row_key", (enterprise,)))
        media = [(row["row_key"], payload.get("inputs"), payload.get("outputs"))
                 for row in rows for payload in [json.loads(row["payload"])] if payload.get("inputs") and payload.get("outputs")]
        return digest(dump(media))

    def input_version(self, enterprise, *, include_context=True, media_version=None):
        media_version = media_version or self.media_version(enterprise)
        if not include_context:
            return media_version
        snapshot = self.snapshot(enterprise)
        account = self.engine.accounts.get(enterprise)
        balances = [account[key] for key in ("remaining", "total", "used7d", "usedYesterday")] if account else None
        return digest(dump([media_version, {key: value for key, value in snapshot.items() if key != "account"}, balances]))

    def initialization_counts(self):
        with self.store.connection() as conn:
            row = conn.execute("""
                WITH eligible AS (
                    SELECT enterprise_id FROM tasks GROUP BY enterprise_id HAVING COUNT(*)>=?
                )
                SELECT COUNT(*) AS eligible,
                    COALESCE(SUM(COALESCE(json_extract(p.value,'$.version'),0)>0),0) AS completed
                FROM eligible e LEFT JOIN rework_objects p
                    ON p.kind='profile' AND p.enterprise_id=e.enterprise_id
            """, (self.store.settings()["pipeline"]["profileMinTasks"],)).fetchone()
        return {"eligible": row["eligible"], "completed": row["completed"], "remaining": row["eligible"] - row["completed"]}

    def initialize(self, limit=10):
        self.engine.refresh()
        items = []
        if limit <= 0:
            return items
        active = {item.get("payload", {}).get("enterprise") for item in self.repo.find("job") if item.get("operation") == "profile" and item["job"]["state"] in ("queued", "running")}
        for enterprise in self.engine.enterprises:
            if enterprise not in active and self.record(enterprise)["version"] == 0 and self.is_pending(enterprise):
                items.append(self.refresh(enterprise))
                if len(items) >= min(max(limit, 0), 10):
                    break
        return items

    def refresh(self, enterprise, *, batch_id=None, job_id=None):
        self.store.enterprise(enterprise)
        facts = self.facts(enterprise)["all"]
        minimum = self.store.settings()["pipeline"]["profileMinTasks"]
        if not facts or facts["totals"]["tasks"] < minimum:
            raise ApiProblem(422, "insufficient_tasks", f"累计任务少于{minimum}个，无法生成判断层")
        with self.store.lock:
            with self.store.connection() as conn:
                active = conn.execute("""SELECT value FROM rework_objects WHERE kind='job' AND state IN ('queued','running')
                    AND json_extract(value,'$.operation')='profile' AND json_extract(value,'$.payload.enterprise')=? LIMIT 1""", (enterprise,)).fetchone()
            if active:
                record = json.loads(active[0])
                job = record["job"]
                if job["state"] in ("queued", "running"):
                    return job
            media_version = self.media_version(enterprise)
            payload = {"enterprise": enterprise, "mediaVersion": media_version,
                       "inputVersion": self.input_version(enterprise, media_version=media_version),
                       "revisionFormat": 2, "forceReview": not self.is_pending(enterprise, facts=facts)}
            options = {}
            if batch_id is not None:
                options["batch_id"] = batch_id
            if job_id is not None:
                options["job_id"] = job_id
            return self.context.jobs.submit("profiles", "profile", payload, **options)

    def roster(self, line, week):
        self.engine.refresh()
        revision = self.store.revisions()["facts_revision"]
        entity_key = tuple((key, item["kind"], item["contract"]) for key, item in self.engine.enterprises.items())
        key = (line, week, revision, entity_key)
        if key not in self.roster_ids_cache:
            self.roster_ids_cache = {item: value for item, value in self.roster_ids_cache.items() if item[2:] == key[2:]}
            self.roster_ids_cache[key] = [item["enterprise"]["id"] for item in customer_roster(self.engine, line, week)["rows"]]
        enterprises = self.roster_ids_cache[key]
        with self.store.connection() as conn:
            records = {}
            annotations_by_enterprise = defaultdict(list)
            jobs = {}
            movements = {}
            existing_notes = {row[0] for row in conn.execute("SELECT id FROM notes")}
            for row in conn.execute("SELECT kind,enterprise_id,value FROM rework_objects WHERE kind IN ('profile','annotation','movement') OR (kind='job' AND json_extract(value,'$.operation')='profile') ORDER BY rowid DESC"):
                item = json.loads(row["value"])
                kind = row["kind"]
                enterprise = row["enterprise_id"]
                if kind == "profile":
                    records[enterprise] = item
                elif kind == "annotation":
                    if not item["id"].startswith("note-") or item["id"][5:] in existing_notes:
                        annotations_by_enterprise[enterprise].append(item)
                elif kind == "job":
                    jobs.setdefault(item.get("payload", {}).get("enterprise"), item)
                elif (item.get("line") == line and item.get("week") == week and item["state"] != "cancelled" and
                      self.engine.movement_facts.current(item)):
                    movements.setdefault(enterprise, item)
        settings = self.store.settings()["pipeline"]
        result = []
        for enterprise in enterprises:
            record = records.get(enterprise) or {"id": enterprise, "version": 0, "generatedAt": None, "headline": None, "insights": [], "tags": [], "manualTags": [], "change": None, "snapshot": None}
            facts = self.facts(enterprise)["all"]
            annotations = sorted(annotations_by_enterprise[enterprise], key=lambda item: item["updatedAt"], reverse=True)
            latest = annotations[0] if annotations else None
            movement = movements.get(enterprise)
            if movement:
                movement = self.context.movements.present(movement)
            result.append({"enterpriseId": enterprise, "profileState": self.profile_state(enterprise, record, facts, jobs.get(enterprise), settings, annotations), "headline": record["headline"]["text"] if record["headline"] else None, "tags": self.profile_tags(record, facts), "annotationCount": len(annotations), "lastAnnotation": {"text": latest["entries"][-1]["text"].splitlines()[0], "at": latest["updatedAt"], "kind": latest["kind"]} if latest and latest["entries"] else None, "movement": {key: movement[key] for key in ("id", "direction", "headline", "state")} if movement else None})
        return result

    def prepare_analysis(self, job_id, payload, *, sample=False, revision_key=None, local_only=False,
                         cache_only=False, force_review=False):
        enterprise = payload["enterprise"]
        with self.store.lock:
            if self.repo.find("profile_applied", state=job_id):
                return
            profile = self.get(enterprise)
            record = self.record(enterprise) if revision_key else None
            snapshot = self.snapshot(enterprise)
            calculation_key = self.calculation_key(enterprise)
            frame = self.engine.frame.iloc[self.engine.enterprise_all_indices.get(enterprise, [])]
            with self.store.connection() as conn:
                other = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM tasks WHERE enterprise_id=? AND line='other'", (enterprise,))]
            if other:
                for item in other:
                    item["intent"] = None
                frame = pd.concat([frame, pd.DataFrame(other)], ignore_index=True)
            counts = frame.prompt[frame.prompt.fillna("") != ""].value_counts()
            prompts = [{"text": str(text), "count": int(count)} for text, count in counts.head(15).items()]
            catalog = {}
            for scope, facts in profile["facts"].items():
                if facts:
                    for name, value in facts["totals"].items():
                        catalog[f"{scope}.totals.{name}"] = {"label": name, "value": str(value) if value is not None else None, "target": {"page": "enterprise", "enterprise": enterprise, "tab": "profile", "section": "facts.core"}}
                    if facts.get("account"):
                        for name, label in (("remaining", "剩余点数"), ("total", "账户总点数"), ("used7d", "近七日消耗"), ("usedYesterday", "昨日消耗"), ("daysLeft", "预计可用天数"), ("takenAt", "账户采集时间")):
                            value = facts["account"][name]
                            catalog[f"{scope}.account.{name}"] = {"label": label, "value": str(value) if value is not None else None, "target": {"page": "enterprise", "enterprise": enterprise, "tab": "data", "section": "account"}}
            candidates = frame[frame.inputs.map(bool) & frame.outputs.map(bool)].copy()
            annotations = defaultdict(list)
            for annotation in profile["annotations"]:
                block = (annotation.get("anchor") or {}).get("block", "")
                if block.startswith("record:"):
                    annotations[block.removeprefix("record:")].extend(entry["text"] for entry in annotation["entries"])
            candidates["annotated"] = candidates.row_key.isin(annotations)
            candidates["frequency"] = candidates.prompt.map(counts)
            candidates["stratum"] = candidates.intent.fillna(candidates["mode"]).fillna(candidates.scene)
            if sample:
                candidates["input_url"] = candidates.inputs.map(profile_image_source)
                candidates["output_url"] = candidates.outputs.map(profile_image_source)
                candidates = candidates.dropna(subset=["input_url", "output_url"])
                candidates = candidates.sort_values(["annotated", "frequency", "created_at", "row_key"],
                                                    ascending=[False, False, False, True], kind="stable")
                selected = select_profile_sample(candidates, 4)
                if not selected:
                    raise ApiProblem(422, "insufficient_profile_images", "没有可读取的输入和输出图片，无法完成看图分析")
            else:
                candidates = candidates.sort_values(["annotated", "frequency", "created_at"], ascending=[False, False, False])
                readable = candidates.inputs.map(lambda urls: not urlsplit(urls[0]).path.lower().endswith((".mp4", ".mov", ".webm", ".m4v"))) & candidates.outputs.map(lambda urls: not urlsplit(urls[0]).path.lower().endswith((".mp4", ".mov", ".webm", ".m4v")))
                candidates = candidates[readable].copy()
                candidates = candidates.groupby("stratum", sort=False, dropna=False).head(8)
                strata = defaultdict(list)
                for _, row in candidates.iterrows():
                    strata[str(row.stratum)].append(row)
                selected = [row for values in strata.values() for row in values if row.row_key in annotations][:8]
                selected_keys = {row.row_key for row in selected}
                strata = {key: [row for row in values if row.row_key not in selected_keys] for key, values in strata.items()}
                strata = {key: values for key, values in strata.items() if values}
                while strata and len(selected) < 8:
                    for key in list(strata):
                        selected.append(strata[key].pop(0))
                        if not strata[key]:
                            del strata[key]
                        if len(selected) == 8:
                            break
                if len(selected) < 8:
                    raise ApiProblem(422, "insufficient_profile_images", "可读取的输入和输出图片少于八组，无法完成看图分析")
            representative = frame[frame.prompt.isin([item["text"] for item in prompts])].drop_duplicates("prompt")
            task_rows = {str(row.row_key): row for _, row in representative.iterrows()}
            task_rows.update({str(row.row_key): row for row in selected})
            task_rows.update({str(row.row_key): row for _, row in frame[frame.row_key.isin(annotations)].iterrows()})
            if record:
                cited = {evidence["target"].get("task") for insight in record["insights"] for evidence in insight["evidence"]}
                cited.update(key for keys in record.get("_analysisBasis", {}).get("evidenceIds", {}).values() for key in keys)
                task_rows.update({str(row.row_key): row for _, row in frame[frame.row_key.isin(cited)].iterrows()})
            task_sources = {}
            for key, row in task_rows.items():
                target = {"page": "enterprise", "enterprise": enterprise, "tab": "profile", "section": "facts.core"} if row.line == "other" else {"page": "enterprise", "enterprise": enterprise, "line": row.line, "tab": "tasks", "task": key}
                catalog[key] = {"label": ("其他任务（见事实统计）：" if row.line == "other" else "任务：") + str(row.scene), "value": str(row.prompt), "target": target}
                if revision_key:
                    task_sources[key] = digest(dump([row.line, row.scene, row["mode"], row.model, row.prompt,
                                                     row.inputs, row.outputs, row.status, bool(row.downloaded)]))
            old = {key: profile[key] for key in ("headline", "insights", "tags", "change")}
            annotated_records = frame[frame.row_key.isin(annotations)]
            inputs = {"enterprise": profile["enterprise"], "facts": profile["facts"], "prompts": prompts,
                      "images": [], "annotations": profile["annotations"],
                      "annotatedRecords": [
                          {"row_key": row.row_key, "prompt": str(row.prompt) if revision_key else row.prompt,
                           "annotations": annotations[row.row_key]}
                          for _, row in annotated_records.iterrows()
                      ],
                      "previous": old, "evidenceCatalog": catalog}
            if local_only and requires_review(revision_key, record, inputs, task_sources, snapshot, self.store.settings()):
                return "manual"
        root = (self.store.directory / "work" / "profile" / digest(enterprise)).resolve()
        if not isinstance(job_id, str) or not job_id or Path(job_id).name != job_id or job_id in (".", ".."):
            raise ValueError("档案分析任务目录无效")
        directory = root / job_id
        if directory.is_symlink():
            raise ValueError("档案分析任务目录类型无效")
        prepared = PreparedProfile(job_id, enterprise, inputs, [], directory, profile["version"], snapshot, calculation_key)
        ready = False
        try:
            directory.mkdir(parents=True, exist_ok=True)
            image_sources = []
            for index, row in enumerate(selected):
                paths = {}
                pair = (("input", row.input_url), ("output", row.output_url)) if sample else (("input", row.inputs[0]), ("output", row.outputs[0]))
                for name, url in pair:
                    path = directory / f"{index}-{name}.webp"
                    if path.is_symlink() or (path.exists() and not path.is_file()):
                        raise ValueError("档案分析图片路径类型无效")
                    prepared.image_paths.append(path)
                    image_sources.append(url)
                    paths[name] = str(path)
                image = {"row_key": row.row_key, "type": row.intent or row["mode"] or row.scene, **paths}
                if revision_key:
                    image["prompt"] = str(row.prompt)
                inputs["images"].append(image)
            image_data = read_profile_images(self.context.media, image_sources, sample=sample,
                                             cached_only=local_only or cache_only)
            if image_data is None:
                return "manual"
            for path, data in zip(prepared.image_paths, image_data, strict=True):
                path.write_bytes(data)
            if revision_key:
                prepared.revision = prepare_revision(revision_key, record, inputs, tuple(prepared.image_paths),
                                                     task_sources, snapshot, self.store.settings(), force_review=force_review)
                prepared.revision.basis["imageSelection"] = "sample" if sample else "full"
                prepared.revision.basis["calculationKey"] = list(calculation_key)
            ready = True
            return prepared
        finally:
            if not ready:
                self.cleanup_analysis(prepared)

    def cleanup_analysis(self, prepared):
        for path in prepared.image_paths:
            path.unlink(missing_ok=True)
        if prepared.directory.is_dir() and not any(prepared.directory.iterdir()):
            prepared.directory.rmdir()

    def analyze(self, job_id, payload):
        new_revision = payload.get("revisionFormat") in (1, 2)
        if new_revision:
            if not isinstance(job_id, str) or not job_id or Path(job_id).name != job_id or job_id in (".", ".."):
                raise ValueError("档案分析任务目录无效")
            root = (self.store.directory / "analysis").resolve()
            directory = (root / job_id).resolve()
            if not directory.is_relative_to(root):
                raise ValueError("模型任务目录无效")
            source = directory / "input.json"
            if source.is_file() and "reviewKeys" not in json.loads(source.read_text()):
                new_revision = False
        revision_key = profile_model_key(self.store.directory) if new_revision else None
        prepared = self.prepare_analysis(job_id, payload, revision_key=revision_key,
                                         force_review=new_revision and payload.get("forceReview", True))
        if prepared is None:
            return
        try:
            try:
                if prepared.revision:
                    instruction = (ROOT / "server/fd_desk/prompts/profile_revision.md").read_text()
                    output_model = ProfileRevisionOutput
                    if payload["revisionFormat"] == 2:
                        instruction += (ROOT / "server/fd_desk/prompts/profile_evidence_text.md").read_text()
                        output_model = ReferencedProfileOutput
                    if not prepared.revision.requires_model:
                        return self.refresh_statistics(prepared)
                    result = self.context.model.run("profile", prepared.revision.inputs,
                                                    output_model, job_id, instruction=instruction)
                else:
                    result = self.context.model.run("profile", prepared.inputs, ProfileOutput, job_id)
            except Exception as error:
                self.context.model.discarded(job_id, [{"reason": "模型调用或输出结构校验失败", "error": str(error)}])
                raise
            return self.complete_analysis(prepared, result)
        finally:
            self.cleanup_analysis(prepared)

    def analysis_record(self, prepared, conn):
        if conn.execute("SELECT 1 FROM rework_objects WHERE kind='profile_applied' AND id=?",
                        (prepared.job_id,)).fetchone():
            return None
        current = self.record(prepared.enterprise)
        if (current["version"] != prepared.profile_version or
                self.calculation_key(prepared.enterprise) != prepared.calculation_key or
                self.snapshot(prepared.enterprise) != prepared.snapshot):
            raise ApiProblem(409, "profile_input_changed", "分析期间档案、输入数据或批注发生变化，请重新生成")
        if prepared.revision and profile_signals(prepared.inputs, prepared.snapshot, self.store.settings()) != prepared.revision.basis["signals"]:
            raise ApiProblem(409, "profile_input_changed", "分析期间风险判定依据发生变化，请重新生成")
        return current

    def save_analysis(self, prepared, current, conn):
        self.repo.save("profile", current, enterprise=prepared.enterprise, conn=conn)
        self.repo.save("profile_applied", {"id": prepared.job_id, "enterprise": prepared.enterprise},
                       state=prepared.job_id, conn=conn)

    def refresh_statistics(self, prepared):
        revision = prepared.revision
        if revision is None or revision.requires_model:
            raise ValueError("档案仍需要模型判断")
        with self.store.lock, self.store.connection() as conn:
            current = self.analysis_record(prepared, conn)
            if current is None:
                return
            current.update(snapshot=prepared.snapshot, insights=revision.preserved)
            current.pop("_reviewRequired", None)
            current["_analysisBasis"] = {**revision.basis, "profileVersion": current["version"], "validatedAt": now()}
            self.save_analysis(prepared, current, conn)

    def complete_analysis(self, prepared, result):
        job_id = prepared.job_id
        enterprise = prepared.enterprise
        snapshot = prepared.snapshot
        old = prepared.inputs["previous"]
        catalog = prepared.inputs["evidenceCatalog"]
        revision = prepared.revision
        evidence_ids = {}
        if revision:
            if not isinstance(result, ProfileRevisionOutput):
                result = ProfileRevisionOutput.model_validate(result)
            check_review_scope(revision, result)
            observations = merge_observations(revision.basis["observations"], revision.observation_keys, result.observations)
            if isinstance(result, ReferencedProfileOutput):
                result = result.render(catalog)
        else:
            result = ProfileOutput.model_validate(result)
        discarded, insights = validate_profile_evidence(result, catalog, evidence_ids)
        self.context.model.discarded(job_id, discarded)
        if any("field" in item for item in discarded):
            raise ApiProblem(422, "invalid_evidence", "摘要中的数字无法由事实目录核验")
        with self.store.lock, self.store.connection() as conn:
            current = self.analysis_record(prepared, conn)
            if current is None:
                return
            stamp = now()
            if current["version"]:
                old_version = {"id": f"{enterprise}:{current['version']}", "enterprise": enterprise, "version": current["version"], "generatedAt": current["generatedAt"], "headline": current["headline"]["text"] if current["headline"] else None, "change": current["change"]}
                self.repo.save("profile_version", old_version, enterprise=enterprise, conn=conn)
            changed_tags = TAG_INSIGHTS if revision is None else {
                dimension for dimension, key in TAG_INSIGHTS.items() if key in revision.review_keys
            }
            tags = [tag for tag in current["tags"] if tag["dimension"] in current.get("manualTags", []) or
                    (revision and tag["dimension"] not in changed_tags)]
            for dimension, value in result.tags.model_dump().items():
                if value and dimension in changed_tags and dimension not in current.get("manualTags", []):
                    tags.append({"dimension": dimension, "value": value, "source": "agent"})
            headline = current["headline"] if current["headline"] and current["headline"]["source"] == "manual" else {"text": result.headline, "source": "agent", "updatedAt": stamp} if result.headline else None
            if revision:
                insights = revision.preserved + insights
            current.update(version=current["version"] + 1, generatedAt=stamp, headline=headline, insights=insights, tags=tags, change=result.change, snapshot=snapshot)
            current.pop("_reviewRequired", None)
            if revision:
                current["_analysisBasis"] = {**revision.basis, "observations": observations,
                                             "evidenceIds": revision.basis["evidenceIds"] | evidence_ids,
                                             "profileVersion": current["version"], "validatedAt": stamp}
            else:
                current.pop("_analysisBasis", None)
            annotations = self.annotations(enterprise)
            for annotation in annotations:
                anchor = annotation.get("anchor")
                if anchor and anchor.get("insightId"):
                    original = next((item for item in old["insights"] if item["id"] == anchor["insightId"]), None)
                    matching = next((item for item in insights if original and item["key"] == original["key"] and item["text"] == original["text"]), None)
                    if matching:
                        anchor["insightId"] = matching["id"]
                        anchor["stale"] = False
                    else:
                        anchor["stale"] = True
                    self.repo.save("annotation", annotation, conn=conn)
            current["snapshot"] = snapshot | {"annotations": digest(json.dumps(annotations, ensure_ascii=False, sort_keys=True))}
            self.save_analysis(prepared, current, conn)


def mount(app: FastAPI, context):
    profiles = context.profiles

    @app.get("/api/profiles/roster")
    @context.cache.cached
    def roster(line: Line, week: str):
        with context.store.lock:
            return profiles.roster(line, validate_week(week))

    @app.get("/api/profiles")
    def profiles_by_ids(ids: str, week: str | None = None):
        week = validate_week(week) if week is not None else None
        with context.store.lock:
            return [profiles.get(key, week) for key in ids.split(",") if key]

    @app.get("/api/tags")
    def tags(line: Line | None = None):
        with context.store.lock:
            profiles.engine.refresh()
            ids = profiles.engine.frame.loc[profiles.engine.frame.line == line, "enterprise_id"].unique() if line else profiles.engine.enterprises
            records = {item["id"]: item for item in profiles.repo.find("profile")}
            counts = Counter((tag["dimension"], tag["value"]) for key in ids for tag in profiles.profile_tags(records.get(key) or {"tags": []}, profiles.facts(key)["all"]))
            return [{"dimension": dimension, "values": [{"value": value, "count": counts[dimension, value]} for value in values]} for dimension, values in OPTIONS.items()]

    @app.get("/api/profiles/{key}/versions")
    def versions(key: str):
        context.store.enterprise(key)
        items = profiles.repo.find("profile_version", enterprise=key)
        record = profiles.record(key)
        if record["version"]:
            items.append({"version": record["version"], "generatedAt": record["generatedAt"], "headline": record["headline"]["text"] if record["headline"] else None, "change": record["change"]})
        return [{field: item[field] for field in ("version", "generatedAt", "headline", "change")} for item in sorted(items, key=lambda item: item["version"], reverse=True)]

    @app.post("/api/profiles/{key}/refresh")
    def refresh(key: str):
        with context.store.lock:
            return profiles.refresh(key)

    @app.put("/api/profiles/{key}/tags")
    def set_tag(key: str, body: TagInput):
        with context.store.lock:
            context.store.enterprise(key)
            if body.value is not None and body.value not in OPTIONS[body.dimension]:
                raise ApiProblem(422, "invalid_tag", "标签不在固定选项内")
            record = profiles.record(key)
            record["tags"] = [tag for tag in record["tags"] if tag["dimension"] != body.dimension]
            if body.value is not None:
                record["tags"].append({"dimension": body.dimension, "value": body.value, "source": "manual"})
            record["manualTags"] = sorted(set(record.get("manualTags", [])) | {body.dimension})
            profiles.repo.save("profile", record, enterprise=key)
            return profiles.get(key)

    @app.put("/api/profiles/{key}/headline")
    def set_headline(key: str, body: Text):
        with context.store.lock:
            context.store.enterprise(key)
            if len(body.text) > 30:
                raise ApiProblem(422, "invalid_headline", "一句话不能超过30字")
            record = profiles.record(key)
            record["headline"] = {"text": body.text, "source": "manual", "updatedAt": now()}
            profiles.repo.save("profile", record, enterprise=key)
            return profiles.get(key)

    @app.get("/api/profiles/{key}")
    def get_profile(key: str, week: str | None = None):
        with context.store.lock:
            return profiles.get(key, week)

    @app.get("/api/annotations")
    @context.cache.cached
    def get_annotations(enterprise: str | None = None, from_: str | None = Query(None, alias="from"), to: str | None = None, resolved: bool | None = None):
        return profiles.annotations(enterprise, from_, to, resolved)

    @app.post("/api/annotations")
    def create_annotation(body: AnnotationInput):
        with context.store.lock:
            return profiles.add_annotation(body.enterprise, body.text, body.kind, body.anchor.model_dump() if body.anchor else None)

    @app.post("/api/annotations/{key}/entries")
    def add_entry(key: str, body: Text):
        with context.store.lock:
            item = profiles.repo.get("annotation", key)
            stamp = now()
            item["entries"].append({"id": uuid4().hex, "text": body.text, "createdAt": stamp, "editedAt": None})
            item["updatedAt"] = stamp
            profiles.repo.save("annotation", item)
            return item

    @app.patch("/api/annotations/{key}")
    def edit_annotation(key: str, body: AnnotationPatch):
        with context.store.lock:
            item = profiles.repo.get("annotation", key)
            changes = body.model_dump(exclude_unset=True)
            if "resolved" in changes and changes["resolved"] is None:
                raise ApiProblem(422, "invalid_annotation", "处理状态不能为空")
            item.update(changes, updatedAt=now())
            profiles.repo.save("annotation", item)
            return item

    @app.patch("/api/annotations/{key}/entries/{entry_id}")
    def edit_entry(key: str, entry_id: str, body: Text):
        with context.store.lock:
            item = profiles.repo.get("annotation", key)
            entry = next((entry for entry in item["entries"] if entry["id"] == entry_id), None)
            if entry is None:
                raise ApiProblem(404, "not_found", "批注内容不存在")
            entry.update(text=body.text, editedAt=now())
            item["updatedAt"] = entry["editedAt"]
            profiles.repo.save("annotation", item)
            return item

    @app.delete("/api/annotations/{key}")
    def delete_annotation(key: str):
        with context.store.lock, context.store.connection() as conn:
            profiles.repo.get("annotation", key)
            profiles.repo.delete("annotation", key, conn=conn)
            if key.startswith("note-"):
                conn.execute("DELETE FROM notes WHERE id=?", (key[5:],))

    @app.delete("/api/annotations/{key}/entries/{entry_id}")
    def delete_entry(key: str, entry_id: str):
        with context.store.lock:
            item = profiles.repo.get("annotation", key)
            if not any(entry["id"] == entry_id for entry in item["entries"]):
                raise ApiProblem(404, "not_found", "批注内容不存在")
            item["entries"] = [entry for entry in item["entries"] if entry["id"] != entry_id]
            item["updatedAt"] = now()
            profiles.repo.save("annotation", item)
            return item
