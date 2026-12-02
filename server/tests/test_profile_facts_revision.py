import os
import sqlite3
from multiprocessing import get_context
from pathlib import Path
from types import SimpleNamespace

import pytest

from fd_desk.core import ROOT
from fd_desk.engine import Engine
from fd_desk.jobs import Jobs
from fd_desk.profile_facts import calculate
from fd_desk.profiles import Profiles
from fd_desk.rework_store import Repo
from fd_desk.store import Store


def _update_in_process(directory, row_key, count):
    store = Store(directory)
    try:
        for _ in range(count):
            with store.connection() as conn:
                conn.execute("UPDATE tasks SET file_order=file_order+1 WHERE row_key=?", (row_key,))
    finally:
        store.close()


@pytest.fixture
def real_profiles(tmp_path):
    source_path = Path(os.environ.get("FD_PROFILE_REVISION_SOURCE", ROOT / "data/fd-desk.db"))
    if not source_path.is_file():
        pytest.skip("缺少真实数据源")
    store = Store(tmp_path)
    with sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro", uri=True) as source:
        source.execute("PRAGMA temp_store=MEMORY")
        candidates = [row[0] for row in source.execute("""
            SELECT enterprise_id FROM tasks GROUP BY enterprise_id
            HAVING COUNT(*) BETWEEN 50 AND 800 AND SUM(line='inspiration')>=10 AND SUM(line='video')>=2
            ORDER BY COUNT(*), enterprise_id
        """)]
        primary = next(enterprise for enterprise in candidates if all(source.execute("""
            SELECT 1 FROM tasks WHERE enterprise_id=? AND line=? AND user_phone IS NOT NULL
            GROUP BY user_phone HAVING COUNT(*)>=3 LIMIT 1
        """, (enterprise, line)).fetchone() for line in ("inspiration", "video")))
        members = set(source.execute("""SELECT DISTINCT line,user_phone FROM tasks WHERE enterprise_id=?
            AND line IN ('inspiration','video') AND user_phone IS NOT NULL""", (primary,)))
        others = [enterprise for enterprise in candidates if enterprise != primary and not members.intersection(
            source.execute("""SELECT DISTINCT line,user_phone FROM tasks WHERE enterprise_id=?
                AND line IN ('inspiration','video') AND user_phone IS NOT NULL""", (enterprise,)))][:2]
        assert len(others) == 2
        enterprises = [primary, *others]
        with store.connection() as target:
            target.execute("UPDATE settings SET value=? WHERE id=1", source.execute("SELECT value FROM settings WHERE id=1").fetchone())
            for enterprise in enterprises:
                target.execute("""INSERT INTO enterprises(id,name,admin_phone,kind,contract,sales,after_sales,summary,owner_manual)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    source.execute("SELECT id,name,admin_phone,kind,contract,sales,after_sales,summary,owner_manual FROM enterprises WHERE id=?", (enterprise,)).fetchone())
                target.executemany("""INSERT INTO tasks(row_key,enterprise_id,line,week,created_at,file_order,row_no,payload)
                    VALUES (?,?,?,?,?,?,?,?)""", source.execute("""SELECT row_key,enterprise_id,line,week,created_at,file_order,row_no,payload
                    FROM tasks WHERE enterprise_id=?""", (enterprise,)))
            target.executemany("INSERT INTO coverage(line,day,refreshed_at) VALUES (?,?,?)", source.execute("SELECT line,day,refreshed_at FROM coverage"))
    repo = Repo(store)
    jobs = Jobs(repo, store)
    profiles = Profiles(SimpleNamespace(store=store, repo=repo, jobs=jobs, engine=Engine(store)))
    try:
        yield store, profiles, enterprises
    finally:
        jobs.shutdown()
        store.close()


def _assert_full_calculation(store, profiles, enterprise):
    assert profiles.facts(enterprise) == calculate(Engine(store), enterprise)
    assert profiles.snapshot_stats(enterprise) == profiles.calculate_snapshot_stats(enterprise)


def test_real_subset_cache_and_unrelated_enterprise(real_profiles):
    store, profiles, (primary, _, unrelated) = real_profiles
    _assert_full_calculation(store, profiles, primary)
    key = profiles.calculation_key(primary)
    cached = profiles.facts_cache[key]
    snapshot = profiles.snapshot_cache[key]
    before = store.profile_facts_revision(primary)
    global_before = store.revisions()["facts_revision"]
    with store.connection() as conn:
        repeated = list(conn.execute("""SELECT row_key,enterprise_id,line,week,created_at,file_order,row_no,payload
            FROM tasks WHERE enterprise_id=? LIMIT 1""", (primary,)).fetchone())
        repeated[5] += 1
        conn.execute("""INSERT INTO tasks(row_key,enterprise_id,line,week,created_at,file_order,row_no,payload)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(row_key) DO UPDATE SET enterprise_id=excluded.enterprise_id,
            line=excluded.line,week=excluded.week,created_at=excluded.created_at,
            row_no=excluded.row_no,payload=excluded.payload""", repeated)
        row_key = conn.execute("SELECT row_key FROM tasks WHERE enterprise_id=? AND line='inspiration' LIMIT 1", (unrelated,)).fetchone()[0]
        conn.execute("UPDATE tasks SET file_order=file_order+1 WHERE row_key=?", (row_key,))
    assert store.profile_facts_revision(primary) == before
    assert store.revisions()["facts_revision"] > global_before
    _assert_full_calculation(store, profiles, primary)
    assert profiles.facts_cache[key] is cached
    assert profiles.snapshot_cache[key] is snapshot
    profiles.facts_cache.clear()
    profiles.snapshot_cache.clear()
    version = store.observer.execute("PRAGMA data_version").fetchone()[0]
    _assert_full_calculation(store, profiles, primary)
    assert store.observer.execute("PRAGMA data_version").fetchone()[0] == version


@pytest.mark.parametrize("line", ("inspiration", "video"))
def test_real_subset_cross_enterprise_and_transactions(real_profiles, line):
    store, profiles, (primary, second, unrelated) = real_profiles
    with store.connection() as conn:
        phone = conn.execute("""SELECT user_phone FROM tasks WHERE enterprise_id=? AND line=?
            AND user_phone IS NOT NULL GROUP BY user_phone HAVING COUNT(*)>=3 LIMIT 1""", (primary, line)).fetchone()[0]
        keys = [row[0] for row in conn.execute("""SELECT row_key FROM tasks WHERE enterprise_id=?
            AND line=? AND user_phone=? ORDER BY created_at LIMIT 3""", (primary, line, phone))]
        name = conn.execute("SELECT name FROM enterprises WHERE id=?", (second,)).fetchone()[0]
        conn.execute("""UPDATE tasks SET enterprise_id=?,
            payload=json_set(payload,'$.enterprise_id',?,'$.enterprise_name',?) WHERE row_key=?""",
            (second, second, name, keys[0]))
    for enterprise in (primary, second, unrelated):
        _assert_full_calculation(store, profiles, enterprise)
    before = {enterprise: store.profile_facts_revision(enterprise) for enterprise in (primary, second, unrelated)}
    with store.connection() as conn:
        deleted = tuple(conn.execute("""SELECT row_key,enterprise_id,line,week,created_at,file_order,row_no,payload
            FROM tasks WHERE row_key=?""", (keys[1],)).fetchone())
        conn.execute("DELETE FROM tasks WHERE row_key=?", (keys[1],))
    assert store.profile_facts_revision(primary) > before[primary]
    assert store.profile_facts_revision(second) > before[second]
    assert store.profile_facts_revision(unrelated) == before[unrelated]
    for enterprise in (primary, second, unrelated):
        _assert_full_calculation(store, profiles, enterprise)

    before = {enterprise: store.profile_facts_revision(enterprise) for enterprise in (primary, second, unrelated)}
    with store.connection() as conn:
        conn.execute("""INSERT INTO tasks(row_key,enterprise_id,line,week,created_at,file_order,row_no,payload)
            VALUES (?,?,?,?,?,?,?,?)""", deleted)
    assert store.profile_facts_revision(primary) > before[primary]
    assert store.profile_facts_revision(second) > before[second]
    assert store.profile_facts_revision(unrelated) == before[unrelated]
    for enterprise in (primary, second, unrelated):
        _assert_full_calculation(store, profiles, enterprise)

    before = {enterprise: store.profile_facts_revision(enterprise) for enterprise in (primary, second, unrelated)}
    with store.connection() as conn:
        conn.execute("DELETE FROM tasks WHERE row_key=?", (keys[2],))
        conn.rollback()
    assert {enterprise: store.profile_facts_revision(enterprise) for enterprise in before} == before
    with store.connection() as conn:
        assert conn.execute("SELECT 1 FROM tasks WHERE row_key=?", (keys[2],)).fetchone()
        name = conn.execute("SELECT name FROM enterprises WHERE id=?", (unrelated,)).fetchone()[0]
        conn.execute("""INSERT OR REPLACE INTO tasks(row_key,enterprise_id,line,week,created_at,file_order,row_no,payload)
            SELECT row_key,?,line,week,created_at,file_order,row_no,
            json_set(payload,'$.enterprise_id',?,'$.enterprise_name',?) FROM tasks WHERE row_key=?""",
            (unrelated, unrelated, name, keys[2]))
    for enterprise in (primary, second, unrelated):
        assert store.profile_facts_revision(enterprise) > before[enterprise]
        _assert_full_calculation(store, profiles, enterprise)


def test_real_coverage_complete_weeks(real_profiles):
    store, profiles, (primary, _, unrelated) = real_profiles
    _assert_full_calculation(store, profiles, primary)
    with store.connection() as conn:
        rows = conn.execute("""SELECT line,day,refreshed_at FROM coverage
            WHERE line=(SELECT line FROM profile_complete_coverage LIMIT 1)
            AND date(day,'-6 days','weekday 1')=(SELECT week FROM profile_complete_coverage LIMIT 1)
            ORDER BY day LIMIT 2""").fetchall()
        assert len(rows) == 2
        rows = [tuple(row) for row in rows]
    before = store.profile_facts_revision(primary)
    unrelated_before = store.profile_facts_revision(unrelated)
    with store.connection() as conn:
        conn.execute("INSERT OR REPLACE INTO coverage(line,day,refreshed_at) VALUES (?,?,?)", rows[0])
    assert store.profile_facts_revision(primary) == before
    with store.connection() as conn:
        conn.execute("DELETE FROM coverage WHERE line=? AND day=?", rows[0][:2])
    assert store.profile_facts_revision(primary) == before + 1
    assert store.profile_facts_revision(unrelated) == unrelated_before + 1
    _assert_full_calculation(store, profiles, primary)
    with store.connection() as conn:
        conn.execute("DELETE FROM coverage WHERE line=? AND day=?", rows[1][:2])
        conn.execute("INSERT INTO coverage(line,day,refreshed_at) VALUES (?,?,?)", rows[0])
    assert store.profile_facts_revision(primary) == before + 1
    with store.connection() as conn:
        conn.execute("INSERT INTO coverage(line,day,refreshed_at) VALUES (?,?,?)", rows[1])
    assert store.profile_facts_revision(primary) == before + 2
    _assert_full_calculation(store, profiles, primary)


def test_real_account_snapshots_refresh_without_fact_recalculation(real_profiles):
    store, profiles, (primary, _, _) = real_profiles
    source_path = Path(os.environ.get("FD_PROFILE_REVISION_SOURCE", ROOT / "data/fd-desk.db"))
    with sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro", uri=True) as source:
        snapshots = source.execute("""SELECT enterprise_id,taken_at,sales,after_sales,total_points,used_7d,
            used_yesterday,remaining,internal,run_id FROM account_snapshots WHERE enterprise_id=?
            ORDER BY taken_at DESC LIMIT 2""", (primary,)).fetchall()
        if len(snapshots) < 2:
            pytest.skip("真实企业的账户快照不足两次")
        snapshots.reverse()
        runs = [source.execute("""SELECT id,started_at,finished_at,taken_at,state,rows,matched,unmatched,error,
            fingerprint,source FROM account_runs WHERE id=?""", (snapshot[-1],)).fetchone()
            for snapshot in snapshots]
    with store.connection() as conn:
        conn.execute("""INSERT INTO account_runs(id,started_at,finished_at,taken_at,state,rows,matched,unmatched,
            error,fingerprint,source) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", runs[0])
        conn.execute("""INSERT INTO account_snapshots(enterprise_id,taken_at,sales,after_sales,total_points,
            used_7d,used_yesterday,remaining,internal,run_id) VALUES (?,?,?,?,?,?,?,?,?,?)""", snapshots[0])
    previous = profiles.facts(primary)
    key = profiles.calculation_key(primary)
    cached = profiles.facts_cache[key]
    revision = store.profile_facts_revision(primary)
    with store.connection() as conn:
        conn.execute("""INSERT INTO account_runs(id,started_at,finished_at,taken_at,state,rows,matched,unmatched,
            error,fingerprint,source) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", runs[1])
        conn.execute("""INSERT INTO account_snapshots(enterprise_id,taken_at,sales,after_sales,total_points,
            used_7d,used_yesterday,remaining,internal,run_id) VALUES (?,?,?,?,?,?,?,?,?,?)""", snapshots[1])
    current = profiles.facts(primary)
    assert store.profile_facts_revision(primary) == revision
    assert profiles.facts_cache[key] is cached
    assert previous["all"]["account"]["takenAt"] == snapshots[0][1]
    assert current["all"]["account"]["takenAt"] == snapshots[1][1]


def test_real_subset_concurrent_writers(real_profiles):
    store, _, (primary, second, _) = real_profiles
    with store.connection() as conn:
        keys = [conn.execute("SELECT row_key FROM tasks WHERE enterprise_id=? AND line='inspiration' LIMIT 1", (enterprise,)).fetchone()[0]
                for enterprise in (primary, second)]
    before = {enterprise: store.profile_facts_revision(enterprise) for enterprise in (primary, second)}
    context = get_context("spawn")
    processes = [context.Process(target=_update_in_process, args=(store.directory, key, 3)) for key in keys]
    for process in processes:
        process.start()
    for process in processes:
        process.join(30)
        assert process.exitcode == 0
    for enterprise in (primary, second):
        assert store.profile_facts_revision(enterprise) == before[enterprise] + 3


def test_real_subset_legacy_database_migration(real_profiles):
    store, _, (primary, _, _) = real_profiles
    with store.connection() as conn:
        legacy = int(conn.execute("SELECT value FROM metadata WHERE key='facts_revision'").fetchone()[0])
        for name in ("profile_tasks_before_insert", "profile_tasks_insert", "profile_tasks_delete",
                     "profile_tasks_update", "profile_coverage_insert", "profile_coverage_delete",
                     "profile_coverage_update"):
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE profile_facts_revisions")
        conn.execute("DROP TABLE profile_complete_coverage")
        conn.execute("DELETE FROM metadata WHERE key IN ('profile_facts_base_revision','profile_coverage_revision')")
    reopened = Store(store.directory)
    try:
        assert reopened.profile_facts_revision(primary) > legacy
        with reopened.connection() as conn:
            count = conn.execute("SELECT COUNT(*) FROM profile_complete_coverage").fetchone()[0]
            assert count > 0
    finally:
        reopened.close()
