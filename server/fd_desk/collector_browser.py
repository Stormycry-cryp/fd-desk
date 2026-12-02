import json
import subprocess
import time
from pathlib import Path

from .core import ROOT, ApiProblem, dump

BRIDGE = ROOT / "collector/chrome_dom.applescript"


class CollectorBrowser:
    def __init__(self, directory, page):
        self.page = f"/fd-plus/generation-{page}"
        self.marker = directory / "collector" / ("accounts-browser.json" if page == "analytics" else "browser.json")
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.tab = str(json.loads(self.marker.read_text())["tabId"]) if self.marker.is_file() else None
        if self.tab is None or self.call("find", self.tab, self.page) == "null":
            self.tab = self.call("open", self.page)
            self.marker.write_text(dump({"tabId": int(self.tab)}))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                status = self.call("find", self.tab, self.page, "opening")
                if status.startswith("["):
                    break
                if status == "login":
                    raise ApiProblem(503, "collector_login_required", "FD 后台采集页面需要重新登录")
                if status == "null":
                    raise ApiProblem(503, "collector_browser", "新开的采集标签页已离开目标页面")
                time.sleep(.25)
            else:
                raise ApiProblem(503, "collector_browser_timeout", "等待新开的采集页面超时")

    @staticmethod
    def call(action, *args):
        result = subprocess.run(["osascript", str(BRIDGE), action, *map(str, args)],
                                check=False, capture_output=True, text=True, timeout=25)
        if result.returncode:
            if "需要检查登录状态" in result.stderr:
                raise ApiProblem(503, "collector_login_required", "FD 后台采集页面地址已变化，请检查 Chrome 登录状态")
            raise ApiProblem(503, "collector_browser", "Chrome 已登记的采集页面或 DOM 操作不可用")
        return result.stdout.strip()

    def run(self, source, **options):
        expression = f"(() => {{ const options = {dump(options)}; return {source}\n }})()"
        value = self.call("evaluate-id", self.tab, expression, self.page)
        if not value or value == "missing value":
            raise ApiProblem(503, "collector_dom", "采集页面未返回可核验的 DOM 结果")
        result = json.loads(value)
        if isinstance(result, dict) and result.get("error"):
            raise ApiProblem(503, "collector_dom", result["error"])
        return result

    def wait(self, source, action, *, seconds, accept, **options):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            result = self.run(source, action=action, **options)
            if accept(result):
                return result
            time.sleep(.25)
        raise ApiProblem(503, "collector_browser_timeout", f"页面操作超时：{action}")


def atomic_json(path: Path, value):
    pending = path.with_suffix(".partial")
    pending.write_text(dump(value))
    pending.replace(path)
