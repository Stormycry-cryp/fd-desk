import re
from collections.abc import Set as AbstractSet

from .core import ApiProblem

REFERENCE = re.compile(r"(?<!\[)\[\[([^\[\]]*)\]\](?!\])")
SCOPES = {"all", "inspiration", "video"}


def render_facts(text: str | None, catalog: dict, *, allowed: AbstractSet[str] | None = None) -> str | None:
    if text is None:
        return None
    parts = REFERENCE.split(text)
    if any("[[" in part or "]]" in part for part in parts[::2]):
        raise ApiProblem(422, "invalid_evidence", "事实引用格式无效")
    for index in range(1, len(parts), 2):
        key = parts[index]
        segments = key.split(".")
        if (len(segments) != 3 or segments[0] not in SCOPES or segments[1] not in ("totals", "account")
                or not segments[2] or key not in catalog or (allowed is not None and key not in allowed)):
            raise ApiProblem(422, "invalid_evidence", "事实引用无效或超出允许范围")
        entry = catalog[key]
        value = entry.get("value") if isinstance(entry, dict) else None
        if (isinstance(value, bool) or not isinstance(value, (str, int, float))
                or not str(value).strip()):
            raise ApiProblem(422, "invalid_evidence", "事实引用缺少有效值")
        parts[index] = str(value)
    return "".join(parts)
