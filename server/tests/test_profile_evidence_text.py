import json
import os
from pathlib import Path

import pytest

from fd_desk.core import ApiProblem
from fd_desk.profile_evidence_text import render_facts


def test_real_profile_evidence_rendering():
    source = os.environ.get("FD_PROFILE_EVIDENCE_SOURCE")
    if not source:
        pytest.skip("缺少真实档案输入")
    catalog = json.loads(Path(source).read_text())["evidenceCatalog"]
    key = "all.totals.tasks"
    other = "all.account.used7d"
    assert catalog[key]["value"] is not None and catalog[other]["value"] is not None
    text = f"任务 [[{key}]]，消耗 [[{other}]]"
    expected = f"任务 {catalog[key]['value']}，消耗 {catalog[other]['value']}"
    assert render_facts(text, catalog) == expected
    assert render_facts(text, catalog, allowed={key, other}) == expected
    assert render_facts(None, catalog) is None
    assert render_facts("没有引用的内容", catalog) == "没有引用的内容"
    zero = next((name for name, entry in catalog.items() if name.startswith(("all.totals.", "inspiration.totals.",
                 "video.totals.", "all.account.", "inspiration.account.", "video.account."))
                 and entry.get("value") in ("0", "0.0")), None)
    if zero:
        assert render_facts(f"[[{zero}]]", catalog) == catalog[zero]["value"]

    nonstat = next(name for name in catalog if ".totals." not in name and ".account." not in name)
    for invalid, allowed in ((text, {key}), (f"[[{nonstat}]]", None), (f"[[{key}extra]]", None),
                             (f"[[[{key}]]]", None), (f"[[{key}", None), ("[[]]", None)):
        with pytest.raises(ApiProblem) as error:
            render_facts(invalid, catalog, allowed=allowed)
        assert error.value.status == 422
        assert error.value.payload["code"] == "invalid_evidence"

    missing_value = {**catalog, key: {**catalog[key], "value": None}}
    with pytest.raises(ApiProblem) as error:
        render_facts(f"[[{key}]]", missing_value)
    assert error.value.payload["code"] == "invalid_evidence"
