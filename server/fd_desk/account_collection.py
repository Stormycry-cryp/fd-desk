import fcntl
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from .accounts import ACCOUNT_URL, Accounts, AccountSnapshot
from .collector_browser import CollectorBrowser, atomic_json
from .collector_review import review_collection
from .core import ROOT, ZONE, ApiProblem, now
from .ingest import fingerprint
from .model_capacity import process_start


class CollectionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: str
    outputFile: str | None
    reason: str | None


def read_snapshot(data):
    browser = CollectorBrowser(data, "analytics")
    script = (ROOT / "collector/accounts_dom.js").read_text()
    browser.run(script, action="reload")

    def ready(number=None, prior=None):
        return browser.wait(script, "read", seconds=25, accept=lambda page: page is not None
                            and (number is None or page["number"] == number) and (prior is None or page["rows"] != prior))

    page = ready()
    while not page["previousDisabled"]:
        browser.run(script, action="navigate", number=page["number"], direction="previous")
        page = ready(page["number"] - 1, page["rows"])
    pages = []
    taken = now()
    total = page["total"]
    while True:
        if page["total"] != total or page["number"] != len(pages) + 1:
            raise ApiProblem(422, "account_scope_changed", "采集期间账户数量或页码发生变化")
        rows = [{**row, **{field: float(row[field].replace(",", "")) for field in ("total", "used7d", "usedYesterday", "remaining")},
                 **{field: row[field] or None for field in ("phone", "sales", "afterSales")}} for row in page["rows"]]
        pages.append({"number": page["number"], "total": page["total"], "rows": rows})
        accumulated = sum(len(item["rows"]) for item in pages)
        if page["nextDisabled"]:
            break
        if not rows or accumulated >= total:
            raise ApiProblem(422, "account_pagination", "账户分页与页面总数不一致")
        browser.run(script, action="navigate", number=page["number"], direction="next")
        page = ready(page["number"] + 1, page["rows"])
    return AccountSnapshot.model_validate({"source": ACCOUNT_URL, "takenAt": taken, "expectedTotal": total, "pages": pages})


def review_snapshot(data, directory, snapshot, source):
    review_collection(data, directory, {"type": "账户采集", "source": snapshot.source,
        "snapshotPath": str(source.resolve()), "snapshotSha256": fingerprint(source), "takenAt": snapshot.takenAt.isoformat(),
        "collectionDate": datetime.now(ZONE).date().isoformat(),
        "independentTotal": snapshot.expectedTotal, "pages": [{"number": page.number, "pageTotal": page.total,
        "validatedRows": len(page.rows)} for page in snapshot.pages], "validationPassed": True})


def collect_accounts(store, *, force=False, run_id=None):
    directory = store.directory / "collector/accounts"
    directory.mkdir(parents=True, exist_ok=True)
    accounts = Accounts(store)
    with (directory / "collection.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "already_running"}
        today = datetime.now(ZONE).date().isoformat()
        latest = accounts.status()["lastSuccessAt"]
        if not force and latest and latest[:10] >= today:
            return {"state": "already_done", "takenAt": latest}
        state_path = directory / "active.json"
        previous = json.loads(state_path.read_text()) if state_path.is_file() else None
        if previous:
            with store.connection() as conn:
                existing = conn.execute("SELECT state,started_at FROM account_runs WHERE id=?", (previous["run"],)).fetchone()
            if (not existing or existing["state"] == "done" or existing["started_at"][:10] != today
                    or (run_id and previous["run"] != run_id)):
                previous = None
        run = None
        if previous:
            run = Path(previous["directory"]).resolve()
            if not run.is_relative_to(directory.resolve()):
                raise ApiProblem(422, "invalid_account_run", "账户采集目录超出本项目数据目录")
            process_path = run / "process.json"
            if process_path.is_file():
                process = json.loads(process_path.read_text())
                started = process_start(process["pid"])
                if started and started == process["processStart"]:
                    return {"state": "already_running"}
        key = run_id or (previous["run"] if previous else accounts.begin())
        accounts.resume(key)
        try:
            answer = run / "answer.json" if run else None
            result = CollectionResult.model_validate_json(answer.read_text()) if answer and answer.is_file() else None
            if result is not None and result.state == "done" and result.outputFile:
                source = Path(result.outputFile).resolve()
            else:
                if run is None or not run.name.startswith("program-") or run.parent.name != today:
                    run = directory / today / ("program-" + uuid4().hex)
                    run.mkdir(parents=True)
                    atomic_json(state_path, {"directory": str(run), "run": key, "startedAt": now()})
                source = run / "snapshot.json"
                snapshot = AccountSnapshot.model_validate_json(source.read_text()) if source.is_file() else read_snapshot(store.directory)
                if not source.is_file():
                    atomic_json(source, snapshot.model_dump(mode="json"))
            if not source.is_relative_to(run.resolve()):
                raise ApiProblem(422, "invalid_account_source", "账户采集输出超出本次运行目录")
            snapshot = AccountSnapshot.model_validate_json(source.read_bytes())
            review_snapshot(store.directory, run / "review", snapshot, source)
            result = accounts.ingest(source, key)
            state_path.unlink(missing_ok=True)
            return result
        except Exception as error:
            detail = error.payload if isinstance(error, ApiProblem) else {"code": "accounts_collection_failed", "message": f"账户采集失败：{type(error).__name__}"}
            accounts.failed(key, detail)
            raise
