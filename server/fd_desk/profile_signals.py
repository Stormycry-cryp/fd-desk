import hashlib
import json
from itertools import pairwise

INSIGHT_KEYS = ("business", "usage", "workflow", "skill", "pain", "opportunity")

FACT_FIELDS = {
    "business": ("scenes", "intents"),
    "usage": ("scenes", "intents", "models", "inputs", "quality", "account"),
    "workflow": ("scenes", "intents", "models", "hours", "primeHours", "weekendShare", "quality", "members"),
    "skill": ("scenes", "intents", "models", "inputs", "quality", "members"),
    "pain": ("scenes", "intents", "models", "inputs", "quality", "members", "account"),
    "opportunity": ("scenes", "intents", "models", "inputs", "quality", "members", "account"),
}

ANNOTATION_FIELDS = {
    "facts.core": INSIGHT_KEYS,
    "facts.daily": ("usage", "workflow", "pain", "opportunity"),
    "facts.hours": ("workflow",),
    "facts.scenes": ("business", "usage", "workflow", "skill", "pain", "opportunity"),
    "facts.intents": ("business", "usage", "workflow", "skill", "pain", "opportunity"),
    "facts.models": ("usage", "workflow", "skill", "pain", "opportunity"),
    "facts.quality": ("usage", "workflow", "skill", "pain", "opportunity"),
    "facts.members": ("workflow", "skill", "pain", "opportunity"),
}


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_encoded(value).encode("utf-8")).hexdigest()


def _ranked(rows, fields, weight="tasks"):
    return [
        [row[field] for field in fields]
        for row in sorted(rows, key=lambda item: (-item[weight], _encoded([item[field] for field in fields])))
        if row[weight] > 0
    ]


def _rate_signal(value, thresholds):
    if value is None:
        return None
    return {"zero": value == 0, "complete": value == 1, "below": [value < threshold for threshold in thresholds]}


def _share_signal(value):
    if value is None:
        return None
    return _ranked(
        [{"key": "selected", "share": value}, {"key": "remaining", "share": 1 - value}],
        ("key",),
        weight="share",
    )


def _direction(previous, current):
    return "increase" if current > previous else "decrease" if current < previous else "stable"


def _volume_signal(weeks):
    weeks = ([0] * 5 + list(weeks))[-5:]
    baseline = sum(weeks[:4]) / 4
    if not baseline:
        direction = "increase" if weeks[-1] else "stable"
    elif abs(weeks[-1] - baseline) / baseline > 0.5:
        direction = "increase" if weeks[-1] > baseline else "decrease"
    else:
        direction = "stable"
    return {
        "direction": direction,
        "comparison": _direction(weeks[-2], weeks[-1]),
        "resumed": bool(weeks[-1] and not weeks[-2] and not weeks[-3]),
    }


def _account_signal(account):
    if account is None:
        return None
    balances = [item["remaining"] for item in account["trend"]]
    changes = [_direction(previous, current) for previous, current in pairwise(balances)]
    changes = [change for change in changes if change != "stable"]
    return {"direction": changes[-1] if changes else "stable", "positiveRecords": changes.count("increase")}


def _annotation_keys(annotation):
    block = (annotation.get("anchor") or {}).get("block") or ""
    parts = block.split(".")
    if len(parts) >= 2 and parts[0] == "insight" and parts[1] in INSIGHT_KEYS:
        return (parts[1],)
    return ANNOTATION_FIELDS.get(block, INSIGHT_KEYS)


def _annotation_signal(annotation):
    anchor = annotation.get("anchor") or {}
    block = anchor.get("block") or ""
    parts = block.split(".")
    if len(parts) >= 2 and parts[0] == "insight" and parts[1] in INSIGHT_KEYS:
        block = ".".join(parts[:2])
    return {
        "block": block,
        "quote": anchor.get("quote"),
        "kind": annotation.get("kind"),
        "resolved": annotation.get("resolved", False),
        "entries": [entry["text"] for entry in annotation["entries"]],
    }


def _weekly_risk(row, scope, settings):
    tasks = row["tasks"]
    if not tasks:
        return None
    rate = row["downloadRate"]
    unreliable = settings["pools"]["unreliable"]
    reliable = not (tasks >= unreliable["minTasks"] and rate < unreliable["downloadRate"])
    stuck = settings["alerts"]["stuck"]
    waste = settings["alerts"]["waste"]
    return {
        "reliable": reliable,
        "stuckByRate": scope == "inspiration" and tasks >= stuck["minTasks"] and reliable and rate < stuck["downloadRate"],
        "waste": scope == "video" and reliable and row["points"] >= waste["minPoints"] and rate < waste["downloadRate"],
    }


def _scope_signals(facts, settings):
    download_thresholds = sorted({
        settings["alerts"]["stuck"]["downloadRate"],
        settings["alerts"]["waste"]["downloadRate"],
        settings["pools"]["help"]["downloadRate"],
        settings["pools"]["unreliable"]["downloadRate"],
    })
    stuck_thresholds = sorted({settings["alerts"]["stuck"]["stuckShare"], settings["pools"]["help"]["stuckShare"]})
    quality = facts["quality"]
    totals = facts["totals"]
    weekly = facts["weekly"]
    previous_weeks = weekly[-6:-1]
    comparable = [row["downloadRate"] for row in weekly[:-1] if row["complete"] and row["downloadRate"] is not None]
    download_direction = _direction(comparable[-2], comparable[-1]) if len(comparable) >= 2 else None
    failure_minimum = settings["alerts"]["failures"]["minCount"]
    inputs = facts["inputs"]
    usage = {
        "scenes": _ranked(facts["scenes"], ("line", "scene")),
        "recentScenes": _ranked(facts["scenes"], ("line", "scene"), weight="recentShare"),
        "intents": _ranked(facts["intents"], ("key",)),
        "models": _ranked(facts["models"], ("model",)),
        "recentActivity": bool(totals["recentTasks"]),
        "downloadDirection": download_direction,
        "imageCounts": _ranked(inputs["imageCounts"], ("count",), weight="share"),
        "ratios": _ranked(inputs["ratios"], ("key",), weight="share"),
        "resolutions": _ranked(inputs["resolutions"], ("key",), weight="share"),
        "batch": _share_signal(quality["batchShare"]),
    }
    risk = {
        "download": _rate_signal(totals["downloadRate"], download_thresholds),
        "recentDownload": _rate_signal(totals["recentDownloadRate"], download_thresholds),
        "intents": sorted(
            ((row["key"], _rate_signal(row["downloadRate"], download_thresholds)) for row in facts["intents"]),
            key=lambda row: row[0],
        ),
        "models": sorted(
            ((row["model"], _rate_signal(row["downloadRate"], download_thresholds)) for row in facts["models"]),
            key=lambda row: row[0],
        ),
        "members": sorted(
            ((row["id"], _rate_signal(row["downloadRate"], download_thresholds)) for row in facts["members"]),
            key=lambda row: row[0],
        ),
        "stuck": _rate_signal(quality["stuckShare"], stuck_thresholds),
        "unresolvedChains": bool(quality["unresolvedChains"]),
        "failures": sorted((row["category"], row["count"] >= failure_minimum) for row in quality["failures"]),
        "weekly": [_weekly_risk(row, facts["scope"], settings) for row in weekly[-6:]],
    }
    activity = {
        "volume": _volume_signal(row["tasks"] for row in previous_weeks),
        "coverage": [[row["complete"], row["level"], bool(row["tasks"])] for row in weekly[-6:]],
        "rhythm": facts["rhythm"],
    }
    members = _ranked(facts["members"], ("id", "name", "phone"))
    return {
        "business": {"scenes": usage["scenes"], "recentScenes": usage["recentScenes"], "intents": usage["intents"]},
        "usage": usage,
        "workflow": {
            "usage": usage,
            "activity": activity,
            "members": members,
            "primeHours": facts["primeHours"],
            "weekend": _share_signal(facts["weekendShare"]),
        },
        "skill": {"usage": usage, "risk": risk, "members": members, "promptLengthMedian": inputs["promptLengthMedian"]},
        "pain": {"usage": usage, "risk": risk, "activity": activity, "members": members},
        "opportunity": {"usage": usage, "risk": risk, "activity": activity, "members": members},
    }


def profile_signals(inputs, snapshot, settings):
    annotations = {key: [] for key in INSIGHT_KEYS}
    for annotation in inputs["annotations"]:
        signal = _annotation_signal(annotation)
        for key in _annotation_keys(annotation):
            annotations[key].append(signal)
    for values in annotations.values():
        values.sort(key=_encoded)

    prompts = [
        {"text": item["text"], "repeated": item["count"] > 1}
        for item in sorted(inputs["prompts"], key=lambda item: (-item["count"], item["text"]))
    ]
    records = sorted(
        ({"row_key": item["row_key"], "prompt": item["prompt"], "annotations": item["annotations"]}
         for item in inputs["annotatedRecords"]),
        key=_encoded,
    )
    scopes = {
        scope: _scope_signals(facts, settings) if facts else None
        for scope, facts in inputs["facts"].items()
    }
    recent_types = snapshot["types"]
    recent_total = snapshot["weeks"][-1] if snapshot["weeks"] else 0
    recent = {
        "types": [name for name, count in sorted(recent_types.items(), key=lambda item: (-item[1], item[0])) if count],
        "newTypes": sorted(
            name for name, count in recent_types.items()
            if recent_total and count / recent_total > 0.2 and name not in snapshot["previousTypes"]
        ),
        "model": snapshot["model"],
        "previousModel": snapshot["previousModel"],
        "volume": _volume_signal(snapshot["weeks"]),
    }
    result = {}
    for key in INSIGHT_KEYS:
        signal = {
            "version": 1,
            "enterprise": inputs["enterprise"],
            "annotations": annotations[key],
            "prompts": prompts,
            "annotatedRecords": records,
            "scopes": {scope: value[key] if value else None for scope, value in scopes.items()},
        }
        if key != "business":
            signal["recent"] = recent
        if key in ("usage", "pain", "opportunity"):
            account = inputs["facts"]["all"].get("account") if inputs["facts"]["all"] else None
            signal["account"] = {
                "available": snapshot["account"] is not None,
                "low": snapshot["accountLow"],
                "activity": _account_signal(account),
            }
        result[key] = _digest(signal)
    return result


def profile_facts_for_review(facts, review_keys):
    keys = set(review_keys)
    unknown = keys.difference(INSIGHT_KEYS)
    if unknown:
        raise ValueError(f"未知的档案判断项: {sorted(unknown)}")
    if keys == set(INSIGHT_KEYS):
        return facts
    fields = {field for key in keys for field in FACT_FIELDS[key]}
    result = {}
    for scope, value in facts.items():
        if value is None:
            result[scope] = None
            continue
        projected = {key: value[key] for key in ("scope", "totals", "rhythm")}
        weekly = value["weekly"]
        comparable = [index for index, row in enumerate(weekly[:-1]) if row["complete"] and row["downloadRate"] is not None]
        included = set(range(max(0, len(weekly) - 6), len(weekly))) | set(comparable[-2:])
        projected["weekly"] = [row for index, row in enumerate(weekly) if index in included]
        projected.update({field: value[field] for field in fields if field != "account"})
        if "account" in fields and "account" in value:
            projected["account"] = value["account"]
        result[scope] = projected
    return result
