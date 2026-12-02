import json
from datetime import datetime, timedelta

from .core import ZONE, ApiProblem

RETRYABLE_ANALYSES = {"profile", "movement"}
WAIT_KEY = "analysis_model_wait_until"


def gateway_wait(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (WAIT_KEY,)).fetchone()
    return row[0] if row else None


def extend_gateway_wait(conn, retry_at):
    conn.execute("""INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    WHERE metadata.value < excluded.value""", (WAIT_KEY, retry_at))
    return gateway_wait(conn)


def next_retry(error, attempt):
    instant = datetime.now(ZONE)
    retry_at = error.payload.get("retryAt")
    if retry_at:
        requested = datetime.fromisoformat(retry_at).astimezone(ZONE)
        if requested > instant:
            if requested.microsecond:
                requested += timedelta(seconds=1)
            return requested.isoformat(timespec="seconds")
    # 网关省略重试时间时，随连续限流次数延长等待，避免立即再发请求。
    return (instant + timedelta(seconds=30 * attempt)).isoformat(timespec="seconds")


def recorded_rejection(directory):
    path = directory / "status.json"
    if not path.is_file() or (directory / "answer.json").is_file():
        return None
    status = json.loads(path.read_text())
    code = status.get("errorCode")
    if code == "model_rate_limit":
        return ApiProblem(429, code, "模型网关正在限流", **status.get("rateLimit", {}))
    if code == "model_quota_exceeded":
        return ApiProblem(429, code, "模型网关额度已耗尽")
    return None
