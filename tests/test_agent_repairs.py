"""审查发现的异常路径、持久化和请求隔离回归。"""
import contextlib
import copy
import io
import json
import threading
import time
import sqlite3
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import web_app as web
from agent.agent import FraudAgent
from agent.features import FeatureSnapshot
from agent.input_contract import normalize_fields
from agent.self_verify import AssessCache
from agent.single_input import single_input_schema, validate_single_input
from test_dashboard import DashboardFixture
import test_batch_adaptation as batch_fixtures


class AgentRepairTests(DashboardFixture):
    def model_config(self, name="repair-model", base_url="https://mock.invalid"):
        return SimpleNamespace(name=name, model="same-model", display="测试模型", ready=True,
                               base_url=base_url, llm_batch_workers=1)

    def model_result(self, rows, **kwargs):
        return [{"交易ID": r["交易ID"], "模型风险分": .9, "大模型参考风险等级": "高",
                 "大模型参考结论": "电诈风险", "依据": "测试参考"} for r in rows], "ok"

    def test_blacklist_reads_customer_and_merchant_fields(self):
        for changes in ({"客户ID": "黑名单"}, {"商户名称": "黑名单"}):
            result = self.agent.assess(web._build_record(self.new_row("BLACKLIST", **changes)), score_override=.1)
            self.assertTrue(any(r.rule_id == "P0_BLACKLIST" and r.hit for r in result.rule_results))
            self.assertEqual(result.risk_level, "高")
        normal = self.agent.assess(web._build_record(self.new_row("NORMAL")), score_override=.1)
        self.assertFalse(any(r.rule_id == "P0_BLACKLIST" and r.hit for r in normal.rule_results))

    def test_boolean_values_are_consistent_after_validation(self):
        for value in (True, 1, "TRUE", "True", " true ", "Y", "是"):
            fields = self.new_row("BOOLEAN", 是否高风险MCC=value, 是否跨区域=value)
            checked = validate_single_input(fields, single_input_schema(self.agent))
            self.assertFalse(checked.errors)
            features = FeatureSnapshot.from_record_fields(checked.fields)
            self.assertTrue(features.is_high_risk_mcc and features.is_cross_region)
        self.assertFalse(FeatureSnapshot.from_record_fields(self.new_row("FALSE", 是否跨区域="FALSE")).is_cross_region)

    def test_invalid_upload_values_are_skipped_before_model_or_persistence(self):
        for changes in ({"交易金额": -1}, {"交易时间": "2026-99-99 25:99:00"},
                        {"近7日入出账比": "NaN"}, {"近7日夜间交易笔数": "inf"},
                        {"近7日夜间交易笔数": 1000, "近30日夜间交易笔数": 1}):
            with self.subTest(changes=changes):
                response = self.upload([self.new_row("INVALID", **changes)])
                self.assertEqual(response.status_code, 400, response.json)
                self.assertEqual(self.store.load_fields(), {})
        response = self.upload([self.new_row("VALID"), self.new_row("INVALID", 交易金额=-1)])
        self.assertEqual((response.json["新增"], response.json["跳过"]), (1, 1))

    def test_incomplete_upload_uses_local_quality_check_without_model(self):
        with patch.object(web, "llm_assess", side_effect=AssertionError("model call")):
            response = self.upload([{"交易ID": "INCOMPLETE"}])
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["结果"][0]["模拟风险等级"], "数据不完整")
        self.assertEqual(response.json["大模型调用次数"], 0)
        self.assertNotIn(b"NaN", self.client.get("/api/dashboard").data)

    def test_raw_model_endpoint_rejects_invalid_values(self):
        with patch.object(web, "llm_assess", side_effect=AssertionError("model call")):
            response = self.client.post("/api/llm_assess", json={"records": [self.new_row("BAD", 交易金额=-5)]})
        self.assertEqual(response.status_code, 400)

    def test_configured_required_fields_really_block_scoring(self):
        self.agent.engine.get_rule("P0_DATA_QUALITY").params["required_fields"].append("设备指纹")
        result = self.agent.assess(web._build_record(self.new_row("MISSING-DEVICE")))
        self.assertEqual(result.risk_level, "数据不完整")
        self.assertIsNone(result.model_score)

    def test_rule_batch_validation_is_atomic(self):
        before = self.config.read_bytes()
        old = self.agent.engine.get_rule("P2_NIGHT").params["night_7d"]
        for invalid in ("invalid", -1, float("inf"), 1.5):
            response = self.client.post("/api/rules/update", json={"changes": [
                {"rule_id": "P2_NIGHT", "params": {"night_7d": 99}},
                {"rule_id": "P2_NIGHT", "params": {"night_30d": invalid}},
            ]})
            self.assertEqual(response.status_code, 400, response.json)
            self.assertEqual(self.agent.engine.get_rule("P2_NIGHT").params["night_7d"], old)
            self.assertEqual(self.config.read_bytes(), before)
        response = self.client.post("/api/rules/update", json={"rule_id": "P2_NIGHT", "enabled": "false"})
        self.assertEqual(response.status_code, 400)
        response = self.client.post("/api/rules/update", json={"rule_id": "P2_FUND_RATIO", "params": {"in_out_ratio_min": 10}})
        self.assertEqual(response.status_code, 400)

    def test_manual_rules_are_persisted_versioned_and_archived(self):
        before = self.config.read_bytes()
        response = self.client.post("/api/rules/update", json={"rule_id": "P2_NIGHT", "params": {"night_7d": 99}})
        self.assertEqual(response.status_code, 200, response.json)
        loaded = FraudAgent(rules_config=self.config)
        self.assertEqual(loaded.engine.get_rule("P2_NIGHT").params["night_7d"], 99)
        self.assertNotEqual(response.json["version"], json.loads(before)["meta"]["rule_set_version"])
        backups = list((self.root / ".history").glob("*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text(encoding="utf-8")), json.loads(before))
        self.assertIn("手动保存规则", (self.root / "rules.md").read_text(encoding="utf-8"))

    def test_failed_rule_save_preserves_running_and_persisted_state(self):
        before = self.config.read_bytes()
        old = self.agent.engine.get_rule("P2_NIGHT").params["night_7d"]
        with patch.object(web, "persist_config", side_effect=OSError("disk failure")):
            response = self.client.post("/api/rules/update", json={"rule_id": "P2_NIGHT", "params": {"night_7d": 99}})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.agent.engine.get_rule("P2_NIGHT").params["night_7d"], old)

    def test_atomic_replace_failure_keeps_old_config_and_cleans_temporary_file(self):
        from agent.rule_config import atomic_json_write
        before = self.config.read_bytes()
        with patch("agent.rule_config.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                atomic_json_write(self.config, {"invalid": "replacement"})
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".rules-*.tmp")), [])

    def test_failed_adaptation_persistence_restores_runtime_thresholds(self):
        batch_fixtures.stage_night_adaptation(self.agent, self.config)
        fields = [batch_fixtures.BatchAdaptationTests.fields(self, i) for i in range(3)]
        before = self.config.read_bytes()
        with patch.object(web, "get_llm_config", return_value=self.model_config()), \
             patch.object(web, "llm_assess", side_effect=self.model_result), \
             patch.object(self.sv, "_persist_config", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                web.run_llm_assess(fields)
        self.assertEqual(self.agent.engine.get_rule("P2_NIGHT").params["night_7d"], 8)
        self.assertEqual(self.config.read_bytes(), before)

    def test_legacy_nonfinite_values_cannot_poison_dashboard_json(self):
        self.store.upsert([self.new_row("LEGACY-NAN")], set())
        fields = self.new_row("LEGACY-NAN", 交易金额=float("nan"))
        with contextlib.closing(sqlite3.connect(self.store.db_path)) as conn, conn:
            conn.execute("UPDATE imported_transactions SET fields_json=? WHERE txn_id=?",
                         (json.dumps(fields, ensure_ascii=False), "LEGACY-NAN"))
        response = self.client.get("/api/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"NaN", response.data)
        tx = next(tx for tx in response.json["transactions"] if tx["id"] == "LEGACY-NAN")
        self.assertEqual(tx["level"], "数据不完整")
        self.assertIsNone(tx["amount"])

    def test_duplicate_upload_keeps_last_valid_row(self):
        response = self.upload([self.new_row("SAME", 交易金额=100), self.new_row("SAME", 交易金额=200)])
        self.assertEqual((response.json["有效记录"], response.json["重复记录"], response.json["新增"]), (1, 1, 1))
        self.assertEqual(self.store.load_fields()["SAME"]["交易金额"], "200")

    def test_duplicate_records_do_not_meet_calibration_minimum(self):
        fields = batch_fixtures.BatchAdaptationTests.fields(self, 1)
        with patch.object(web, "get_llm_config", return_value=self.model_config()), \
             patch.object(web, "llm_assess", side_effect=self.model_result) as model:
            data = web.run_llm_assess([fields, fields, fields])
        self.assertEqual((data["输入笔数"], data["判定笔数"], data["重复记录"]), (3, 1, 2))
        self.assertEqual(data["adapt_batch"]["analyzed"], 1)
        self.assertEqual(data["adapt_batch"]["adjustments"], [])
        self.assertEqual(len(model.call_args.args[0]), 1)

    def test_same_features_with_different_ids_are_one_calibration_evidence(self):
        fields = batch_fixtures.BatchAdaptationTests.fields(self, 1)
        samples = [{"交易ID": str(i), "fields": {**fields, "交易ID": str(i)}, "判定来源": "大模型",
                    "reference_model": "test", "大模型参考结论": "电诈风险", "大模型参考风险分": .9} for i in range(3)]
        data = self.sv.adapt(samples=samples, meta={"model_key": "test"})[0]
        self.assertEqual((data["analyzed"], data["excluded_count"]), (1, 2))
        self.assertEqual(data["adjustments"], [])

    def test_full_explicit_batch_is_not_silently_capped_at_500(self):
        samples = [{"交易ID": f"CAP-{i}", "fields": self.new_row(f"CAP-{i}", 交易金额=1000+i),
                    "判定来源": "大模型", "reference_model": "test", "大模型参考结论": "电诈风险",
                    "大模型参考风险分": .9} for i in range(501)]
        with patch("agent.self_verify._search_params", side_effect=lambda a,e,b,*args: ([], b, set(), 0)):
            data = self.sv.adapt(samples=samples, meta={"model_key": "test"})[0]
        self.assertEqual((data["received_count"], data["analyzed"], data["excluded_count"], data["truncated_count"]), (501, 501, 0, 0))

    def test_new_required_field_cannot_bypass_baseline_regression_guard(self):
        self.agent.engine.get_rule("P0_DATA_QUALITY").params["required_fields"].append("设备指纹")
        samples = [{"交易ID": f"DEVICE-{i}", "fields": self.new_row(f"DEVICE-{i}", 设备指纹="DEVICE", 交易金额=1000+i),
                    "判定来源": "大模型", "reference_model": "test", "大模型参考结论": "电诈风险",
                    "大模型参考风险分": .9} for i in range(3)]
        with patch("agent.self_verify._search_params", side_effect=AssertionError("must not calibrate")):
            data = self.sv.adapt(samples=samples, meta={"model_key": "test"})[0]
        self.assertEqual(data["status"], "回归样本不完整")
        self.assertFalse(data["regression"]["passed"])
        self.assertEqual(data["adjustments"], [])

    def test_model_profiles_and_backends_do_not_share_cache(self):
        fields = self.new_row("PROFILE")
        def assess(config):
            with patch.object(web, "get_llm_config", return_value=config), patch.object(web, "llm_assess", side_effect=self.model_result) as model:
                return web.run_llm_assess([fields]), model.call_count
        self.assertEqual(assess(self.model_config("A"))[1], 1)
        self.assertEqual(assess(self.model_config("B"))[1], 1)
        cached, calls = assess(self.model_config("B"))
        self.assertEqual(calls, 0)
        self.assertEqual(cached["缓存命中数"], 1)
        self.assertIn("缓存", cached["status"])
        self.assertEqual(assess(self.model_config("B", "https://other.invalid"))[1], 1)

    def test_uploaded_id_works_in_model_endpoint(self):
        self.upload([self.new_row("UPLOADED-ID")])
        cfg = SimpleNamespace(name=web.ENGINE_MODEL, model="", ready=False, display="本地引擎")
        with patch.object(web, "get_llm_config", return_value=cfg):
            response = self.client.post("/api/llm_assess", json={"txn_ids": ["UPLOADED-ID"]})
        self.assertEqual(response.status_code, 200, response.json)

    def test_model_wait_does_not_block_reads_or_overwrite_manual_changes(self):
        started, release = threading.Event(), threading.Event()
        def slow_model(rows, **kwargs):
            started.set()
            if not release.wait(8):
                raise TimeoutError("test timed out")
            return self.model_result(rows)
        def assess():
            with web.app.test_client() as client:
                return client.post("/api/llm_assess", json={"records": [self.new_row("CONCURRENT")]})
        with patch.dict(web.app.config, ISOLATE_RUNTIME=True), \
             patch.object(web, "get_llm_config", return_value=self.model_config()), \
             patch.object(web, "llm_assess", side_effect=slow_model), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(assess)
            try:
                self.assertTrue(started.wait(5))
                beginning = time.monotonic()
                response = self.client.get("/api/dashboard")
                self.assertEqual(response.status_code, 200)
                self.assertLess(time.monotonic() - beginning, 2)
                response = self.client.post("/api/rules/update", json={"rule_id": "P2_NIGHT", "params": {"night_7d": 99}})
                self.assertEqual(response.status_code, 200, response.json)
            finally:
                release.set()
            response = pending.result(timeout=10)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self.agent.engine.get_rule("P2_NIGHT").params["night_7d"], 99)
        self.assertEqual(FraudAgent(rules_config=self.config).engine.get_rule("P2_NIGHT").params["night_7d"], 99)

    def test_cli_single_model_result_has_complete_batch_metadata(self):
        import main as cli
        args = Namespace(records=json.dumps(self.new_row("CLI-SINGLE"), ensure_ascii=False), file=None,
                         outdir=str(self.root / "output"), config=str(self.config))
        with patch.object(cli, "BASE_DIR", self.root), \
             patch("agent.llm.get_llm_config", return_value=self.model_config()), \
             patch("agent.llm.llm_assess", side_effect=self.model_result), \
             patch("agent.self_verify.SelfVerifyEngine", return_value=self.sv), \
             patch("agent.self_verify.AssessCache", return_value=self.cache) as cache_class, \
             contextlib.redirect_stdout(io.StringIO()):
            cache_class.rules_fingerprint = AssessCache.rules_fingerprint
            self.assertEqual(cli.cmd_llm(args), 0)
