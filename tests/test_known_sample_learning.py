"""已知样本参考学习、分数契约和规则最终决策的回归。"""
import json
import math
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

import test_single_assess as fixtures
import web_app as web
from agent import llm
from agent.known_samples import default_library
from agent.features import FeatureSnapshot


class KnownSampleTests(unittest.TestCase):
    def setUp(self):
        self.library = default_library()

    def test_all_72_are_labeled_including_18_red_high_risk(self):
        self.assertEqual(len(self.library.records), 72)
        self.assertEqual(Counter(r.simulated_risk_level for r in self.library.records), {"高":18,"中":18,"低":36})
        self.assertTrue(all(r.source_label == "已知样本" and not r.is_unselected for r in self.library.records))

    def test_reference_context_excludes_own_and_all_query_answers(self):
        queries = self.library.records[:2]
        context = self.library.context([r.fields for r in queries])
        self.assertEqual(context["已知样本总数"], 72)
        self.assertEqual(context["可用参考样本数"], 70)
        for query in context["逐笔参考"]:
            self.assertEqual(len(query["相似已知案例"]), 8)
            for example in query["相似已知案例"]:
                self.assertNotIn(example["参考交易ID"], {r.txn_id for r in queries})
                self.assertIn("已知模型风险分", example)
                self.assertNotIn("模型风险分", example["输入特征"])

    def test_new_id_with_identical_features_does_not_retrieve_own_answer(self):
        original = self.library.records[0]
        fields = {**original.fields, "交易ID":"NEW-ID-COPY", "客户ID":"NEW-CUSTOMER"}
        context = self.library.context([fields])
        self.assertNotIn(original.txn_id, [r["参考交易ID"] for r in context["逐笔参考"][0]["相似已知案例"]])

    def test_reference_scores_exist_without_handwritten_rule_bonuses(self):
        for rec in self.library.records:
            score = self.library.estimate(FeatureSnapshot.from_record_fields(rec.fields))
            self.assertTrue(math.isfinite(score) and 0.03 <= score <= 0.98)

    def test_prompt_uses_known_inputs_and_targets_not_prediction_feedback(self):
        query = self.library.records[0].fields
        context = self.library.context([query])
        prompt = llm.build_assess_prompt([web._strip_result_fields(query)], history=[{"结论":"UNVERIFIED-FEEDBACK"}], known_samples=context)
        self.assertIn('"已知样本总数": 72', prompt)
        self.assertIn("已知模型风险分", prompt)
        self.assertIn("不是用户必填输入", prompt)
        self.assertNotIn("UNVERIFIED-FEEDBACK", prompt)

    def test_invalid_scores_are_not_clamped_or_defaulted_to_zero(self):
        for value in (None, "", "未知", "NaN", "Infinity", -1, 1.5, True):
            with self.subTest(value=value):
                self.assertIsNone(llm.parse_assess_response(json.dumps([{"交易ID":"NEW", "模型风险分":value}]), ["NEW"]))
        self.assertIsNone(llm.parse_assess_response('[{"交易ID":"NEW","模型风险分":0,"模拟风险等级":"数据不完整"}]', ["NEW"]))
        self.assertIsNone(llm.parse_assess_response('[{"交易ID":"OTHER","模型风险分":0.5}]', ["NEW"]))
        self.assertIsNone(llm.parse_assess_response('[]', ["NEW"]))

    def test_score_only_output_is_accepted(self):
        result = llm.parse_assess_response('[{"交易ID":"NEW","模型风险分":0.62,"依据":"参考已知案例"}]', ["NEW"])
        self.assertEqual(result[0]["模型风险分"], 0.62)


class KnownPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.SingleAssessTests.setUpClass()
        cls.client = fixtures.SingleAssessTests.client
        cls.agent = fixtures.SingleAssessTests.agent

    @classmethod
    def tearDownClass(cls):
        fixtures.SingleAssessTests.tearDownClass()

    def test_llm_score_is_used_but_rules_decide_level_actions_and_hit_count(self):
        fields = {**self.agent.reference_samples.records[0].fields, "交易ID":"NEW-RULE-AUTHORITY", "客户ID":"NEW"}
        cfg = SimpleNamespace(name="mock-reference", model="mock", display="测试模型", ready=True, llm_batch_workers=1)
        row = {"交易ID":fields["交易ID"], "模型风险分":0.12,"模拟风险等级":"低", "规则命中数":999,
               "模拟处置建议":"正常放行", "模拟标签":"正常", "结论":"正常", "依据":"参考案例评分"}
        with patch.object(web, "get_llm_config", return_value=cfg), \
             patch.object(web, "llm_assess", return_value=([row], "ok")) as model, \
             patch.object(web._sv, "adapt", return_value=[]):
            result = self.client.post("/api/assess", json={"fields":fields})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json["模型风险分"], 0.12)  # 不按等级反向抬分。
        self.assertEqual(result.json["模拟风险等级"], "高")  # 实际命中P1组合。
        self.assertEqual(result.json["模拟处置建议"], "人工复核并维持管控")
        self.assertNotEqual(result.json["规则命中数"], 999)
        self.assertEqual(result.json["样本学习信息"]["已知样本总数"], 72)
        self.assertEqual(model.call_args.kwargs["known_samples"]["已知样本总数"], 72)

    def test_new_input_labels_cannot_change_reference_prediction(self):
        original = self.agent.reference_samples.records[0]
        a = web._build_record({**original.fields, "模型风险分":0, "模拟标签":"正常"})
        b = web._build_record({**original.fields, "模型风险分":1, "模拟标签":"疑似欺诈"})
        self.assertEqual(self.agent.assess(a).model_score, self.agent.assess(b).model_score)

    def test_old_feedback_is_not_used_as_independent_model_reference(self):
        with patch("agent.self_verify._search_params") as search, \
             patch("agent.self_verify._llm_suggest") as suggest:
            report = web._sv.adapt(samples=[{"结论":"正常", "fields": {}}])
        self.assertEqual(report[0]["analyzed"], 0)
        self.assertEqual(report[0]["regression"]["sample_count"], 72)
        self.assertEqual(report[0]["reference_source"], "本批大模型独立参考结论")
        search.assert_not_called()
        suggest.assert_not_called()

    def test_all_72_participate_in_evaluation(self):
        result = self.client.get("/api/evaluate")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["样本构成"]["手动输入"], 72)


if __name__ == "__main__":
    unittest.main()
