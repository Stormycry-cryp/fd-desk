import json
from datetime import date, timedelta
from hashlib import sha256

import orjson
import pandas as pd

from .core import ratio, shift_week


class MovementFacts:
    def __init__(self, engine):
        self.engine = engine
        self.revision = None
        self.cache = {}
        self.inputs = {}
        self.input_fingerprints = {}

    @staticmethod
    def fingerprint(inputs):
        facts = {key: inputs[key] for key in ("comparableWeekdays", "history", "daily")}
        facts["unresolvedChains"] = sorted(inputs["unresolvedChains"], key=lambda item: item["id"])
        facts["evidenceCatalog"] = {key: value for key, value in inputs["evidenceCatalog"].items()
                                    if key.startswith(("current.", "previous."))}
        return sha256(orjson.dumps(facts, option=orjson.OPT_SORT_KEYS)).hexdigest()

    def original_input(self, key):
        if key not in self.inputs:
            root = (self.engine.store.directory / "analysis").resolve()
            path = (root / key / "input.json").resolve()
            if not path.is_relative_to(root):
                raise ValueError("变动分析输入目录无效")
            if not path.is_file():
                return None
            self.inputs[key] = json.loads(path.read_text())
            self.input_fingerprints[key] = self.fingerprint(self.inputs[key])
        return self.inputs[key]

    def current(self, item):
        saved = item.get("_sourceFingerprint")
        if saved is None:
            original = self.original_input(item["id"])
            if original is None:
                return False
            saved = self.input_fingerprints[item["id"]]
        _, current = self.snapshot(item["enterprise"]["id"], item["line"], item["week"])
        return saved == current

    def snapshot(self, enterprise, line, week):
        engine = self.engine
        engine.refresh()
        if self.revision != engine.facts_version:
            self.cache.clear()
            self.revision = engine.facts_version
        key = (enterprise, line, week)
        if key in self.cache:
            return self.cache[key]
        current, previous, days = engine.comparable(line, week, enterprise)
        value = lambda group: int(group.points.sum()) if line == "video" else len(group)
        catalog = {}

        def evidence(key, label, amount, section, task=None):
            target = {"page": "enterprise", "enterprise": enterprise, "line": line, "week": week,
                      "tab": "data", "section": section}
            if task:
                target.update(tab="tasks", task=task)
            catalog[key] = {"label": label, "value": str(amount), "target": target}

        for label, part in (("current", current), ("previous", previous)):
            evidence(f"{label}.tasks", "本周任务数" if label == "current" else "上周同星期任务数", len(part), "facts.weekly")
            evidence(f"{label}.points", "本周耗点" if label == "current" else "上周同星期耗点", int(part.points.sum()), "facts.weekly")
            evidence(f"{label}.days", "本周使用天数" if label == "current" else "上周同星期使用天数", int(part.day.nunique()), "facts.weekly")
            evidence(f"{label}.failed", "本周失败次数" if label == "current" else "上周同星期失败次数", int(part.failed.sum()), "facts.quality")
            evidence(f"{label}.downloadRate", "本周下载率" if label == "current" else "上周同星期下载率",
                     f"{ratio(int(part.downloaded.sum()), len(part)):.1%}", "facts.quality")
            for dimension, section in (("intent" if line == "inspiration" else "mode", "facts.intents"),
                                       ("model", "facts.models"), ("user_id", "facts.weekly")):
                for name, group in part.groupby(dimension):
                    evidence(f"{label}.{dimension}.{name}", f"{label} {dimension} {name}", value(group),
                             section, str(group.iloc[-1].row_key))
        history = []
        for offset in range(-7, 1):
            history_week = shift_week(week, offset)
            point = engine.week_stats.get((line, history_week, enterprise), {})
            tasks = point.get("tasks", 0)
            history.append({"week": history_week, "tasks": tasks, "points": point.get("points", 0),
                            "downloadRate": ratio(point.get("downloads", 0), tasks), "days": point.get("activeDays", 0)})
        start = date.fromisoformat(week) - timedelta(days=7)
        pair = pd.concat([engine.group(line, shift_week(week, -1), enterprise), engine.group(line, week, enterprise)])
        counts = {day: {"tasks": len(part), "points": int(part.points.sum()), "enterprises": 1,
                        "downloadRate": ratio(int(part.downloaded.sum()), len(part))} for day, part in pair.groupby("day")}
        covered = {row["day"] for row in engine.coverage_rows if row["line"] == line}
        daily = []
        for offset in range(14):
            day = (start + timedelta(days=offset)).isoformat()
            daily.append({"date": day, "covered": day in covered,
                          **counts.get(day, {"tasks": 0, "points": 0, "enterprises": 0, "downloadRate": None})})
        chains = []
        for chain_id in pair.chain_id.dropna().unique():
            indices = engine.chains[chain_id]
            if len(indices) < 3:
                continue
            part = engine.frame.loc[indices]
            if part.iloc[-1].week in (week, shift_week(week, -1)) and not part.downloaded.any():
                chains.append({"id": chain_id, "tasks": [str(row) for row in part.row_key], "length": len(part)})
        inputs = {"comparableWeekdays": days, "history": history, "daily": daily,
                  "unresolvedChains": chains, "evidenceCatalog": catalog}
        self.cache[key] = (inputs, self.fingerprint(inputs))
        return self.cache[key]
