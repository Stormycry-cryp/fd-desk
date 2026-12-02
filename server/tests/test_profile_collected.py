import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from fd_desk.engine import Engine
from fd_desk.jobs import Jobs
from fd_desk.media import Thumbnails
from fd_desk.model_runner import ModelRunner
from fd_desk.movements import Movements
from fd_desk.profile_image_observations import prepare_observations
from fd_desk.profile_revision import prepare_revision, profile_model_key
from fd_desk.profiles import ProfileOutput, Profiles, read_profile_images
from fd_desk.rework_store import Repo
from fd_desk.store import Store


@pytest.fixture
def archive():
    value = os.environ.get("FD_DESK_PROFILE_ARCHIVE")
    if not value:
        pytest.skip("没有指定真实档案归档目录")
    path = Path(value)
    if not (path / "fd-desk.db").is_file():
        pytest.skip("真实档案归档数据库不存在")
    return path


@pytest.fixture
def profiles(archive, tmp_path):
    store = None
    jobs = None
    try:
        source = (archive / "fd-desk.db").as_uri() + "?mode=ro&immutable=1"
        with sqlite3.connect(source, uri=True) as original, sqlite3.connect(tmp_path / "fd-desk.db") as copied:
            original.backup(copied)
        store = Store(tmp_path)
        repo = Repo(store)
        jobs = Jobs(repo, store)
        context = SimpleNamespace(store=store, repo=repo, jobs=jobs, engine=Engine(store),
                                  media=Thumbnails(tmp_path), model=ModelRunner(store))
        instance = Profiles(context)
        context.movements = Movements(context)
        yield instance
    finally:
        if jobs is not None:
            jobs.shutdown()
        if store is not None:
            store.close()
        shutil.rmtree(tmp_path)


def pending_archived_profile(profiles):
    for enterprise in profiles.collected_targets():
        record = profiles.record(enterprise)
        if record["version"] and not record.get("_analysisBasis") and profiles.is_pending(enterprise, record):
            return enterprise
    pytest.skip("缺少需要复核的旧档案")


def test_old_archive_requires_manual_without_creating_job(profiles):
    enterprise = pending_archived_profile(profiles)
    original = profiles.record(enterprise)
    assert original["version"] and not original.get("_analysisBasis")
    assert profiles.is_pending(enterprise, original)
    assert enterprise in profiles.collected_targets()
    assert profiles.pending(None) == profiles.pending(1000)
    jobs = profiles.repo.find("job")
    assert profiles.refresh_collected(enterprise, "collected-old-profile") == "manual"
    assert profiles.record(enterprise) == original
    assert profiles.repo.find("job") == jobs
    assert profiles.refresh_collected(enterprise, "collected-old-profile") == "manual"
    facts = profiles.facts(enterprise)["all"]
    assert profiles.profile_state(enterprise, profiles.record(enterprise), facts, None,
                                  profiles.store.settings()["pipeline"]) == "stale"


def test_archived_model_runner_result_can_resume(archive, profiles):
    sources = sorted((archive / "analysis").glob("*/input.json"))
    source = next((path.parent for path in sources if (path.parent / "answer.json").is_file()
                   and len(json.loads(path.read_text()).get("images", [])) == 8), None)
    if source is None:
        pytest.skip("真实模型运行目录不存在")
    job_id = source.name
    destination = profiles.store.directory / "analysis" / job_id
    destination.mkdir(parents=True)
    for name in ("input.json", "answer.json"):
        shutil.copy2(source / name, destination / name)
    inputs = json.loads((source / "input.json").read_text())
    expected = ProfileOutput.model_validate_json((source / "answer.json").read_text())
    actual = profiles.context.model.run("profile", inputs, ProfileOutput, job_id)
    assert actual == expected
    assert len(inputs["images"]) == 8


def test_real_cached_image_bytes_and_missing_cache(archive, profiles):
    value = os.environ.get("FD_DESK_REAL_DATA")
    if not value:
        pytest.skip("没有指定真实图片缓存目录")
    media = Thumbnails(Path(value))
    directory = Path(value)
    recent = sorted((directory / "analysis").glob("*/input.json"),
                    key=lambda path: path.stat().st_mtime, reverse=True)[:100]
    original = sqlite3.connect((directory / "fd-desk.db").as_uri() + "?mode=ro&immutable=1", uri=True)
    original.row_factory = sqlite3.Row
    try:
        for source in recent:
            inputs = json.loads(source.read_text())
            if not isinstance(inputs, dict) or not isinstance(inputs.get("images"), list):
                continue
            for image in inputs["images"]:
                if not isinstance(image, dict) or "row_key" not in image or "type" not in image:
                    continue
                row = original.execute("SELECT payload FROM tasks WHERE row_key=?", (image["row_key"],)).fetchone()
                if row is None:
                    continue
                task = json.loads(row[0])
                if not task.get("inputs") or not task.get("outputs"):
                    continue
                sources = [task["inputs"][0], task["outputs"][0]]
                assert read_profile_images(profiles.context.media, sources, sample=False, cached_only=True) is None
                cached = read_profile_images(media, sources, sample=False, cached_only=True)
                if cached is None or cached[0] == cached[1]:
                    continue
                paths = tuple(media.directory / (hashlib.sha256(f"{url}|480".encode()).hexdigest() + ".webp")
                              for url in sources)
                assert cached == [path.read_bytes() for path in paths]
                record = {"row_key": image["row_key"], "type": image["type"],
                          "prompt": task.get("prompt"), "input": str(paths[0]), "output": str(paths[1])}
                actual = {"images": [record], "annotatedRecords": []}
                model = profile_model_key(directory)
                _, _, missing, selection = prepare_observations(actual, paths, [], model)
                reversed_record = {**record, "input": str(paths[1]), "output": str(paths[0])}
                _, _, _, reversed_selection = prepare_observations(
                    {"images": [reversed_record], "annotatedRecords": []}, paths[::-1], [], model,
                )
                assert set(missing) == {image["row_key"]}
                assert selection != reversed_selection
                return
    finally:
        original.close()
    pytest.skip("归档样例的图片未在本地缓存中完整保留")


def test_manual_preparation_with_real_cached_images(profiles):
    value = os.environ.get("FD_DESK_REAL_DATA")
    if not value:
        pytest.skip("没有指定真实图片缓存目录")
    profiles.context.media = Thumbnails(Path(value))
    prepared = profiles.prepare_analysis("manual-profile-preparation", {"enterprise": pending_archived_profile(profiles)},
                                         revision_key=profile_model_key(Path(value)),
                                         cache_only=True, force_review=True)
    if prepared == "manual":
        pytest.skip("手动判断选中的八组图片未在本地缓存中完整保留")
    try:
        assert len(prepared.inputs["images"]) == 8
        assert len(prepared.revision.inputs["images"]) == 8
        assert len(prepared.revision.image_paths) == 16
        assert len(prepared.revision.review_keys) == 6
        assert prepared.revision.basis["imageSelection"] == "full"
    finally:
        profiles.cleanup_analysis(prepared)


def test_archived_eight_image_preparation():
    value = os.environ.get("FD_DESK_REAL_DATA")
    if not value:
        pytest.skip("没有指定真实归档及图片缓存目录")
    directory = Path(value)
    media = Thumbnails(directory)
    recent = sorted((directory / "analysis").glob("*/input.json"),
                    key=lambda path: path.stat().st_mtime, reverse=True)[:200]
    source = sqlite3.connect((directory / "fd-desk.db").as_uri() + "?mode=ro&immutable=1", uri=True)
    source.row_factory = sqlite3.Row
    try:
        settings = json.loads(source.execute("SELECT value FROM settings WHERE id=1").fetchone()[0])
        for path in recent:
            inputs = json.loads(path.read_text())
            images = inputs.get("images") if isinstance(inputs, dict) else None
            enterprise = inputs.get("enterprise") if isinstance(inputs, dict) else None
            if not isinstance(images, list) or len(images) != 8 or not isinstance(enterprise, dict):
                continue
            row = source.execute("SELECT value FROM rework_objects WHERE kind='profile' AND id=?",
                                 (enterprise["id"],)).fetchone()
            if row is None:
                continue
            record = json.loads(row[0])
            if not record.get("snapshot"):
                continue
            paths = []
            entries = []
            for image in images:
                if not isinstance(image, dict) or "row_key" not in image or "type" not in image:
                    break
                row = source.execute("SELECT payload FROM tasks WHERE row_key=?", (image["row_key"],)).fetchone()
                if row is None:
                    break
                task = json.loads(row[0])
                if not task.get("inputs") or not task.get("outputs"):
                    break
                urls = [task["inputs"][0], task["outputs"][0]]
                if read_profile_images(media, urls, sample=False, cached_only=True) is None:
                    break
                pair = [media.directory / (hashlib.sha256(f"{url}|480".encode()).hexdigest() + ".webp")
                        for url in urls]
                paths.extend(pair)
                entries.append({**image, "prompt": str(task.get("prompt")),
                                "input": str(pair[0]), "output": str(pair[1])})
            if len(entries) != 8:
                continue
            inputs["images"] = entries
            inputs["annotatedRecords"] = [{**item, "prompt": str(item["prompt"])}
                                          for item in inputs["annotatedRecords"]]
            revision = prepare_revision(profile_model_key(directory), record, inputs, tuple(paths), {},
                                        record["snapshot"], settings, force_review=True)
            assert len(revision.inputs["images"]) == 8
            assert len(revision.image_paths) == 16
            assert len(revision.observation_keys) == 8
            assert len(revision.review_keys) == 6
            return
    finally:
        source.close()
    pytest.skip("未找到八组图片均保留在缓存中的真实归档")
