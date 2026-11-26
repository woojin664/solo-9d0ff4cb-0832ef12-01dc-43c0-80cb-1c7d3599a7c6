"""重试核查纯函数测试：缺失/冲突/待核、重传去重、超计与后到冲突扣减。"""

import unittest

from app.reconcile import (
    GatewayAttempt,
    LogRecord,
    ReconError,
    parse_gateway_payload,
    parse_log_payload,
    reconcile,
    serialize_recon,
)


def G(pairs):
    return [GatewayAttempt(r, a) for r, a in pairs]


def L(inst, rows):
    return [LogRecord(inst, r, a, counted) for r, a, counted in rows]


def by_id(result):
    return {v.request_id: v for v in result.requests}


class TestParsing(unittest.TestCase):
    def test_gateway_parse_dedup_keeps_order(self):
        entries = parse_gateway_payload({"entries": [
            {"request_id": "r1", "attempt_no": 1},
            {"request_id": "r1", "attempt_no": 1},  # 重传去重
            {"request_id": "r1", "attempt_no": 2},
        ]})
        self.assertEqual([(e.request_id, e.attempt_no) for e in entries],
                         [("r1", 1), ("r1", 2)])

    def test_log_parse_dedup(self):
        iid, records = parse_log_payload({"instance_id": "i", "records": [
            {"request_id": "r", "attempt_no": 1, "counted": True},
            {"request_id": "r", "attempt_no": 1, "counted": True},
        ]})
        self.assertEqual(iid, "i")
        self.assertEqual(len(records), 1)

    def test_bad_shapes(self):
        with self.assertRaises(ReconError):
            parse_gateway_payload({"entries": [{"request_id": "r", "attempt_no": 0}]})
        with self.assertRaises(ReconError):
            parse_gateway_payload({"entries": [{"request_id": "", "attempt_no": 1}]})
        with self.assertRaises(ReconError):
            parse_log_payload({"instance_id": "i", "records": []})
        with self.assertRaises(ReconError):
            parse_log_payload({"instance_id": "i", "records": [
                {"request_id": "r", "attempt_no": 1, "counted": "yes"}]})
        with self.assertRaises(ReconError):
            parse_log_payload({"instance_id": "  ", "records": [
                {"request_id": "r", "attempt_no": 1, "counted": True}]})
        with self.assertRaises(ReconError):
            parse_gateway_payload("nope")


class TestReconcile(unittest.TestCase):
    def setUp(self):
        # r1: 两次尝试；r2: 一次；r3: 两次；r4: 一次
        self.gw = G([
            ("r1", 1), ("r1", 2),
            ("r2", 1),
            ("r3", 1), ("r3", 2),
            ("r4", 1),
        ])

    def test_missing_attempt_makes_pending_and_no_overcount(self):
        logs = L("gw-a", [
            ("r1", 1, True), ("r1", 2, True),   # r1 两次都入桶 => 多算 1
            ("r2", 1, False),                   # r2 未入桶 => 0
            ("r3", 1, False),                   # r3 尝试2 缺失 => 待核
            ("r4", 1, True),
        ])
        result = reconcile(self.gw, logs)
        views = by_id(result)
        self.assertEqual(views["r1"].status, "ok")
        self.assertEqual(views["r1"].overcount, 1)
        self.assertEqual(views["r1"].instances, ["gw-a"])
        self.assertEqual(views["r2"].overcount, 0)
        self.assertEqual(views["r3"].status, "pending")
        self.assertTrue(any("缺少" in x for x in views["r3"].reasons))
        self.assertEqual(views["r3"].overcount, 0)
        self.assertEqual(result.pending_requests, ["r3"])
        self.assertEqual(result.overcount_requests, ["r1"])
        self.assertEqual(result.total_overcount, 1)

    def test_duplicate_record_retransmission_counts_once(self):
        # 完全相同的记录出现三次（可跨实例批次），只算一次
        logs = L("gw-a", [("r2", 1, True)] * 3)
        result = reconcile(G([("r2", 1)]), logs)
        view = by_id(result)["r2"]
        self.assertEqual(view.status, "ok")
        self.assertEqual(view.overcount, 0)  # 只有一次入桶
        self.assertEqual(len(view.attempts[0].records), 1)

    def test_instance_conflict_on_same_attempt(self):
        logs = (L("gw-a", [("r4", 1, True)])
                + L("gw-b", [("r4", 1, False)]))
        result = reconcile(G([("r4", 1)]), logs)
        view = by_id(result)["r4"]
        self.assertEqual(view.status, "pending")
        self.assertEqual(view.attempts[0].state, "conflict")
        self.assertEqual(result.total_overcount, 0)

    def test_counted_flag_conflict_on_same_attempt(self):
        # 同实例同尝试，入桶状态不一致
        logs = (L("gw-a", [("r4", 1, True)])
                + L("gw-a", [("r4", 1, False)]))
        result = reconcile(G([("r4", 1)]), logs)
        self.assertEqual(by_id(result)["r4"].status, "pending")

    def test_fill_missing_completes_request_and_adds_overcount(self):
        # 先只补 r1 尝试1 => 待核；补齐尝试2（也入桶）=> 核清且多算 1
        first = reconcile(self.gw, L("gw-a", [("r1", 1, True)]))
        self.assertEqual(by_id(first)["r1"].status, "pending")
        full = reconcile(self.gw, L("gw-a", [
            ("r1", 1, True), ("r1", 2, True)]))
        view = by_id(full)["r1"]
        self.assertEqual(view.status, "ok")
        self.assertEqual(view.overcount, 1)
        self.assertEqual(full.total_overcount, 1)

    def test_late_conflict_reverts_pending_and_deducts_overcount(self):
        logs = L("gw-a", [
            ("r1", 1, True), ("r1", 2, True),   # r1 多算 1
            ("r2", 1, True),
            ("r3", 1, False), ("r3", 2, True),  # r3 只入桶一次 => 0
            ("r4", 1, True),
        ])
        before = reconcile(self.gw, logs)
        self.assertEqual(before.total_overcount, 1)
        # 后到冲突：gw-b 声称 r1 尝试1 未入桶
        after = reconcile(self.gw, logs + L("gw-b", [("r1", 1, False)]))
        self.assertEqual(by_id(after)["r1"].status, "pending")
        self.assertEqual(by_id(after)["r1"].overcount, 0)
        self.assertEqual(after.total_overcount, 0)
        self.assertIn("r1", after.pending_requests)
        self.assertEqual(after.overcount_requests, [])

    def test_multi_counted_attempts_overcount_and_instances(self):
        # 三次尝试全部入桶，跨两个实例 => 多算 2，涉及两个实例
        gw = G([("r", 1), ("r", 2), ("r", 3)])
        logs = (L("gw-a", [("r", 1, True), ("r", 2, True)])
                + L("gw-b", [("r", 3, True)]))
        view = by_id(reconcile(gw, logs))["r"]
        self.assertEqual(view.overcount, 2)
        self.assertEqual(view.instances, ["gw-a", "gw-b"])
        self.assertEqual(len(view.counted_attempts), 3)

    def test_out_of_gateway_records_ignored(self):
        result = reconcile(G([("r2", 1)]),
                           L("gw-a", [("r2", 1, True), ("rx", 9, True)]))
        self.assertEqual(len(result.ignored_records), 1)
        self.assertEqual(result.ignored_records[0].request_id, "rx")
        # 清单内请求不受影响
        self.assertEqual(by_id(result)["r2"].status, "ok")

    def test_empty_gateway(self):
        result = reconcile([], L("gw-a", [("r", 1, True)]))
        self.assertEqual(result.requests, [])
        self.assertEqual(result.total_overcount, 0)
        self.assertEqual(len(result.ignored_records), 1)

    def test_summary_counts(self):
        result = reconcile(self.gw, L("gw-a", [
            ("r1", 1, True), ("r1", 2, False),
            ("r2", 1, False),
            ("r3", 1, False), ("r3", 2, False),
            ("r4", 1, True),
        ]))
        self.assertEqual(result.gateway_requests, 4)
        self.assertEqual(result.gateway_attempts, 6)
        self.assertEqual(result.log_records, 6)

    def test_serialization_shape(self):
        result = reconcile(self.gw, L("gw-a", [
            ("r1", 1, True), ("r1", 2, True), ("r2", 1, False)]))
        payload = serialize_recon(result)
        self.assertEqual(set(payload), {"summary", "gateway", "requests", "batches", "ignored"})
        self.assertEqual(payload["summary"]["total_overcount"], 1)
        self.assertEqual(payload["gateway"][0]["request_id"], "r1")
        self.assertEqual(payload["gateway"][0]["attempts"], [1, 2])
        self.assertEqual(payload["batches"][0]["record_count"], 3)
        r1 = next(x for x in payload["requests"] if x["request_id"] == "r1")
        self.assertEqual(r1["counted_attempts"][0]["instance_id"], "gw-a")


if __name__ == "__main__":
    unittest.main()
