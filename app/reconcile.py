"""网关重试核查的纯函数模块。

背景
====
补录直方图因覆盖超额被退回时，值班员需要排查网关重试是否把同一请求的
多次尝试重复计入了窗口直方图。核查依据两份数据：

1. **网关完结清单**：窗口内每个完结请求的全部尝试号，是核查的权威范围，
   只核对清单里的请求及其尝试；
2. **按实例分批补贴的日志**：每条记录给出
   ``(实例 ID, 请求号, 尝试号, 该次是否计入本窗口直方图)``。

核查规则
========
* 完全相同的记录（四元组一致）重传只算一次；
* 清单之外的日志记录不参与核查，列为“清单外忽略”；
* 清单内某次尝试没有任何日志 => 缺失；同一次尝试存在实例或入桶状态
  不一致的多条记录 => 冲突；任一尝试缺失或冲突，整个请求列为**待核**；
* 记录齐全且一致的请求，入桶（``counted=True``）尝试超过一次时，
  多算次数 = 入桶尝试数 - 1，并列出涉及实例；
* 待核请求不贡献超计；超计总数只汇总已核清请求的多算次数；
* 后到的冲突把请求打回待核时，该请求的超计自动从汇总扣除。
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from typing import Any, Sequence


class ReconError(ValueError):
    """重试核查输入不合法。"""


@dataclass(frozen=True)
class GatewayAttempt:
    """网关完结清单中的一条：某请求的一次尝试。"""

    request_id: str
    attempt_no: int


@dataclass(frozen=True)
class LogRecord:
    """补贴日志中的一条：某实例观测到的某次尝试及其入桶状态。"""

    instance_id: str
    request_id: str
    attempt_no: int
    counted: bool


@dataclass
class AttemptView:
    """清单内某次尝试的核查视图。"""

    attempt_no: int
    state: str  # "consistent" | "missing" | "conflict"
    records: list[LogRecord] = field(default_factory=list)


@dataclass
class RequestView:
    """单个请求的核查视图。"""

    request_id: str
    status: str  # "ok" | "pending"
    reasons: list[str] = field(default_factory=list)
    attempts: list[AttemptView] = field(default_factory=list)
    counted_attempts: list[dict[str, Any]] = field(default_factory=list)
    instances: list[str] = field(default_factory=list)
    overcount: int = 0


@dataclass
class ReconResult:
    requests: list[RequestView]
    ignored_records: list[LogRecord]
    all_records: list[LogRecord]
    gateway_requests: int
    gateway_attempts: int
    log_records: int

    @property
    def pending_requests(self) -> list[str]:
        return [r.request_id for r in self.requests if r.status == "pending"]

    @property
    def overcount_requests(self) -> list[str]:
        return [r.request_id for r in self.requests if r.overcount > 0]

    @property
    def total_overcount(self) -> int:
        # 只汇总已核清请求的多算；待核请求 overcount 恒为 0，天然不计。
        return sum(r.overcount for r in self.requests)


def _coerce_attempt_no(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReconError(f"{label} 必须是正整数尝试号")
    if value <= 0:
        raise ReconError(f"{label} 必须是正整数尝试号")
    return value


def _coerce_request_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReconError(f"{label} 必须是非空字符串")
    return value.strip()


def parse_gateway_payload(payload: Any) -> list[GatewayAttempt]:
    """校验网关完结清单提交体，返回去重后的尝试列表（保持提交顺序）。"""
    if not isinstance(payload, dict):
        raise ReconError("请求体必须是 JSON 对象")
    raw = payload.get("entries")
    if not isinstance(raw, list):
        raise ReconError("entries 必须是数组，每项包含 request_id 与 attempt_no")
    seen: set[tuple[str, int]] = set()
    entries: list[GatewayAttempt] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ReconError(f"entries[{i}] 必须是对象")
        request_id = _coerce_request_id(item.get("request_id"), f"entries[{i}].request_id")
        attempt_no = _coerce_attempt_no(item.get("attempt_no"), f"entries[{i}].attempt_no")
        key = (request_id, attempt_no)
        if key not in seen:  # 清单内同条重传只保留一次
            seen.add(key)
            entries.append(GatewayAttempt(request_id, attempt_no))
    return entries


def parse_log_payload(payload: Any) -> tuple[str, list[LogRecord]]:
    """校验某实例的一批补贴日志，返回 (实例 ID, 去重后的记录列表)。"""
    if not isinstance(payload, dict):
        raise ReconError("请求体必须是 JSON 对象")
    instance_id = _coerce_request_id(payload.get("instance_id"), "instance_id")
    raw = payload.get("records")
    if not isinstance(raw, list) or not raw:
        raise ReconError("records 必须是非空数组")
    seen: set[tuple[str, int, bool]] = set()
    records: list[LogRecord] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ReconError(f"records[{i}] 必须是对象")
        request_id = _coerce_request_id(item.get("request_id"), f"records[{i}].request_id")
        attempt_no = _coerce_attempt_no(item.get("attempt_no"), f"records[{i}].attempt_no")
        counted = item.get("counted")
        if not isinstance(counted, bool):
            raise ReconError(f"records[{i}].counted 必须是布尔值（true/false）")
        key = (request_id, attempt_no, counted)
        if key not in seen:  # 同批内相同记录重传只算一次
            seen.add(key)
            records.append(LogRecord(instance_id, request_id, attempt_no, counted))
    return instance_id, records


def reconcile(
    gateway: Sequence[GatewayAttempt],
    logs: Sequence[LogRecord],
) -> ReconResult:
    """按模块文档中的规则核对网关清单与补贴日志。"""
    gw_set = {(g.request_id, g.attempt_no) for g in gateway}
    attempts_by_req: dict[str, set[int]] = defaultdict(set)
    for g in gateway:
        attempts_by_req[g.request_id].add(g.attempt_no)

    # 清单内 (请求, 尝试) -> 去重后的记录（OrderedDict 保序并去重）
    records_by_attempt: dict[tuple[str, int], OrderedDict[tuple, LogRecord]] = (
        defaultdict(OrderedDict)
    )
    ignored: list[LogRecord] = []
    for rec in logs:
        key = (rec.request_id, rec.attempt_no)
        if key not in gw_set:
            ignored.append(rec)
            continue
        records_by_attempt[key][(rec.instance_id, rec.counted)] = rec

    requests: list[RequestView] = []
    for request_id in sorted(attempts_by_req):
        view = RequestView(request_id=request_id, status="ok")
        for attempt_no in sorted(attempts_by_req[request_id]):
            distinct = list(records_by_attempt.get((request_id, attempt_no), {}).values())
            if not distinct:
                view.attempts.append(AttemptView(attempt_no, "missing", []))
                view.status = "pending"
                view.reasons.append(f"尝试 {attempt_no} 缺少补贴日志")
                continue
            instances = {r.instance_id for r in distinct}
            counted_values = {r.counted for r in distinct}
            if len(instances) > 1 or len(counted_values) > 1:
                view.attempts.append(AttemptView(attempt_no, "conflict", distinct))
                view.status = "pending"
                view.reasons.append(
                    f"尝试 {attempt_no} 存在 {len(distinct)} 条互斥记录"
                    "（实例或入桶状态不一致）"
                )
                continue
            view.attempts.append(AttemptView(attempt_no, "consistent", distinct))
            only = distinct[0]
            if only.counted:
                view.counted_attempts.append(
                    {"attempt_no": attempt_no, "instance_id": only.instance_id}
                )

        if view.status == "ok":
            counted_n = len(view.counted_attempts)
            view.overcount = max(0, counted_n - 1)
            view.instances = sorted(
                {c["instance_id"] for c in view.counted_attempts}
            )
        # 待核请求：overcount 保持 0，不进超计汇总
        requests.append(view)

    return ReconResult(
        requests=requests,
        ignored_records=ignored,
        all_records=list(logs),
        gateway_requests=len(attempts_by_req),
        gateway_attempts=len(gw_set),
        log_records=len(logs),
    )


def _record_to_dict(rec: LogRecord, *, with_instance: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "request_id": rec.request_id,
        "attempt_no": rec.attempt_no,
        "counted": rec.counted,
    }
    if with_instance:
        out = {"instance_id": rec.instance_id, **out}
    return out


def serialize_recon(result: ReconResult) -> dict[str, Any]:
    """把核查结果转为快照 JSON 结构。"""
    gateway: dict[str, list[int]] = defaultdict(list)
    for req in result.requests:
        for att in req.attempts:
            gateway[req.request_id].append(att.attempt_no)
    batches: dict[str, list[LogRecord]] = defaultdict(list)
    for rec in result.all_records:
        batches[rec.instance_id].append(rec)
    return {
        "summary": {
            "gateway_requests": result.gateway_requests,
            "gateway_attempts": result.gateway_attempts,
            "pending_requests": result.pending_requests,
            "overcount_requests": result.overcount_requests,
            "total_overcount": result.total_overcount,
            "log_records": result.log_records,
            "ignored_count": len(result.ignored_records),
        },
        "gateway": [
            {"request_id": rid, "attempts": sorted(attempts)}
            for rid, attempts in sorted(gateway.items())
        ],
        "requests": [
            {
                "request_id": req.request_id,
                "status": req.status,
                "reasons": req.reasons,
                "overcount": req.overcount,
                "instances": req.instances,
                "counted_attempts": req.counted_attempts,
                "attempts": [
                    {
                        "attempt_no": att.attempt_no,
                        "state": att.state,
                        "records": [
                            _record_to_dict(r, with_instance=True) for r in att.records
                        ],
                    }
                    for att in req.attempts
                ],
            }
            for req in result.requests
        ],
        "batches": [
            {
                "instance_id": iid,
                "record_count": len(records),
                "records": [_record_to_dict(r, with_instance=False) for r in records],
            }
            for iid, records in sorted(batches.items())
        ],
        "ignored": [_record_to_dict(r, with_instance=True) for r in result.ignored_records],
    }
