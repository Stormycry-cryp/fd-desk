import os
import plistlib
import subprocess
from pathlib import Path

from fd_desk.core import ROOT, dump
from fd_desk.store import Store


def main():
    store = Store()
    label = "cn.zhiyitech.fd-desk.daily"
    directory = Path.home() / "Library/LaunchAgents"
    directory.mkdir(exist_ok=True)
    path = directory / (label + ".plist")
    logs = store.directory / "collector/logs"
    logs.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": label,
        "ProgramArguments": [str(Path.home() / ".local/bin/uv"), "run", "--frozen", "--directory", str(ROOT / "server"), "python", str(ROOT / "collector/daily.py"), "--scheduled"],
        "WorkingDirectory": str(ROOT),
        "StartCalendarInterval": {"Hour": 1, "Minute": 0},
        "StartInterval": 900,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": os.environ["PATH"], "TMPDIR": str(store.directory / "work")},
        "ProcessType": "Background", "ThrottleInterval": 300,
        "StandardOutPath": str(logs / "daily.log"), "StandardErrorPath": str(logs / "error.log"),
    }
    domain = f"gui/{os.getuid()}"
    target = domain + "/" + label
    current = subprocess.run(["launchctl", "print", target], check=False, capture_output=True, text=True)
    old = plistlib.loads(path.read_bytes()) if path.is_file() else None
    if old != plist:
        if old and (old["Label"] != label or old["ProgramArguments"] not in
                    (plist["ProgramArguments"], plist["ProgramArguments"][:-1])):
            raise RuntimeError("已有同名调度指向其他程序")
        if current.returncode == 0:
            if "\n\tstate = running\n" in current.stdout:
                raise RuntimeError("正在执行采集，等待本次运行完成后更新调度")
            subprocess.run(["launchctl", "bootout", target], check=True)
        replacement = path.with_suffix(".partial")
        replacement.write_bytes(plistlib.dumps(plist))
        replacement.replace(path)
    if current.returncode or old != plist:
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
    print(dump({"label": label, "plist": str(path), "state": "installed"}))


if __name__ == "__main__":
    main()
