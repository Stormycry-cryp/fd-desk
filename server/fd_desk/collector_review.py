import csv
import gzip
import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from .accounts import ACCOUNT_URL, AccountSnapshot
from .collector_browser import atomic_json
from .core import ZONE, ApiProblem, digest, dump
from .ingest import fingerprint

SCENE_ALIASES = {
    "故事版": "故事板",
    "故事版视频": "故事板视频",
    "灵感成款-快速": "灵感成款",
    "灵感成款-Agent": "灵感成款",
}
SCOPE_FIELDS = ("customer_filter_ui", "scene_selection_ui", "allowed_export_scenes")
REVIEW_VERSION = 1


class ReviewFailure(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise ReviewFailure(reason)


def names(values):
    require(isinstance(values, list) and values and all(isinstance(value, str) and value.strip() == value and value for value in values), "筛选范围必须是非空名称列表")
    require(len(values) == len(set(values)), "筛选范围存在重复名称")
    return set(values)


def count(value, label):
    require(type(value) is int and value >= 0, f"{label}必须是非负整数")
    return value


def timestamp(value, earliest):
    require(type(value) is int and value > 0, "采集时间必须是毫秒时间戳")
    instant = datetime.fromtimestamp(value / 1000, ZONE)
    require(earliest <= instant <= datetime.now(ZONE) + timedelta(minutes=5), "采集时间超出有效范围")
    return instant


def verify_scope(scope, filters):
    customers = names(scope["customer_filter_ui"])
    selected = names(scope["scene_selection_ui"])
    allowed = names(scope["allowed_export_scenes"])
    require(names(filters["customers"]) == customers, "客户筛选与采集范围不一致")
    require(names(filters["scenes"]) == selected, "页面场景与采集范围不一致")
    aliases = {SCENE_ALIASES[value] for value in selected if value in SCENE_ALIASES}
    require(allowed <= selected | aliases, "导出场景包含未经确认的名称")
    require(all(value in allowed or SCENE_ALIASES.get(value) in allowed for value in selected), "页面场景缺少对应的导出名称")
    labels = ["在约状态（2）", "下载", "生成状态", "生成耗时", "生成类型", "模型",
              f"已选 {len(selected)} 项", "备注", "企业简称", "对应销售", "对应售后"]
    require(filters["labels"] == labels, "页面其他筛选条件与采集范围不一致")
    return allowed


def verify_csv(path, report, day, allowed):
    days, scenes = Counter(), Counter()
    previous = None
    same_time_rows = set()
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        headers = next(reader)
        require(headers == report["columns"] and len(headers) == len(set(headers)), "合并文件的列结构与报告不一致")
        time_index, scene_index = headers.index("时间"), headers.index("生成场景")
        for values in reader:
            require(len(values) == len(headers), "合并文件存在列数不一致的记录")
            current = datetime.fromisoformat(values[time_index])
            require(current.tzinfo is None and current.date() == day, "合并文件包含范围之外的日期")
            require(previous is None or current >= previous, "合并文件的时间顺序不一致")
            if current != previous:
                same_time_rows.clear()
            row = tuple(values)
            require(row not in same_time_rows, "合并文件存在重复记录")
            same_time_rows.add(row)
            previous = current
            require(values[scene_index] in allowed, "合并文件包含范围之外的场景")
            days[current.date().isoformat()] += 1
            scenes[values[scene_index]] += 1
    require(dict(days) == report["days"] and dict(scenes) == report["scenes"], "合并文件与报告的日期或场景统计不一致")
    require(sum(days.values()) == report["actual_rows"], "合并文件行数与报告不一致")


def review_records(evidence):
    day = date.fromisoformat(evidence["date"])
    require(day.isoformat() == evidence["date"], "目标日期格式无效")
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1) - timedelta(seconds=1)
    earliest = (end + timedelta(seconds=1)).replace(tzinfo=ZONE)
    start_text, end_text = start.isoformat(sep=" "), end.isoformat(sep=" ")
    scope = evidence["scope"]
    allowed = verify_scope(scope, evidence["filters"])
    query = evidence["independentQuery"]
    require(query["start"] == start_text and query["end"] == end_text, "独立查询未覆盖目标日期")
    total = count(query["count"], "独立页面总数")
    queried = timestamp(query["queriedAt"], earliest)
    require(total > 0 or query.get("emptyConfirmed") is True, "零条记录缺少页面确认")
    output = Path(evidence["output"]).resolve()
    require(output.is_file() and output.name.endswith(".csv.gz"), "合并文件来源无效")
    report = json.loads(output.with_suffix(".validation.json").read_text())
    require(Path(report["csv"]).resolve() == output, "合并报告的文件来源不一致")
    require(report["requested_start"] == start_text and report["requested_end"] == end_text, "合并报告未覆盖目标日期")
    for field in SCOPE_FIELDS:
        require(names(report[field]) == names(scope[field]), "合并报告的筛选范围不一致")
    require(fingerprint(output) == report["csv_sha256"] == evidence["checksum"] and output.stat().st_size == report["csv_size_bytes"], "合并文件校验值或大小不一致")
    require(count(report["expected_total_ui"], "报告页面总数") == total == count(report["actual_rows"], "报告实际行数") == count(evidence["validatedRows"], "已校验行数"), "独立页面总数与导出行数不一致")
    require(report["exact_duplicate_rows"] == evidence["duplicates"] == 0, "校验报告存在重复记录")
    batches = evidence["batches"]
    reports = report["batches"]
    require(isinstance(batches, list) and batches and len(batches) == len(reports), "批次记录与合并报告数量不一致")
    next_start = start
    sum_rows = 0
    source_files = set()
    batch_days, batch_scenes = Counter(), Counter()
    for batch, result in zip(batches, reports):
        first, last = datetime.fromisoformat(batch["start"]), datetime.fromisoformat(batch["end"])
        require(first.tzinfo is None and last.tzinfo is None and first == next_start and first <= last <= end, "采集批次存在间隔、重叠或超出目标日期")
        next_start = last + timedelta(seconds=1)
        rows = count(batch["count"], "批次页面总数")
        require(timestamp(batch["startedMs"], earliest) >= queried, "批次采集时间早于独立查询")
        require(result["start"] == batch["start"] and result["end"] == batch["end"] and result["started_ms"] == batch["startedMs"] and result["expected_rows"] == result["actual_rows"] == rows, "批次记录与合并报告不一致")
        if batch.get("source") == "empty_page":
            require(rows == 0 and result.get("source") == "empty_page" and not result["days"] and not result["scenes"], "空页面批次缺少零条记录或查询时间")
        else:
            require(rows > 0 and result.get("source") is None, "导出批次来源无效")
            source = Path(result["file"]).resolve()
            report_path = Path(result["report"]).resolve()
            require(source.is_relative_to(output.parent) and report_path.is_relative_to(output.parent) and source.is_file() and report_path.is_file(), "批次来源超出本次采集目录")
            stat = source.stat()
            identity = (stat.st_dev, stat.st_ino)
            require(identity not in source_files, "多个批次引用了同一源文件")
            source_files.add(identity)
            detail = json.loads(report_path.read_text())
            require(Path(detail["source"]).resolve() == source and detail["requested_start"] == batch["start"] and detail["requested_end"] == batch["end"], "单批报告的来源或日期不一致")
            require(detail["expected_rows_ui"] == detail["actual_rows"] == rows and detail["exact_duplicate_rows"] == 0 and detail["started_ms"] == batch["startedMs"], "单批报告的数量或采集时间不一致")
            require(detail["sha256"] == result["sha256"] == fingerprint(source) and detail["size_bytes"] == result["size_bytes"] == stat.st_size, "单批源文件校验值或大小不一致")
            require(detail["days"] == result["days"] and detail["scenes"] == result["scenes"], "单批报告的日期或场景统计不一致")
            for field in SCOPE_FIELDS:
                require(names(detail[field]) == names(scope[field]), "单批报告的筛选范围不一致")
        batch_days.update(result["days"])
        batch_scenes.update(result["scenes"])
        sum_rows += rows
    require(next_start == end + timedelta(seconds=1) and sum_rows == total, "批次未完整覆盖目标日期或数量合计不一致")
    require(dict(batch_days) == report["days"] and dict(batch_scenes) == report["scenes"], "批次统计与合并报告不一致")
    verify_csv(output, report, day, allowed)


def review_accounts(evidence):
    content = Path(evidence["snapshotPath"]).read_bytes()
    require(hashlib.sha256(content).hexdigest() == evidence["snapshotSha256"], "账户快照校验值不一致")
    raw = json.loads(content)
    count(raw["expectedTotal"], "账户独立总数")
    for page in raw["pages"]:
        count(page["number"], "账户页码")
        count(page["total"], "账户页面总数")
    snapshot = AccountSnapshot.model_validate_json(content)
    require(snapshot.source == evidence["source"] == ACCOUNT_URL, "账户快照来源不一致")
    require(snapshot.takenAt.isoformat() == evidence["takenAt"], "账户快照时间不一致")
    require(snapshot.takenAt.astimezone(ZONE).date() == date.fromisoformat(evidence["collectionDate"]), "账户快照日期与本次采集日期不一致")
    total = count(evidence["independentTotal"], "账户独立总数")
    require(total == snapshot.expectedTotal and evidence["validationPassed"] is True, "账户快照总数或程序校验状态不一致")
    pages = [{"number": page.number, "pageTotal": page.total, "validatedRows": len(page.rows)} for page in snapshot.pages]
    require(pages == evidence["pages"], "账户分页与快照不一致")
    require([page["number"] for page in pages] == list(range(1, len(pages) + 1)), "账户分页必须从第一页连续排列")
    require(all(page["pageTotal"] == total for page in pages) and sum(page["validatedRows"] for page in pages) == total, "账户分页数量与独立总数不一致")


def review_collection(directory, destination, evidence):
    request_id = digest(dump([REVIEW_VERSION, evidence]))
    destination.mkdir(parents=True, exist_ok=True)
    receipt = destination / f"{request_id}.json"
    try:
        if evidence["type"] == "生成记录":
            review_records(evidence)
        elif evidence["type"] == "账户采集":
            review_accounts(evidence)
        else:
            raise ReviewFailure("采集类型无效")
    except (ReviewFailure, ValidationError, KeyError, TypeError, ValueError) as error:
        reason = str(error) if isinstance(error, ReviewFailure) else "采集证据缺少有效字段或格式无效"
        atomic_json(receipt, {"method": "program", "version": REVIEW_VERSION, "evidence": evidence,
                              "review": {"accepted": False, "reason": reason}})
        raise ApiProblem(422, "collector_review_rejected", "复核发现问题，已保留采集证据供检查") from None
    atomic_json(receipt, {"method": "program", "version": REVIEW_VERSION, "evidence": evidence,
                          "review": {"accepted": True, "reason": "采集证据与源文件校验通过"}})
