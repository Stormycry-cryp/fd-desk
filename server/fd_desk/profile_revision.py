import re
from dataclasses import dataclass
from pathlib import Path

from .batch_runner import model_identity
from .core import ROOT, ApiProblem, digest, dump
from .profile_image_observations import prepare_observations
from .profile_signals import INSIGHT_KEYS, profile_facts_for_review, profile_signals

PROFILE_BASIS_VERSION = 1
TAG_INSIGHTS = {"category": "business", "role": "business", "purpose": "usage", "skill": "skill"}
NUMBER = re.compile(r"\d+(?:\.\d+)?%?")
MEASURE = re.compile(r"[零〇一二两三四五六七八九十百千万亿]+\s*(组|次|条|张|成|倍|点|周|天|日|月|年|家|个|套|类|分钟|小时)")
QUANTITY = re.compile(f"{NUMBER.pattern}|{MEASURE.pattern}")


@dataclass
class ProfileRevision:
    inputs: dict
    image_paths: tuple[Path, ...]
    review_keys: tuple[str, ...]
    refresh_overview: bool
    preserved: list
    basis: dict
    observation_keys: dict

    @property
    def requires_model(self):
        return bool(self.review_keys or self.refresh_overview or self.observation_keys)


def profile_model_key(directory):
    instructions = [(ROOT / "server/fd_desk/prompts" / file).read_text()
                    for file in ("profile.md", "profile_revision.md")]
    return digest(dump([PROFILE_BASIS_VERSION, model_identity(directory), instructions]))


def statistic(key):
    return ".totals." in key or ".account." in key


def figure_units(key):
    field = key.rsplit(".", 1)[-1].lower()
    if "rate" in field:
        return {"成", "倍"}
    if "week" in field or field in ("daysleft", "takenat", "firstseenat", "lastactiveat"):
        return {"周", "天", "日", "月", "年", "分钟", "小时"}
    if field.endswith("tasks"):
        return {"组", "次", "条", "张", "倍", "个", "套", "类"}
    return {"点", "倍"}


def overview_changed(text, previous, figures):
    numbers = set(NUMBER.findall(text))
    units = set(MEASURE.findall(text))
    if not (numbers or units):
        return False
    return any(
        numbers.intersection(NUMBER.findall(value or "")) or units.intersection(figure_units(key))
        for key, value in previous.items()
        if figures.get(key) != value
    )


def preserve_insight(insight, keys, catalog, previous_sources, sources):
    if not keys or len(keys) != len(insight["evidence"]):
        return None
    evidence = []
    for key, old in zip(keys, insight["evidence"], strict=True):
        current = catalog.get(key)
        if current is None or current["label"] != old["label"] or current["target"] != old["target"]:
            return None
        if statistic(key):
            if current["value"] is None or (current["value"] != old["value"] and QUANTITY.search(insight["text"])):
                return None
        elif current != old or not previous_sources.get(key) or previous_sources[key] != sources.get(key):
            return None
        evidence.append(current)
    return {**insight, "evidence": evidence}


def requires_review(model_key, record, inputs, sources, snapshot, settings):
    prior = record.get("_analysisBasis") or {}
    if (prior.get("format") != PROFILE_BASIS_VERSION or prior.get("model") != model_key
            or prior.get("profileVersion") != record["version"]):
        return True
    if prior.get("signals") != profile_signals(inputs, snapshot, settings):
        return True
    catalog = inputs["evidenceCatalog"]
    evidence_ids = prior.get("evidenceIds", {})
    for insight in record["insights"]:
        if preserve_insight(insight, evidence_ids.get(insight["id"]), catalog,
                            prior.get("sources", {}), sources) is None:
            return True
    figures = {key: value["value"] for key, value in catalog.items() if statistic(key)}
    headline = record["headline"]
    written_headline = headline["text"] if headline and headline["source"] != "manual" else ""
    return overview_changed(written_headline + " " + (record["change"] or ""),
                            prior.get("figures", {}), figures)


def prepare_revision(model_key, record, inputs, image_paths, sources, snapshot, settings, *, force_review=False):
    previous = record.get("_analysisBasis") or {}
    if previous.get("format") != PROFILE_BASIS_VERSION or previous.get("model") != model_key:
        previous = {}
    observations = previous.get("observations", [])
    recheck = [image["row_key"] for image in inputs["images"]] if force_review else ()
    payload, attached, missing, selection = prepare_observations(inputs, image_paths, observations, model_key, recheck=recheck)
    comparing = {(image["type"], image["prompt"]) for image in payload["images"]}
    recheck = [image["row_key"] for image in payload["observedImages"]
               if (image["type"], image["prompt"]) in comparing]
    if recheck:
        payload, attached, missing, selection = prepare_observations(
            inputs, image_paths, observations, model_key, recheck=recheck,
        )
    signals = profile_signals(inputs, snapshot, settings)
    selection = sorted(set(selection))
    catalog = inputs["evidenceCatalog"]
    figures = {key: value["value"] for key, value in catalog.items() if statistic(key)}
    # 手动生成了新档案时仍可复用同一模型的图片观察，判断按新档案重新核验。
    prior = previous if previous.get("profileVersion") == record["version"] else {}
    old_signals = prior.get("signals", {})
    review = {key for key in INSIGHT_KEYS if old_signals.get(key) != signals[key]}
    if force_review:
        review.update(INSIGHT_KEYS)
    if selection != prior.get("images") or missing:
        review.update(INSIGHT_KEYS)
    retained = []
    evidence_ids = prior.get("evidenceIds", {})
    for insight in record["insights"]:
        if insight["key"] in review:
            continue
        current = preserve_insight(insight, evidence_ids.get(insight["id"]), catalog,
                                   prior.get("sources", {}), sources)
        if current is None:
            review.add(insight["key"])
        else:
            retained.append(current)
    retained = [insight for insight in retained if insight["key"] not in review]
    keys = tuple(key for key in INSIGHT_KEYS if key in review)
    headline = record["headline"]
    written_headline = headline["text"] if headline and headline["source"] != "manual" else ""
    overview = bool(keys) or overview_changed(written_headline + " " + (record["change"] or ""),
                                               prior.get("figures", {}), figures)
    basis = {"format": PROFILE_BASIS_VERSION, "model": model_key, "signals": signals,
             "images": selection, "observations": observations, "figures": figures,
             "evidenceIds": {insight["id"]: evidence_ids[insight["id"]] for insight in retained},
             "sources": sources}
    payload["reviewKeys"] = list(keys)
    payload["refreshOverview"] = overview
    payload["facts"] = profile_facts_for_review(inputs["facts"], keys)
    payload["previous"] = {
        **inputs["previous"],
        "insights": [{key: insight[key] for key in ("key", "text", "confidence")}
                     for insight in inputs["previous"]["insights"]],
    }
    if not review:
        payload["prompts"] = []
        payload["observedImages"] = []
    return ProfileRevision(payload, attached, keys, overview, retained, basis, missing)


def check_review_scope(revision, result):
    if any(insight.key not in revision.review_keys for insight in result.insights):
        raise ApiProblem(422, "profile_review_scope", "模型返回了本次范围之外的判断")
    if any(value is not None and TAG_INSIGHTS[dimension] not in revision.review_keys
           for dimension, value in result.tags.model_dump().items()):
        raise ApiProblem(422, "profile_review_scope", "模型返回了本次范围之外的标签")
