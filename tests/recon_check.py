"""重试核查端到端自测脚本（直接打运行中的 HTTP 服务）。

覆盖任务要求的三个关键场景：
  * 补齐：先缺尝试 => 待核，补齐后核清并产生超计；
  * 重传：完全相同的记录重传（同批/跨批）只算一次；
  * 后到冲突：新到的互斥记录把请求打回待核，超计汇总同步扣减。
另含清单外记录忽略、整批删除与复位。

用法：python tests/recon_check.py [base_url]
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
failures: list[str] = []


def check(cond, msg):
    print(("  ok  " if cond else " FAIL ") + msg)
    if not cond:
        failures.append(msg)


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def gw(rid, no):
    return {"request_id": rid, "attempt_no": no}


def rec(rid, no, counted):
    return {"request_id": rid, "attempt_no": no, "counted": counted}


def view(snap, rid):
    return next(x for x in snap["recon"]["requests"] if x["request_id"] == rid)


# 0. 复位，保证可重复运行
st, _ = call("POST", "/api/recon/reset")
check(st == 200, "重试核查数据已复位")

# 1. 贴网关完结清单（整体替换）
#    r1 两次尝试、r2 两次、r3 一次、r4 一次
entries = [gw("r1", 1), gw("r1", 2),
           gw("r2", 1), gw("r2", 2),
           gw("r3", 1), gw("r4", 1)]
st, snap = call("POST", "/api/recon/gateway", {"entries": entries})
s = snap["recon"]["summary"]
check(st == 200 and s["gateway_requests"] == 4 and s["gateway_attempts"] == 6,
      f"清单写入：4 请求 6 尝试（实际 {s['gateway_requests']}/{s['gateway_attempts']}）")
check(len(s["pending_requests"]) == 4, "无日志时 4 个请求全部待核")
# 清单重传相同条目：去重后尝试数不变
st, snap = call("POST", "/api/recon/gateway",
                {"entries": entries + [gw("r1", 1)]})
check(snap["recon"]["summary"]["gateway_attempts"] == 6, "清单内相同条目重传去重")

# 2. 实例 gw-a 分批补贴：r1 两次都入桶；r3 入桶；并夹一条清单外记录
#    （清单外记录仍会落库，只是核查时忽略，因此本批 inserted=4）
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-a", "records": [
    rec("r1", 1, True), rec("r1", 2, True),
    rec("r3", 1, True), rec("rx", 9, True)]})
check(st == 200 and body["inserted"] == 4, f"gw-a 新增 4 条（实际 {body['inserted']}）")
snap = body["snapshot"]
check(snap["recon"]["summary"]["ignored_count"] == 1, "清单外记录被忽略，不参与核查")
r1 = view(snap, "r1")
check(r1["status"] == "ok" and r1["overcount"] == 1 and r1["instances"] == ["gw-a"],
      f"r1 两次入桶核清、多算 1（实际 {r1['status']}/{r1['overcount']}）")
check(snap["recon"]["summary"]["total_overcount"] == 1, "超计总数 = 1")

# 3. 重传：同批与跨批的完全相同记录都只算一次
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-a", "records": [
    rec("r1", 1, True), rec("r1", 1, True)]})
check(body["inserted"] == 0, f"同批重传不新增（inserted={body['inserted']}）")
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-a", "records": [
    rec("r1", 2, True)]})
check(body["inserted"] == 0, "跨批重传同样不新增")
snap = body["snapshot"]
r1 = view(snap, "r1")
check(len(r1["attempts"][0]["records"]) == 1 and snap["recon"]["summary"]["total_overcount"] == 1,
      "重传后 r1 仍只算一次、超计总数保持 1")

# 4. 补齐场景：r2 先只补尝试1 => 待核；补齐尝试2（也入桶）=> 核清、多算 1
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-a", "records": [
    rec("r2", 1, True)]})
check(view(body["snapshot"], "r2")["status"] == "pending", "r2 缺尝试2 时列为待核")
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-b", "records": [
    rec("r2", 2, True)]})
r2 = view(body["snapshot"], "r2")
check(r2["status"] == "ok" and r2["overcount"] == 1 and r2["instances"] == ["gw-a", "gw-b"],
      f"r2 补齐后核清、多算 1、涉及两个实例（实际 {r2['status']}/{r2['overcount']}/{r2['instances']}）")
check(body["snapshot"]["recon"]["summary"]["total_overcount"] == 2,
      "两个重复请求 => 超计总数 = 2")

# 5. 后到冲突：gw-c 对 r1 尝试1 声称未入桶 => r1 打回待核，超计扣减为 1
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-c", "records": [
    rec("r1", 1, False)]})
snap = body["snapshot"]
r1 = view(snap, "r1")
check(r1["status"] == "pending" and r1["attempts"][0]["state"] == "conflict",
      "后到互斥记录把 r1 打回待核（尝试1 冲突）")
check(snap["recon"]["summary"]["total_overcount"] == 1,
      f"冲突后超计总数扣回 1（实际 {snap['recon']['summary']['total_overcount']}）")
check(snap["recon"]["summary"]["overcount_requests"] == ["r2"],
      "超计请求清单只剩 r2")

# 6. 冲突解除：删除 gw-c 整批日志后，r1 恢复核清；gw-b 的 r2 数据不受影响
st, body = call("DELETE", "/api/recon/logs/gw-c")
snap = body
r1 = view(snap, "r1")
check(st == 200 and r1["status"] == "ok" and r1["overcount"] == 1,
      "删除冲突批次后 r1 恢复核清、多算恢复")
r2 = view(snap, "r2")
check(r2["status"] == "ok" and r2["overcount"] == 1,
      "r2 的 gw-b 补贴未受影响，仍核清、多算 1")
check(snap["recon"]["summary"]["total_overcount"] == 2, "超计总数恢复为 2")
st, _ = call("DELETE", "/api/recon/logs/gw-c")
check(st == 404, "重复删除不存在的批次返回 404")

# 7. 入桶状态冲突（同次尝试两种状态）=> 待核
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-a", "records": [
    rec("r4", 1, True)]})
st, body = call("POST", "/api/recon/logs", {"instance_id": "gw-d", "records": [
    rec("r4", 1, False)]})
r4 = view(body["snapshot"], "r4")
check(r4["status"] == "pending" and r4["attempts"][0]["state"] == "conflict",
      "同次尝试入桶状态不一致 => 待核")

# 8. 快照同源：汇总超计 == 逐已核清请求 overcount 之和
st, snap = call("GET", "/api/snapshot")
manual = sum(x["overcount"] for x in snap["recon"]["requests"])
check(manual == snap["recon"]["summary"]["total_overcount"],
      f"快照同源：逐请求超计之和 {manual} == 汇总 {snap['recon']['summary']['total_overcount']}")
# 待核请求的 overcount 必须为 0
check(all(x["overcount"] == 0 for x in snap["recon"]["requests"]
          if x["status"] == "pending"), "待核请求不贡献超计")

# 9. 非法输入 400
st, _ = call("POST", "/api/recon/gateway", {"entries": [gw("x", -1)]})
check(st == 400, "非法尝试号被拒绝")
st, _ = call("POST", "/api/recon/logs", {"instance_id": "i", "records": []})
check(st == 400, "空日志批次被拒绝")

print()
print("全部通过" if not failures else f"{len(failures)} 项失败")
sys.exit(1 if failures else 0)
