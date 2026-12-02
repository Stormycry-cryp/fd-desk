import fcntl
import json
import os
import selectors
import signal
import subprocess
import time
import tomllib
from pathlib import Path

import tomli_w

from .core import ROOT, ApiProblem, dump
from .gateway_retry import GatewayDiagnostics
from .model_capacity import ModelCapacity, process_start


def runtime(directory):
    path = directory / "runtime.json"
    if not path.is_file():
        raise ApiProblem(503, "codex_unconfigured", "缺少 data/runtime.json 中的当前会话模型配置")
    value = json.loads(path.read_text())
    for key in ("codexHome", "codexExecutable", "codexNativeExecutable", "model", "modelProvider", "reasoningEffort"):
        if not value.get(key):
            raise ApiProblem(503, "codex_unconfigured", "Codex CLI 模型配置不完整")
    return value


def execute(directory, prompt_path, schema_path, output_directory, timeout=10800, *, browser_access=False,
            images=(), single_turn=False, managed_retries=False):
    if browser_access and single_turn:
        raise ValueError("批次分析不能启用浏览器")
    runtime(directory)
    capacity = ModelCapacity(ROOT / "data")
    category = "collector" if browser_access else "analysis"
    with capacity.acquire(category) as slot:
        return execute_reserved(directory, prompt_path, schema_path, output_directory, timeout,
                                browser_access=browser_access, capacity=capacity, slot=slot,
                                images=images, single_turn=single_turn, managed_retries=managed_retries)


def managed_retry_arguments(provider):
    key = json.dumps(provider, ensure_ascii=False).replace("\x7f", "\\u007f")
    override = f"model_providers={{{key}={{request_max_retries=0,stream_max_retries=0}}}}"
    expected = {"model_providers": {provider: {"request_max_retries": 0, "stream_max_retries": 0}}}
    if tomllib.loads(override) != expected:
        raise ValueError("模型服务商重试配置无效")
    return ["-c", override]


def shared_home(directory, config, *, single_turn=False):
    home = directory / ("service/codex-batch-home" if single_turn else "service/codex-home")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    source_home = Path(config["codexHome"])
    source_config = tomllib.loads((source_home / "config.toml").read_text())
    provider = dict(source_config["model_providers"][config["modelProvider"]])
    ask = config.get("ask")
    gateway_config = ask.get("gatewayConfig") if isinstance(ask, dict) else None
    if not isinstance(gateway_config, str) or not gateway_config:
        raise ApiProblem(503, "codex_unconfigured", "缺少问答网关配置路径")
    gateway_path = (directory / gateway_config).resolve()
    private_directory = (directory / "private").resolve()
    if not gateway_path.is_relative_to(private_directory):
        raise ApiProblem(503, "codex_unconfigured", "问答网关配置路径无效")
    gateway = json.loads(gateway_path.read_text())
    if (not isinstance(gateway.get("baseURL"), str)
            or not isinstance(gateway.get("apiKey"), str)
            or not gateway["apiKey"]):
        raise ApiProblem(503, "codex_unconfigured", "问答网关配置不完整")
    provider.update(
        base_url=gateway["baseURL"],
        wire_api="responses",
        experimental_bearer_token=gateway["apiKey"],
        requires_openai_auth=False,
    )
    if single_turn:
        provider.update(request_max_retries=0, stream_max_retries=0, supports_websockets=False)
    configuration = {"model_providers": {config["modelProvider"]: provider}}
    files = {"config.toml": tomli_w.dumps(configuration).encode()}
    for name in (("models_cache.json",) if single_turn else ("auth.json", "models_cache.json")):
        source = source_home / name
        if source.is_file():
            files[name] = source.read_bytes()
    with (home.parent / f"{home.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for name, content in files.items():
            target = home / name
            if target.is_file() and target.read_bytes() == content:
                target.chmod(0o600)
                continue
            pending = home / f".{name}.pending"
            try:
                descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                pending.replace(target)
            finally:
                pending.unlink(missing_ok=True)
    return home


def execute_reserved(directory, prompt_path, schema_path, output_directory, timeout, *, browser_access, capacity, slot,
                     images=(), single_turn=False, managed_retries=False):
    config = runtime(directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    last = output_directory / "answer.json"
    if last.exists():
        raise ApiProblem(409, "codex_output_exists", "任务输出已经存在，请核对原任务")
    work = directory / "work/codex"
    work.mkdir(parents=True, exist_ok=True)
    local_home = shared_home(directory, config, single_turn=single_turn)
    command = [config["codexNativeExecutable"], "--ask-for-approval", "never", "--disable", "multi_agent", "exec", "--json", "--sandbox", "danger-full-access" if browser_access else "read-only",
        "--model", config["model"], "-c", f'model_provider={json.dumps(config["modelProvider"])}',
        "-c", f'model_reasoning_effort={json.dumps(config["reasoningEffort"])}',
        "-c", f'model_context_window={int(config.get("contextWindow", 1000000))}',
        "-c", f'model_auto_compact_token_limit={int(config.get("autoCompactTokenLimit", 900000))}',
        "-C", str(ROOT)]
    if managed_retries:
        command.extend(managed_retry_arguments(config["modelProvider"]))
        if not single_turn:
            command.extend(("--disable", "unbounded_connection_retries"))
    if single_turn:
        for feature in ("shell_tool", "unified_exec", "view_image", "shell_snapshot", "code_mode",
                        "code_mode_host", "computer_use", "browser_use", "image_generation", "apps", "plugins",
                        "remote_plugin", "skill_search", "goals", "sleep_tool", "unbounded_connection_retries"):
            command.extend(("--disable", feature))
        command.extend(("-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0", "--ephemeral"))
    for image in images:
        command.extend(("--image", str(image)))
    command.extend(("--output-schema", str(schema_path), "--output-last-message", str(last), "-"))
    environment = {**os.environ, "CODEX_HOME": str(local_home), "TMPDIR": str(work)}
    for key in ("CODEX_THREAD_ID", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE"):
        environment.pop(key, None)
    with prompt_path.open("rb") as source:
        process = subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, cwd=ROOT, start_new_session=True)
    started = subprocess.run(["ps", "-p", str(process.pid), "-o", "lstart="], check=False, capture_output=True, text=True).stdout.strip()
    capacity.bind(slot, process.pid, process_start(process.pid))
    (output_directory / "process.json").write_text(dump({"pid": process.pid, "processStart": started, "model": config["model"], "provider": config["modelProvider"], "reasoningEffort": config["reasoningEffort"], "codexHome": str(local_home)}))
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    selector.register(process.stderr, selectors.EVENT_READ)
    started = time.monotonic()
    total = 0
    completed_turns = 0
    diagnostic = set()
    stderr_sample = bytearray()
    gateway = GatewayDiagnostics()
    def classify(value):
        lowered = value.lower()
        for marker, category in ((b"subscription", "subscription_required"), (b"invalid value", "invalid_configuration"), (b"unknown model", "unknown_model"), (b"401", "authentication_failed"), (b"403", "access_denied"), (b"405 method not allowed", "method_not_allowed"), (b"503 service unavailable", "upstream_unavailable"), (b"413", "input_limit"), (b"context_length_exceeded", "input_limit"), (b"context length", "input_limit"), (b"payload too large", "input_limit"),
                                 (b"unexpected argument", "unexpected_argument"), (b"cannot be used with", "incompatible_arguments"),
                                 (b"required arguments", "missing_argument"), (b"no such file or directory", "file_not_found"),
                                 (b"permission denied", "permission_denied"), (b"schema", "schema_error"),
                                 (b"image", "image_error"), (b"config", "configuration_error"),
                                 (b"sandbox", "sandbox_error"), (b"connection", "connection_error"),
                                 (b"timed out", "connection_timeout"), (b"error", "reported_error")):
            if marker in lowered:
                diagnostic.add(category)
        if b"unexpected argument" in lowered or b"cannot be used with" in lowered:
            for option in ("--image", "--output-schema", "--output-last-message", "--ephemeral", "--disable",
                           "--json", "--sandbox", "--model", "--config", "--ask-for-approval"):
                if option.encode() in lowered:
                    diagnostic.add("option_" + option.removeprefix("--").replace("-", "_"))
    buffer = b""
    events = output_directory / "events.jsonl"
    with events.open("w") as log:
        while selector.get_map():
            if time.monotonic() - started > timeout:
                terminate(process)
                raise ApiProblem(504, "codex_timeout", "Codex CLI 运行超时，请核对本次文件和采集记录")
            for selected, _ in selector.select(timeout=1):
                chunk = os.read(selected.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(selected.fileobj)
                    continue
                total += len(chunk)
                if selected.fileobj is process.stderr:
                    classify(chunk)
                    if len(stderr_sample) < 65536:
                        stderr_sample.extend(chunk[:65536 - len(stderr_sample)])
                if total > 64 * 1024 * 1024:
                    terminate(process)
                    raise ApiProblem(502, "codex_output_limit", "Codex CLI 输出超过单次限制")
                if log.tell() < 128 * 1024:
                    log.write(dump({"stream": "stdout" if selected.fileobj is process.stdout else "stderr", "bytes": len(chunk)}) + "\n")
                if selected.fileobj is process.stdout:
                    buffer += chunk
                    lines = buffer.split(b"\n")
                    buffer = lines.pop()
                    for line in lines:
                        if not line.startswith(b"{") or len(line) > 2 * 1024 * 1024:
                            if single_turn and line:
                                terminate(process)
                                raise ApiProblem(502, "batch_event_invalid", "批次事件无法安全校验，任务已经终止")
                            continue
                        event = json.loads(line)
                        gateway.observe(event)
                        if single_turn and event.get("type") in ("item.started", "item.updated", "item.completed"):
                            item = event.get("item")
                            if not isinstance(item, dict) or item.get("type") not in ("agent_message", "reasoning", "error"):
                                terminate(process)
                                raise ApiProblem(502, "batch_unexpected_tool", "批次分析出现工具事件，任务已经终止")
                            if item.get("type") == "error":
                                classify(line)
                        if event.get("type") in ("error", "turn.failed"):
                            classify(line)
                        if event.get("type") == "thread.started":
                            (output_directory / "session.json").write_text(dump({"threadId": event["thread_id"]}))
                        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                            completed_turns += 1
                            (output_directory / "usage.json").write_text(dump(event["usage"]))
                        if log.tell() < 128 * 1024:
                            log.write(dump({"event": event.get("type")}) + "\n")
                    if len(buffer) > 2 * 1024 * 1024:
                        if single_turn:
                            terminate(process)
                            raise ApiProblem(502, "batch_event_invalid", "批次事件超过校验限制，任务已经终止")
                        buffer = b""
        selector.close()
    code = process.wait(timeout=20)
    classify(stderr_sample)
    failed = bool(code or not last.is_file() or (single_turn and completed_turns != 1))
    gateway_failure = gateway.failure(answer_exists=last.exists(), stderr_sample=stderr_sample) if failed else None
    status = {"exitCode": code, "diagnostics": sorted(diagnostic)}
    if single_turn and completed_turns != 1:
        status["incompleteTurn"] = True
    if gateway_failure is not None:
        status.update(gateway_failure.status())
        if gateway_failure.code == "model_rate_limit":
            diagnostic.add("rate_limit")
        else:
            diagnostic.add("quota_exceeded")
        status["diagnostics"] = sorted(diagnostic)
    (output_directory / "status.json").write_text(dump(status))
    if failed:
        if gateway_failure is not None:
            raise gateway_failure.problem()
        if "input_limit" in diagnostic:
            raise ApiProblem(413, "batch_input_limit", "模型或网关限制了输入大小，请缩小批次后重新分析")
        raise ApiProblem(502, "codex_failed", f"Codex CLI 未完成任务，退出状态 {code}，诊断 {','.join(sorted(diagnostic)) or '无模型完成结果'}")
    if last.stat().st_size > 8 * 1024 * 1024:
        raise ApiProblem(502, "codex_output_limit", "Codex CLI 最终输出超过限制")
    if single_turn:
        return json.loads(last.read_text(), object_pairs_hook=unique_object)
    return json.loads(last.read_text())


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 对象包含重复字段：{key}")
        result[key] = value
    return result


def terminate(process):
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=20)
