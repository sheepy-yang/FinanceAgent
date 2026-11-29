"""单笔输入回归。测试使用临时反馈库，不调用真实大模型、不修改业务配置。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import web_app as web
from agent.agent import FraudAgent
from agent.data_loader import load_transactions
from agent.self_verify import AssessCache, SelfVerifyEngine
from agent.single_input import (
    BASE_REQUIRED, HISTORY_COUNTS, HISTORY_KEY, NO_HISTORY, PROVIDED, UNKNOWN,
    single_input_schema, validate_single_input,
)


class SingleAssessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = load_transactions(web.DEFAULT_DATA)
        cls.agent = FraudAgent(rules_config=web.DEFAULT_CONFIG)
        cls.agent.load_decision_config(web.DEFAULT_CONFIG)
        cls.temp = tempfile.TemporaryDirectory(dir=web.BASE_DIR / ".runtime-tmp")
        cls.root = Path(cls.temp.name)
        config = cls.root / "rules_config.json"
        config.write_bytes(web.DEFAULT_CONFIG.read_bytes())
        cls.saved_globals = web._agent, web._records, web._records_by_id, web._sv, web._cache
        web._agent = cls.agent
        web._records = cls.records
        web._records_by_id = {r.txn_id: r for r in cls.records}
        web._sv = SelfVerifyEngine(cls.agent, cls.root, config)
        web._cache = AssessCache(cls.root)
        web.app.config["TESTING"] = True
        cls.client = web.app.test_client()

    @classmethod
    def tearDownClass(cls):
        for owner in (web._cache, web._sv.pool, web._sv.log):
            connection = getattr(owner, "_conn", None)
            if connection:
                connection.close()
        web._agent, web._records, web._records_by_id, web._sv, web._cache = cls.saved_globals
        cls.temp.cleanup()

    def setUp(self):
        engine = SimpleNamespace(name=web.ENGINE_MODEL, model="", display="原始规则引擎", ready=False)
        self.config_patch = patch.object(web, "get_llm_config", return_value=engine)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def manual(self):
        fields = dict(self.records[0].fields)
        fields.update({"交易ID": "NEW-TXN-未入库", "客户ID": "NEW-CUSTOMER-未入库"})
        return fields

    def post(self, fields, **body):
        return self.client.post("/api/assess", json={"fields": fields, **body})

    def test_72_samples_and_both_interfaces(self):
        self.assertEqual(len(self.client.get("/api/samples").json), 72)
        for rec in self.records:
            with self.subTest(txn=rec.txn_id):
                loaded = self.client.get("/api/sample/" + rec.txn_id)
                self.assertEqual(loaded.status_code, 200)
                expected = self.agent.assess(rec, generate_score=True)
                for request_body in ({"txn_id": rec.txn_id}, {"fields": loaded.json["字段"]}):
                    result = self.client.post("/api/assess", json=request_body)
                    self.assertEqual(result.status_code, 200, result.json)
                    self.assertEqual(result.json["模型风险分"], expected.model_score)
                    self.assertEqual(result.json["模拟风险等级"], expected.risk_level)
                    self.assertEqual(result.json["规则命中数"], expected.hit_rule_count)

    def test_new_ids_do_not_require_sample_membership(self):
        fields = self.manual()
        result = self.post(fields)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["交易ID"], fields["交易ID"])
        self.assertEqual(result.json["客户ID"], fields["客户ID"])
        self.assertNotIn("样本对照", result.json)
        self.assertIsNotNone(result.json["模型风险分"])

    def test_each_required_missing_is_rejected_before_assessment(self):
        schema = single_input_schema(self.agent)
        for key in (*BASE_REQUIRED, *schema["history_required"]):
            with self.subTest(field=key), patch.object(web, "run_llm_assess") as assess:
                fields = self.manual()
                fields.pop(key, None)
                result = self.post(fields, history_status=PROVIDED)
                self.assertEqual(result.status_code, 400, result.json)
                self.assertEqual(result.json["error"], "请先完善必填字段")
                self.assertIn(key, result.json["field_errors"])
                assess.assert_not_called()

    def test_optional_fields_can_all_be_empty(self):
        schema = single_input_schema(self.agent)
        required = set(BASE_REQUIRED) | set(schema["history_required"])
        fields = {k: v for k, v in self.manual().items() if k in required}
        self.assertNotIn("卡片状态", fields)  # 新开卡条件下无需区分是否休眠后激活。
        result = self.post(fields, history_status=PROVIDED)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertIsNotNone(result.json["模型风险分"])
        self.assertNotEqual(result.json["模拟风险等级"], "数据不完整")

    def test_card_status_is_conditionally_required(self):
        fields = self.manual()
        fields.pop("卡片状态")
        fields["发卡距今天数"] = 180
        self.assertIn("卡片状态", self.post(fields).json["field_errors"])
        fields["卡片状态"] = "正常"
        self.assertEqual(self.post(fields).status_code, 200)

    def test_live_rule_threshold_changes_validation_without_changing_scoring(self):
        rule = self.agent.engine.get_rule("P1_RISK_COMBO")
        previous = rule.params["new_card_days"]
        try:
            rule.params["new_card_days"] = 10
            fields = self.manual()
            fields.pop("卡片状态")
            self.assertIn("卡片状态", self.post(fields).json["field_errors"])
        finally:
            rule.params["new_card_days"] = previous

    def test_unknown_history_is_not_zero_risk_and_never_calls_llm(self):
        fields = {k: v for k, v in self.manual().items() if k in BASE_REQUIRED}
        with patch.object(web, "run_llm_assess") as assess:
            result = self.post(fields, history_status=UNKNOWN)
            assess.assert_not_called()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["模拟风险等级"], "数据不完整")
        self.assertEqual(result.json["结论"], "人工复核")
        self.assertIsNone(result.json["模型风险分"])
        self.assertTrue(result.json["待补充字段"])
        self.assertNotIn("命中规则清单", result.json)
        self.assertNotIn("未评估规则", result.json)
        self.assertIn("关键交易信息缺失", result.json["风险依据"])
        self.assertEqual(result.json[HISTORY_KEY], UNKNOWN)

    def test_confirmed_no_history_does_not_fabricate_ratio(self):
        fields = {k: v for k, v in self.manual().items() if k in BASE_REQUIRED}
        result = self.post(fields, history_status=NO_HISTORY)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json[HISTORY_KEY], NO_HISTORY)
        self.assertEqual(result.json["待补充字段"], ["近7日入出账比"])
        self.assertEqual(result.json["模拟风险等级"], "数据不完整")
        for field, value in (("近7日夜间交易笔数", 1), ("近7日入出账比", 0)):
            contradictory = {**fields, field: value}
            self.assertIn(field, self.post(contradictory, history_status=NO_HISTORY).json["field_errors"])

    def test_provided_zero_statistics_are_valid_data(self):
        fields = self.manual()
        fields.update({k: 0 for k in HISTORY_COUNTS})
        fields["近7日入出账比"] = 0
        result = self.post(fields, history_status=PROVIDED)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertIsNotNone(result.json["模型风险分"])
        self.assertNotEqual(result.json["模拟风险等级"], "数据不完整")

    def test_invalid_values_do_not_enter_assessment(self):
        invalid = [("交易金额", -1), ("交易金额", "NaN"), ("交易金额", "Infinity"),
                   ("近7日夜间交易笔数", 1.5), ("近7日夜间交易笔数", -1),
                   ("交易时间", "2026-02-30 10:00:00"), ("交易时间", "2026-11-05"),
                   ("是否高风险MCC", "未知"), ("手机号可用标识", ""),
                   ("客户ID", {}), ("客户ID", "  "), ("客户年龄", "abc")]
        for key, value in invalid:
            with self.subTest(field=key, value=value), patch.object(web, "run_llm_assess") as assess:
                result = self.post({**self.manual(), key: value})
                self.assertEqual(result.status_code, 400, result.json)
                self.assertIn(key, result.json["field_errors"])
                assess.assert_not_called()

    def test_zero_amount_and_phone_flag_are_not_treated_as_blank(self):
        fields = {**self.manual(), "交易金额": 0, "手机号可用标识": 0}
        self.assertEqual(self.post(fields).status_code, 200)

    def test_inconsistent_windows_are_rejected(self):
        result = self.post({**self.manual(), "近7日夜间交易笔数": 50})
        self.assertEqual(result.status_code, 400)
        self.assertIn("近7日夜间交易笔数", result.json["field_errors"])

    def test_malformed_body_returns_400(self):
        for body in (None, [], 123, {"fields": []}, {"fields": None}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/assess", json=body).status_code, 400)

    def test_custom_fields_reach_existing_pipeline_but_result_labels_do_not(self):
        fields = {**self.manual(), "设备指纹": "new-device", "模拟标签": "正常", "结论": "正常"}
        original = web.run_llm_assess
        with patch.object(web, "run_llm_assess", wraps=original) as assess:
            result = self.post(fields, txn_id=self.records[1].txn_id)
        self.assertEqual(result.status_code, 200)
        submitted = assess.call_args.args[0][0]
        self.assertEqual(submitted["设备指纹"], "new-device")
        self.assertEqual(submitted["交易ID"], fields["交易ID"])
        for key in web.RESULT_FIELDS + ["结论"]:
            self.assertNotIn(key, submitted)

    def test_llm_receives_actual_new_fields_without_preset_labels(self):
        cfg = SimpleNamespace(name="test-model", model="test", display="测试模型", ready=True, llm_batch_workers=1)
        row = {"交易ID": "NEW-TXN-未入库", "模型风险分": 0.7, "模拟风险等级": "中",
               "规则命中数": 1, "模拟处置建议": "加强认证并复核", "模拟标签": "待复核",
               "结论": "人工复核", "依据": "测试输出"}
        with patch.object(web, "get_llm_config", return_value=cfg), \
             patch.object(web, "llm_assess", return_value=([row], "ok")) as llm:
            result = self.post(self.manual())
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json["判定来源"], "大模型")
        payload = llm.call_args.args[0][0]
        self.assertEqual(payload["客户ID"], "NEW-CUSTOMER-未入库")
        for key in web.RESULT_FIELDS:
            self.assertNotIn(key, payload)
        # 相同模型、规则和字段仍可复用既有判定缓存。
        with patch.object(web, "get_llm_config", return_value=cfg), patch.object(web, "llm_assess") as llm:
            cached = self.post(self.manual())
            self.assertEqual(cached.json["缓存命中数"], 1)
            llm.assert_not_called()

    def test_existing_complete_input_cache_is_reused(self):
        fields = {**self.manual(), "交易ID": "LEGACY-CACHED-TXN"}
        cfg = SimpleNamespace(name="cached-model", model="cached-test", display="测试模型", ready=True)
        rules = [{"rule_id": r.rule_id, "priority": r.priority, "name": r.name,
                  "enabled": r.enabled, "params": r.params} for r in self.agent.engine.list_rules()]
        rule_fp = AssessCache.rules_fingerprint(rules, model=cfg.model, profile=cfg.name)
        rule_fp = web.policy_fingerprint(rule_fp)
        row = {"交易ID": fields["交易ID"], "模型风险分": 0.6, "模拟风险等级": "中",
               "规则命中数": 1, "模拟处置建议": "加强认证并复核", "模拟标签": "待复核",
               "结论": "人工复核", "依据": "既有缓存"}
        normalized = validate_single_input(fields, single_input_schema(self.agent)).fields
        normalized.pop(HISTORY_KEY, None)
        web._cache.put(fields["交易ID"], fields["客户ID"], AssessCache.fingerprint(normalized), row, rule_fp)
        with patch.object(web, "get_llm_config", return_value=cfg), patch.object(web, "llm_assess") as llm:
            result = self.post(fields)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["缓存命中数"], 1)
            llm.assert_not_called()

    def test_llm_failure_preserves_local_fallback(self):
        cfg = SimpleNamespace(name="failed-model", model="failure-test", display="测试模型", ready=True, llm_batch_workers=1)
        with patch.object(web, "get_llm_config", return_value=cfg), \
             patch.object(web, "llm_assess", return_value=(None, "测试模拟失败")):
            result = self.post(self.manual())
        self.assertEqual(result.status_code, 200, result.json)
        self.assertFalse(result.json["llm_used"])
        self.assertIsNotNone(result.json["模型风险分"])
        self.assertIn("本地引擎", result.json["判定来源"])

    def test_batch_and_evaluation_routes_still_work(self):
        batch = self.client.post("/api/assess_batch")
        self.assertEqual(batch.status_code, 200)
        self.assertEqual(batch.json["判定笔数"], 72)
        self.assertEqual(self.client.get("/api/evaluate").status_code, 200)
        options = self.client.get("/api/field_options")
        self.assertIn("single_schema", options.json)
        with self.client.get("/static/single_form_validation.js") as script:
            self.assertEqual(script.status_code, 200)


if __name__ == "__main__":
    unittest.main()
