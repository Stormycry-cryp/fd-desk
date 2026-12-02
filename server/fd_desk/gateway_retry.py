import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

from .core import ApiProblem

HTTP_429 = re.compile(
    r"^(?:Reconnecting\.\.\. \d+/\d+ \()?"
    r"(?:exceeded retry limit, last status:\s*429|unexpected status(?: code)?\s*429|HTTP\s+429)"
    r"(?=\s|:|,|\)|$)",
    re.IGNORECASE,
)
RATE_CODES = {"rate_limit_exceeded", "rate_limit_error", "turn_rate_limit_exceeded", "slow_down"}
QUOTA_CODES = {
    "insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded", "organization_usage_limit_exceeded",
}
QUOTA_MESSAGES = (
    "quota exceeded. check your plan and billing details.",
    "your workspace is out of credits.",
    "you hit your spend cap set in your workspace.",
    "you hit your spend cap set by the owner of your workspace.",
)


@dataclass(frozen=True)
class GatewayFailure:
    code: str
    retry_at: str | None = None

    def rate_limit(self):
        return {"retryAt": self.retry_at} if self.retry_at is not None else {}

    def status(self):
        if self.code == "model_rate_limit":
            return {"errorCode": self.code, "rateLimit": self.rate_limit()}
        if self.code == "model_quota_exceeded":
            return {"errorCode": self.code}
        raise ValueError("网关错误类型无效")

    def problem(self):
        if self.code == "model_rate_limit":
            return ApiProblem(429, self.code, "网关限制了模型请求，请稍后继续任务", **self.rate_limit())
        if self.code == "model_quota_exceeded":
            return ApiProblem(429, self.code, "模型额度或费用上限已耗尽，请检查网关账户")
        raise ValueError("网关错误类型无效")


def retry_after(headers, received_at):
    if not isinstance(headers, dict):
        return None
    values = [value for key, value in headers.items()
              if isinstance(key, str) and key.lower() == "retry-after"]
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    value = values[0].strip()
    try:
        if re.fullmatch(r"[0-9]{1,10}", value):
            result = received_at + timedelta(seconds=int(value))
        else:
            result = parsedate_to_datetime(value)
            if result.tzinfo is None:
                return None
        return result.astimezone(UTC).isoformat()
    except (OverflowError, TypeError, ValueError):
        return None


def diagnose_event(event, received_at=None):
    kind = event.get("type")
    if kind == "turn.failed":
        detail = event.get("error")
    elif kind == "error":
        detail = event
    elif kind in ("item.started", "item.updated", "item.completed"):
        detail = event.get("item")
        if not isinstance(detail, dict) or detail.get("type") != "error":
            return None
    else:
        return None
    if not isinstance(detail, dict):
        return None

    message = detail.get("message")
    message = message.strip() if isinstance(message, str) else ""
    code = detail.get("code")
    code = code.lower() if isinstance(code, str) else ""
    error_type = detail.get("type")
    error_type = error_type.lower() if isinstance(error_type, str) else ""
    lowered = message.lower()
    if code in QUOTA_CODES or error_type in QUOTA_CODES or lowered.startswith(QUOTA_MESSAGES):
        return GatewayFailure("model_quota_exceeded")
    status = detail.get("status")
    status_code = detail.get("status_code")
    if (status in (429, "429") or status_code in (429, "429") or code in RATE_CODES
            or error_type in RATE_CODES or HTTP_429.match(message)
            or lowered.startswith("rate limit exceeded:")):
        headers = detail.get("headers")
        if headers is None and detail is not event:
            headers = event.get("headers")
        received_at = received_at or datetime.now(UTC)
        return GatewayFailure("model_rate_limit", retry_after(headers, received_at))
    return None


class GatewayDiagnostics:
    def __init__(self):
        self.error_event_seen = False
        self.completion_seen = False
        self.latest_failure = None

    def observe(self, event):
        kind = event.get("type")
        if kind == "turn.completed":
            self.completion_seen = True
        item = event.get("item")
        if (kind in ("error", "turn.failed")
                or (kind in ("item.started", "item.updated", "item.completed")
                    and isinstance(item, dict) and item.get("type") == "error")):
            self.error_event_seen = True
            self.latest_failure = diagnose_event(event)

    def failure(self, *, answer_exists, stderr_sample):
        if self.completion_seen or answer_exists:
            return None
        if self.error_event_seen:
            return self.latest_failure
        failure = None
        for line in stderr_sample.decode("utf-8", errors="replace").splitlines():
            message = line.strip()
            if message.startswith("Error: "):
                message = message.removeprefix("Error: ")
            found = diagnose_event({"type": "error", "message": message})
            if found is not None:
                failure = found
        return failure
