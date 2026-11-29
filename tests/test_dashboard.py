"""Dashboard uses current local decisions without model calls or persistence."""
import csv
import io
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
import web_app as web
from agent.agent import FraudAgent
from agent.data_loader import load_transactions
from agent.import_store import ImportedTransactionStore
from agent.self_verify import AssessCache, SelfVerifyEngine


class DashboardFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = load_transactions(web.DEFAULT_DATA)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=web.BASE_DIR / ".runtime-tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "rules_config.json"
        self.config.write_bytes(web.DEFAULT_CONFIG.read_bytes())
        self.store = ImportedTransactionStore(self.root / "data" / "fraud_agent.db")
        self.agent = FraudAgent(rules_config=web.DEFAULT_CONFIG)
        self.agent.load_decision_config(web.DEFAULT_CONFIG)
        self.sv = SelfVerifyEngine(self.agent, self.root, self.config)
        self.cache = AssessCache(self.root)
        self.client = web.app.test_client()
        self.globals = patch.multiple(
            web, _agent=self.agent, _records=self.records,
            _records_by_id={r.txn_id: r for r in self.records},
            _sv=self.sv, _cache=self.cache,
        )
        self.globals.start()
        self.addCleanup(self.globals.stop)
        self.addCleanup(self.close_connections)

    def close_connections(self):
        for owner in (self.cache, self.sv.pool, self.sv.log):
            conn = getattr(owner, "_conn", None)
            if conn:
                conn.close()

    def upload(self, rows, filename="transactions.csv"):
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        engine = SimpleNamespace(name=web.ENGINE_MODEL, model="", display="本地规则引擎", ready=False)
        with patch.object(web, "get_llm_config", return_value=engine), \
             patch.object(web, "llm_assess", side_effect=AssertionError("model call")):
            return self.client.post("/api/assess_import", data={
                "file": (io.BytesIO(output.getvalue().encode("utf-8")), filename)
            }, content_type="multipart/form-data")

    def new_row(self, txn_id, **changes):
        return {**self.records[0].fields, "交易ID": txn_id, **changes}


class DashboardTests(DashboardFixture):

    def test_dashboard_read_is_local_and_does_not_write(self):
        before = self.store.db_path.read_bytes() if self.store.db_path.exists() else None
        with patch.object(web, "llm_assess", side_effect=AssertionError("model call")), \
             patch.object(web, "_get_cache", side_effect=AssertionError("cache access")), \
             patch.object(web, "run_llm_assess", side_effect=AssertionError("feedback/adaptation")):
            response = self.client.get("/api/dashboard")
        self.assertEqual(response.status_code, 200)
        data = response.json
        self.assertEqual(data["total"], 72)
        self.assertEqual(sum(data["levels"].values()), data["total"])
        self.assertEqual(len(data["transactions"]), data["total"])
        self.assertEqual(data["assessment_mode"], "local_rules")
        self.assertEqual(len({tx["id"] for tx in data["transactions"]}), 72)
        self.assertIn("no-store", response.headers["Cache-Control"])
        after = self.store.db_path.read_bytes() if self.store.db_path.exists() else None
        self.assertEqual(after, before, "读取总览不应修改数据库")

    def test_sample_labels_are_not_dashboard_results(self):
        record = self.records[0]
        changed = replace(record, simulated_risk_level="FAKE-SAMPLE-LABEL", model_score=999)
        with patch.object(web, "_records", [changed]):
            data = self.client.get("/api/dashboard").json
        self.assertNotEqual(data["transactions"][0]["level"], "FAKE-SAMPLE-LABEL")
        self.assertNotEqual(data["transactions"][0]["score"], 999)

    def test_rule_changes_refresh_the_overview(self):
        before = self.client.get("/api/dashboard").json
        for rule in self.agent.engine.list_rules():
            self.agent.set_rule_enabled(rule.rule_id, False)
        after = self.client.get("/api/dashboard").json
        self.assertEqual(after["rules"]["enabled"], 0)
        self.assertGreater(before["rules"]["enabled"], 0)
        self.assertTrue(all(tx["hit_count"] == 0 for tx in after["transactions"]))
        self.assertNotEqual(before["levels"], after["levels"])

    def test_empty_dataset_and_missing_scores(self):
        with patch.object(web, "_records", []):
            empty = self.client.get("/api/dashboard").json
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["snapshot_date"], "")
        self.assertEqual(sum(empty["levels"].values()), 0)
        incomplete = replace(self.records[0], fields={"交易ID": "MISSING-DATA"})
        with patch.object(web, "_records", [incomplete]):
            data = self.client.get("/api/dashboard").json
        self.assertIsNone(data["transactions"][0]["score"])
        self.assertEqual(data["levels"]["数据不完整"], 1)

    def test_uploads_accumulate_and_repeat_ids_update(self):
        response = self.upload([self.new_row("UPLOAD-1"), self.new_row("UPLOAD-2")])
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual((response.json["新增"], response.json["更新"], response.json["监测交易总数"]), (2, 0, 74))
        response = self.upload([self.new_row("UPLOAD-2", 交易金额=12345), self.new_row("UPLOAD-3")])
        self.assertEqual((response.json["新增"], response.json["更新"], response.json["监测交易总数"]), (1, 1, 75))
        data = self.client.get("/api/dashboard").json
        self.assertEqual((data["sample_count"], data["imported_count"], data["total"]), (72, 3, 75))
        self.assertEqual(sum(data["levels"].values()), 75)
        tx = next(tx for tx in data["transactions"] if tx["id"] == "UPLOAD-2")
        self.assertEqual(tx["amount"], "12345")
        self.assertEqual(tx["source"], "批量上传")
        self.assertEqual(self.client.get("/api/sample/UPLOAD-2").json["字段"]["交易金额"], "12345")
        repeated = self.upload([self.new_row("UPLOAD-3")]).json
        self.assertEqual((repeated["新增"], repeated["更新"], repeated["监测交易总数"]), (0, 1, 75))

    def test_duplicate_ids_in_file_and_sample_overlap(self):
        original = self.records[0]
        response = self.upload([
            self.new_row("UPLOAD-DUP", 交易金额=100),
            self.new_row("UPLOAD-DUP", 交易金额=900),
            self.new_row(original.txn_id, 交易金额=800),
        ])
        self.assertEqual((response.json["新增"], response.json["更新"], response.json["监测交易总数"]), (1, 1, 73))
        data = self.client.get("/api/dashboard").json
        self.assertEqual(len({tx["id"] for tx in data["transactions"]}), 73)
        self.assertEqual(next(tx for tx in data["transactions"] if tx["id"] == "UPLOAD-DUP")["amount"], "900")
        self.assertEqual(self.client.get(f"/api/sample/{original.txn_id}").json["字段"]["交易金额"], "800")
        self.assertEqual(web._records[0].fields, original.fields)
        self.assertEqual(len(self.client.get("/api/samples").json), 72)

    def test_invalid_rows_do_not_count_and_empty_upload_does_not_change_total(self):
        response = self.upload([
            self.new_row("VALID"), self.new_row(""), self.new_row("BAD-SCORE", 模型风险分="invalid")
        ])
        self.assertEqual((response.json["跳过"], response.json["新增"], response.json["监测交易总数"]), (2, 1, 73))
        response = self.upload([self.new_row("")])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/dashboard").json["total"], 73)

    def test_excel_dates_and_missing_ids(self):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(["交易ID", "客户ID", "交易时间", "交易金额"])
        sheet.append(["XLSX-1", "C-1", datetime(2026, 11, 7, 12, 30), 123])
        sheet.append([None, "NO-ID", datetime(2026, 11, 7), 456])
        output = io.BytesIO()
        book.save(output)
        # 缺少历史数据仍是一笔有效交易，以“数据不完整”纳入统计。
        result = {"results": [], "判定笔数": 1, "缓存命中数": 0, "新判定数": 1,
                  "大模型调用次数": 0, "llm_used": False, "status": "本地规则引擎"}
        with patch.object(web, "run_llm_assess", return_value=result):
            response = self.client.post("/api/assess_import", data={
                "file": (io.BytesIO(output.getvalue()), "transactions.xlsx")
            })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual((response.json["新增"], response.json["跳过"]), (1, 1))
        tx = next(tx for tx in self.client.get("/api/dashboard").json["transactions"] if tx["id"] == "XLSX-1")
        self.assertEqual(tx["time"], "2026-11-07 12:30:00")
        self.assertEqual(tx["level"], "数据不完整")

    def test_saved_upload_survives_agent_reinitialization(self):
        self.upload([self.new_row("PERSISTED")])
        self.close_connections()
        with patch.object(web, "BASE_DIR", self.root):
            web.init_agent(web.DEFAULT_DATA, self.config)
            try:
                data = self.client.get("/api/dashboard").json
                self.assertEqual(data["total"], 73)
                self.assertEqual(self.client.get("/api/sample/PERSISTED").status_code, 200)
                self.assertEqual(len(self.client.get("/api/samples").json), 72)
            finally:
                for owner in (web._cache, web._sv.pool, web._sv.log):
                    conn = getattr(owner, "_conn", None)
                    if conn:
                        conn.close()

    def test_failed_assessment_does_not_save_upload(self):
        with patch.object(web, "run_llm_assess", side_effect=RuntimeError("assessment failed")):
            with self.assertRaisesRegex(RuntimeError, "assessment failed"):
                with patch.dict(web.app.config, TESTING=True):
                    self.upload([self.new_row("FAILED")])
        self.assertEqual(self.store.load_fields(), {})

    def test_evaluation_separates_baseline_and_unlabeled_uploads_without_writes(self):
        rows = [self.new_row("UNLABELED-1"), self.new_row("UNLABELED-2")]
        for row in rows:
            for key in web.RESULT_FIELDS:
                row.pop(key, None)
        self.store.upsert(rows, {r.txn_id for r in self.records})
        before = self.store.db_path.read_bytes()
        with patch.object(web, "llm_assess", side_effect=AssertionError("model call")), \
             patch.object(web, "run_llm_assess", side_effect=AssertionError("adaptation")), \
             patch.object(web, "_get_cache", side_effect=AssertionError("cache access")):
            response = self.client.get("/api/evaluate")
        self.assertEqual(response.status_code, 200, response.json)
        data = response.json
        counts = data["样本构成"]
        self.assertEqual((counts["监测交易总数"], counts["基准评估样本数"], counts["上传交易数"]), (74, 72, 2))
        self.assertEqual(counts["上传未标注"], 2)
        self.assertEqual(data["上传评估"]["指标"], [])
        self.assertEqual(sum(data["上传评估"]["风险等级分布"].values()), 2)
        self.assertEqual(data["基准评估"]["样本数"], 72)
        self.assertEqual(data["评估方式"], "local_rules_reference")
        self.assertEqual(self.store.db_path.read_bytes(), before)

    def test_evaluation_compares_file_references_with_independent_local_results(self):
        fields = self.new_row("LABELED")
        actual = self.agent.assess(web._build_record(fields))
        fields.update({"模拟风险等级": actual.risk_level,
                       "模拟处置建议": actual.disposal_suggestion,
                       "模拟标签": actual.simulated_label, "规则命中数": actual.hit_rule_count})
        # 输入的预设模型分不是当前预测分，不可直接当作评估输出。
        fields["模型风险分"] = 999
        self.store.upsert([fields], set())
        data = self.client.get("/api/evaluate").json
        metrics = data["上传评估"]["指标"]
        self.assertEqual(data["上传评估"]["有参考标签"], 1)
        self.assertEqual(len(metrics), 4)
        self.assertTrue(all(m["样本数"] == 1 and m["一致率"] == 1 for m in metrics))

    def test_evaluation_excludes_missing_and_invalid_reference_values_per_metric(self):
        first = {"交易ID": "PARTIAL-1", "模拟风险等级": " 高 ", "模拟处置建议": "人工核验",
                 "规则命中数": 0}
        second = {"交易ID": "PARTIAL-2", "模拟风险等级": "中", "模拟处置建议": " ",
                  "规则命中数": 2.5}
        invalid = {"交易ID": "INVALID-LABEL", "模拟风险等级": "未知", "模拟标签": "正常"}
        self.store.upsert([first, second, invalid], set())
        data = self.client.get("/api/evaluate").json
        self.assertEqual((data["上传评估"]["有参考标签"], data["上传评估"]["未标注"]), (2, 1))
        metrics = data["上传评估"]["指标"]
        self.assertEqual([m["样本数"] for m in metrics], [2, 1, 0, 1])
        self.assertEqual([m["待补参考值"] for m in metrics], [0, 1, 2, 1])
        self.assertIsNone(metrics[2]["一致率"])
        self.assertEqual(sum(data["上传评估"]["未标注风险等级分布"].values()), 1)

    def test_evaluation_overlap_updates_upload_without_changing_original_baseline(self):
        before = self.client.get("/api/evaluate").json
        fields = self.new_row(self.records[0].txn_id, 交易金额=12345, 模拟风险等级="低")
        self.store.upsert([fields], {r.txn_id for r in self.records})
        after = self.client.get("/api/evaluate").json
        self.assertEqual(after["样本构成"]["监测交易总数"], 72)
        self.assertEqual(after["样本构成"]["上传交易数"], 1)
        self.assertEqual(after["基准评估"], before["基准评估"])
        fields.pop("模拟风险等级")
        self.store.upsert([fields], {r.txn_id for r in self.records})
        updated = self.client.get("/api/evaluate").json
        self.assertEqual((updated["上传评估"]["有参考标签"], updated["上传评估"]["未标注"]), (0, 1))
        self.assertEqual(updated["上传评估"]["指标"], [])

    def test_evaluation_empty_data_has_no_accuracy_claims(self):
        with patch.object(web, "_records", []):
            data = self.client.get("/api/evaluate").json
        self.assertEqual(data["样本构成"]["监测交易总数"], 0)
        self.assertEqual(data["基准评估"]["指标"], [])
        self.assertEqual(data["上传评估"]["指标"], [])


if __name__ == "__main__":
    unittest.main()
