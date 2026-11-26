"""重试核查 API 测试：清单替换、分批补贴、去重、待核/超计流转、后到冲突扣减。"""

import tempfile
import unittest

from app import create_app


def gw_entry(rid, no):
    return {"request_id": rid, "attempt_no": no}


def log(rid, no, counted):
    return {"request_id": rid, "attempt_no": no, "counted": counted}


class ReconApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(self.tmp.name + "/test.db")
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def put_gateway(self, entries):
        return self.client.post("/api/recon/gateway", json={"entries": entries})

    def put_logs(self, iid, records):
        return self.client.post("/api/recon/logs",
                                json={"instance_id": iid, "records": records})

    def recon(self):
        return self.client.get("/api/snapshot").get_json()["recon"]

    def test_empty_snapshot_has_recon_block(self):
        recon = self.recon()
        self.assertEqual(recon["summary"]["total_overcount"], 0)
        self.assertEqual(recon["requests"], [])
        self.assertEqual(recon["batches"], [])

    def test_gateway_validation(self):
        r = self.put_gateway([gw_entry("r", 0)])
        self.assertEqual(r.status_code, 400)
        r = self.put_gateway([{"request_id": "r"}])
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/recon/gateway", json=["nope"])
        self.assertEqual(r.status_code, 400)

    def test_log_validation(self):
        self.assertEqual(self.put_logs("i", []).status_code, 400)
        self.assertEqual(
            self.put_logs("i", [log("r", 1, "true")]).status_code, 400)
        self.assertEqual(
            self.put_logs("  ", [log("r", 1, True)]).status_code, 400)

    def test_full_flow_pending_fill_overcount(self):
        # 清单：r1 两次尝试、r2 一次
        self.assertEqual(
            self.put_gateway([gw_entry("r1", 1), gw_entry("r1", 2),
                              gw_entry("r2", 1)]).status_code, 200)
        recon = self.recon()
        self.assertEqual(recon["summary"]["gateway_requests"], 2)
        self.assertEqual(recon["summary"]["gateway_attempts"], 3)
        # 只补 r1 尝试1 + r2 => r1 待核
        r = self.put_logs("gw-a", [log("r1", 1, True), log("r2", 1, False)])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["inserted"], 2)
        recon = self.recon()
        self.assertEqual(recon["summary"]["pending_requests"], ["r1"])
        self.assertEqual(recon["summary"]["total_overcount"], 0)
        # 补齐 r1 尝试2（也入桶）=> 核清，多算 1
        r = self.put_logs("gw-a", [log("r1", 2, True)])
        recon = self.recon()
        r1 = next(x for x in recon["requests"] if x["request_id"] == "r1")
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r1["overcount"], 1)
        self.assertEqual(r1["instances"], ["gw-a"])
        self.assertEqual(recon["summary"]["overcount_requests"], ["r1"])
        self.assertEqual(recon["summary"]["total_overcount"], 1)

    def test_duplicate_retransmission_is_idempotent(self):
        self.put_gateway([gw_entry("r2", 1)])
        self.put_logs("gw-a", [log("r2", 1, True)])
        # 同批重传：解析层先去重为 1 条，落库时该条又已存在 => inserted=0
        r = self.put_logs("gw-a", [log("r2", 1, True), log("r2", 1, True)])
        body = r.get_json()
        self.assertEqual(body["inserted"], 0)
        self.assertEqual(body["duplicates"], 1)
        # 跨批次重传同样不新增
        r = self.put_logs("gw-a", [log("r2", 1, True)])
        self.assertEqual(r.get_json()["inserted"], 0)
        recon = self.recon()
        self.assertEqual(recon["summary"]["total_overcount"], 0)
        self.assertEqual(recon["batches"][0]["record_count"], 1)
        r2 = next(x for x in recon["requests"] if x["request_id"] == "r2")
        self.assertEqual(len(r2["attempts"][0]["records"]), 1)

    def test_late_conflict_deducts_overcount(self):
        self.put_gateway([gw_entry("r1", 1), gw_entry("r1", 2)])
        self.put_logs("gw-a", [log("r1", 1, True), log("r1", 2, True)])
        self.assertEqual(self.recon()["summary"]["total_overcount"], 1)
        # 后到冲突：另一实例对尝试1 给出未入桶
        r = self.put_logs("gw-b", [log("r1", 1, False)])
        recon = r.get_json()["snapshot"]["recon"]
        self.assertEqual(recon["summary"]["total_overcount"], 0)
        self.assertEqual(recon["summary"]["pending_requests"], ["r1"])
        self.assertEqual(recon["summary"]["overcount_requests"], [])
        r1 = next(x for x in recon["requests"] if x["request_id"] == "r1")
        self.assertEqual(r1["status"], "pending")
        self.assertEqual(r1["attempts"][0]["state"], "conflict")

    def test_out_of_gateway_records_ignored(self):
        self.put_gateway([gw_entry("r2", 1)])
        self.put_logs("gw-a", [log("r2", 1, True), log("rx", 3, False)])
        recon = self.recon()
        self.assertEqual(recon["summary"]["ignored_count"], 1)
        self.assertEqual(recon["ignored"][0]["request_id"], "rx")

    def test_gateway_replace_recomputes_everything(self):
        self.put_gateway([gw_entry("r1", 1), gw_entry("r1", 2)])
        self.put_logs("gw-a", [log("r1", 1, True), log("r1", 2, True)])
        self.assertEqual(self.recon()["summary"]["total_overcount"], 1)
        # 清单整体替换为只有一次尝试的 r9：旧日志全部落到清单外
        self.put_gateway([gw_entry("r9", 1)])
        recon = self.recon()
        self.assertEqual(recon["summary"]["gateway_requests"], 1)
        self.assertEqual(recon["summary"]["total_overcount"], 0)
        self.assertEqual(recon["summary"]["ignored_count"], 2)
        self.assertEqual(
            next(x for x in recon["requests"] if x["request_id"] == "r9")["status"],
            "pending")

    def test_delete_batch_and_reset(self):
        self.put_gateway([gw_entry("r1", 1)])
        self.put_logs("gw-a", [log("r1", 1, True)])
        self.assertEqual(self.client.delete("/api/recon/logs/gw-a").status_code, 200)
        self.assertEqual(self.client.delete("/api/recon/logs/gw-a").status_code, 404)
        recon = self.recon()
        self.assertEqual(recon["batches"], [])
        self.assertEqual(
            next(x for x in recon["requests"] if x["request_id"] == "r1")["status"],
            "pending")
        # reset 清掉清单与日志
        r = self.client.post("/api/recon/reset")
        self.assertEqual(r.status_code, 200)
        recon = self.recon()
        self.assertEqual(recon["requests"], [])
        self.assertEqual(recon["summary"]["gateway_attempts"], 0)
        # reset 不影响窗口参数与直方图
        self.assertIn("summary", self.client.get("/api/snapshot").get_json())


if __name__ == "__main__":
    unittest.main()
