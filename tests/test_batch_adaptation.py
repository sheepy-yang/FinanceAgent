"""新批教师参照校准与原72条回归保护。所有参数变动和缓存均使用临时副本。"""
import copy
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import web_app as web
from agent import llm
from agent.agent import FraudAgent
from agent.data_loader import load_transactions
from agent.self_verify import AssessCache, SelfVerifyEngine


def stage_night_adaptation(agent, path):
    """Pin thresholds on the temporary fixture so night frequency is the deciding rule."""
    config = json.loads(path.read_text(encoding="utf-8"))
    thresholds = {"P1_FUND_FLOW": {"in_out_ratio_min": 2.0},
                  "P2_ONLINE_REGION": {"online_30d": 18, "cross_region_30d": 8},
                  "P2_HIGH_RISK_MCC": {"high_risk_mcc_7d": 3},
                  "P2_NIGHT": {"night_7d": 8, "night_30d": 25}}
    for rule in config["rules"]:
        values = thresholds.get(rule["rule_id"])
        if values:
            rule["params"].update(values)
            agent.update_rule_params(rule["rule_id"], values)
    config.get("meta", {}).get("param_changes", {}).pop("P2_NIGHT.night_7d", None)
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")


class BatchAdaptationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=web.BASE_DIR / ".runtime-tmp")
        self.root = Path(self.temp.name)
        self.cfg = self.root / "rules_config.json"
        self.original_config = web.DEFAULT_CONFIG.read_bytes()
        self.cfg.write_bytes(self.original_config)
        self.agent = FraudAgent(rules_config=self.cfg)
        self.agent.load_decision_config(self.cfg)
        stage_night_adaptation(self.agent, self.cfg)
        self.fixture_config = self.cfg.read_bytes()
        self.records = load_transactions(web.DEFAULT_DATA)
        self.saved = web._agent, web._records, web._records_by_id, web._sv, web._cache
        web._agent, web._records = self.agent, self.records
        web._records_by_id = {r.txn_id:r for r in self.records}
        web._sv = SelfVerifyEngine(self.agent,self.root,self.cfg)
        web._cache = AssessCache(self.root)
        self.model = SimpleNamespace(name="batch-reference-model",model="batch-reference",display="测试大模型",ready=True,llm_batch_workers=1)
        web.app.config["TESTING"] = True
        self.client = web.app.test_client()

    def tearDown(self):
        for owner in (web._cache,web._sv.pool,web._sv.log):
            conn=getattr(owner,"_conn",None)
            if conn:conn.close()
        web._agent,web._records,web._records_by_id,web._sv,web._cache=self.saved
        self.assertEqual(web.DEFAULT_CONFIG.read_bytes(),self.original_config)
        self.temp.cleanup()

    def fields(self,n):
        row=copy.deepcopy(self.records[1].fields)
        row.update({"交易ID":f"BATCH-NEW-{n:04d}","客户ID":f"BATCH-CUSTOMER-{n:04d}",
                    "发卡距今天数":200,"卡片状态":"正常","交易金额":25000+n,
                    "交易渠道":"线上无卡","是否跨区域":"是","是否高风险MCC":"是",
                    "近7日夜间交易笔数":7,"近30日夜间交易笔数":24,
                    "近7日线上交易笔数":5,"近30日线上交易笔数":16,
                    "近7日跨区域笔数":3,"近30日跨区域笔数":7,"近7日高风险MCC笔数":2,
                    "近7日入出账比":1.99,"手机号可用标识":0})
        return row

    def model_result(self,rows,score=.9,level="高",**kwargs):
        conclusion={"高":"电诈风险","中":"人工复核","低":"正常"}[level]
        return [{"交易ID":r["交易ID"],"模型风险分":score,"大模型参考风险等级":level,
                 "大模型参考结论":conclusion,"依据":"独立参考已知案例"} for r in rows],"ok"

    def request(self,rows,side_effect=None):
        with patch.object(web,"get_llm_config",return_value=self.model), \
             patch.object(web,"llm_assess",side_effect=side_effect or self.model_result) as model:
            response=self.client.post("/api/llm_assess",json={"records":rows})
        self.assertEqual(response.status_code,200,response.json)
        return response.json,model

    def test_200_new_rows_drive_real_update_and_keep_72_regression(self):
        result,model=self.request([self.fields(i) for i in range(200)])
        batch=result["adapt_batch"]
        self.assertEqual(batch["analyzed"],200)
        self.assertEqual(batch["regression"]["sample_count"],72)
        self.assertTrue(batch["regression"]["passed"])
        self.assertEqual(batch["regression"]["regressed_ids"],[])
        self.assertEqual(batch["agreement_before"],0)
        self.assertEqual(batch["agreement_after"],1)
        self.assertEqual(model.call_count,34)
        change=batch["adjustments"][0]
        self.assertEqual((change["rule_id"],change["param"],change["old_value"],change["new_value"]),
                         ("P2_NIGHT","night_7d",8,7))
        self.assertEqual(change["rule_name"], self.agent.engine.get_rule("P2_NIGHT").name)
        self.assertEqual(change["evidence_count"], 200)
        self.assertEqual(len(change["evidence_details"]), 5)
        self.assertEqual(change["evidence_details"], change["all_evidence_details"][:5])
        self.assertEqual([row["txn_id"] for row in change["all_evidence_details"]],
                         [f"BATCH-NEW-{i:04d}" for i in range(200)])
        self.assertEqual(change["evidence_details"][0], {
            "txn_id": "BATCH-NEW-0000", "field": "近7日夜间交易笔数", "value": 7,
            "reference_conclusion": "电诈风险", "rule_level_before": "中", "rule_level_after": "高",
        })
        self.assertEqual(web._sv.log.recent_batches()[0]["adjustments"][0]["all_evidence_details"],
                         change["all_evidence_details"])
        self.assertEqual(self.agent.engine.get_rule("P2_NIGHT").params["night_7d"],7)
        config=json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(result["rule_set_version"],config["meta"]["rule_set_version"])
        for row in result["results"]:
            self.assertEqual(row["大模型参考结论"],"电诈风险")
            self.assertEqual(row["调整前规则判定"]["模拟风险等级"],"中")
            self.assertEqual(row["模拟风险等级"],"高")
            self.assertEqual(row["规则命中数"],3)
        text=(self.root/"rules.md").read_text(encoding="utf-8")
        self.assertIn("已知样本回归",text)
        self.assertIn("本批大模型独立参考结论",text)
        archived=web._sv.pool.recent(limit=1)[0]
        self.assertEqual(archived["结论"],"人工复核")  # 调整前规则快照。
        self.assertEqual(archived["大模型参考结论"],"电诈风险")
        self.assertEqual(archived["大模型参考风险分"],.9)

    def test_candidate_with_new_batch_gain_is_rejected_if_known_case_regresses(self):
        base=self.agent.reference_samples
        guard_fields=self.fields(999)
        class GuardLibrary:
            def __getattr__(self,name):return getattr(base,name)
            def labeled_feedback(self):
                cases=base.labeled_feedback()
                cases[0]={"交易ID":guard_fields["交易ID"],"fields":guard_fields,"结论":"人工复核"}
                return cases
        self.agent.reference_samples=GuardLibrary()
        result,_=self.request([self.fields(i) for i in range(6)])
        batch=result["adapt_batch"]
        self.assertEqual(batch["analyzed"],6)
        self.assertEqual(batch["adjustments"],[])
        self.assertTrue(batch["regression"]["passed"])
        self.assertTrue(batch["rejected"])
        self.assertTrue(any(guard_fields["交易ID"] in r["regressed_ids"] for r in batch["rejected"]))
        self.assertEqual(self.agent.engine.get_rule("P2_NIGHT").params["night_7d"],8)
        self.assertTrue(all(r["模拟风险等级"]=="中" for r in result["results"]))

    def test_excel_csv_import_200_uses_new_batch_and_returns_post_update_results(self):
        buffer=io.StringIO()
        columns=list(self.records[0].fields)
        writer=csv.DictWriter(buffer,fieldnames=columns)
        writer.writeheader()
        for i in range(200):
            row=self.fields(i)
            for key in web.RESULT_FIELDS:row[key]=""
            writer.writerow(row)
        with patch.object(web,"get_llm_config",return_value=self.model), \
             patch.object(web,"llm_assess",side_effect=self.model_result):
            response=self.client.post("/api/assess_import",data={"file":(io.BytesIO(buffer.getvalue().encode("utf-8")),"new-200.csv")},
                                      content_type="multipart/form-data")
        self.assertEqual(response.status_code,200,response.json)
        result=response.json
        self.assertEqual(result["有效记录"],200)
        self.assertEqual(result["adapt_batch"]["analyzed"],200)
        self.assertEqual(result["adapt_batch"]["regression"]["sample_count"],72)
        changes = result["adapt_batch"]["adjustments"]
        self.assertEqual(changes[0]["evidence_details"][0]["txn_id"], "BATCH-NEW-0000")
        context = self.client.get(f"/api/context/{response.headers['X-Context-Run-ID']}").json
        self.assertEqual(context["batches"]["runtime"]["rule_update"]["adjustments"], changes)
        self.assertTrue(any(event["kind"] == "rules_updated" for event in context["events"]))
        self.assertTrue(all(row["模拟风险等级"]=="高" for row in result["结果"]))

    def test_single_model_assessment_explains_insufficient_samples(self):
        with patch.object(web, "get_llm_config", return_value=self.model), \
             patch.object(web, "llm_assess", side_effect=self.model_result):
            response = self.client.post("/api/assess", json={"fields": self.fields(0)})
        self.assertEqual(response.status_code, 200, response.json)
        batch = response.json["adapt_batch"]
        self.assertEqual(batch["status"], "样本量不足")
        self.assertEqual(batch["adjustments"], [])
        self.assertEqual(batch["version_before"], batch["version_after"])
        self.assertEqual(self.cfg.read_bytes(), self.fixture_config)
        context = self.client.get(f"/api/context/{response.headers['X-Context-Run-ID']}").json
        self.assertIsNone(context["batches"]["runtime"]["rule_update"])
        self.assertFalse(any(event["kind"] == "rules_updated" for event in context["events"]))

    def test_no_improvement_leaves_rules_unchanged(self):
        result,_=self.request([self.fields(i) for i in range(12)],
                              lambda rows,**kw:self.model_result(rows,score=.6,level="中"))
        self.assertEqual(result["adapt_batch"]["analyzed"],12)
        self.assertEqual(result["adapt_batch"]["agreement_before"],1)
        self.assertEqual(result["adapt_batch"]["adjustments"],[])
        self.assertEqual(self.cfg.read_bytes(),self.fixture_config)

    def test_cached_batch_reuses_reference_without_recalibration(self):
        rows=[self.fields(i) for i in range(12)]
        self.request(rows,lambda rows,**kw:self.model_result(rows,score=.6,level="中"))
        count=web._sv.pool.count()
        result,model=self.request(rows)
        self.assertEqual(result["缓存命中数"],12)
        self.assertIsNone(result["adapt_batch"])
        self.assertEqual(web._sv.pool.count(),count)
        model.assert_not_called()
        self.assertEqual(result["results"][0]["大模型参考结论"],"人工复核")

    def test_fallback_rows_are_excluded_from_teacher_reference(self):
        def partial(rows,**kwargs):
            if rows[0]["交易ID"]=="BATCH-NEW-0000":return self.model_result(rows)
            return None,"测试失败"
        result,_=self.request([self.fields(i) for i in range(12)],partial)
        self.assertEqual(result["adapt_batch"]["analyzed"],6)
        self.assertEqual(result["adapt_batch"]["excluded_count"],6)
        self.assertTrue(all(row["大模型参考结论"] is None for row in result["results"][6:]))

    def test_final_rule_conclusion_cannot_be_used_as_teacher(self):
        old={"fields":self.fields(1),"判定来源":"大模型","结论":"电诈风险","模型风险分":.9}
        with patch("agent.self_verify._search_params") as search:
            batch=web._sv.adapt(samples=[old]*6)[0]
        self.assertEqual(batch["analyzed"],0)
        self.assertEqual(batch["excluded_count"],6)
        search.assert_not_called()

    def test_model_reference_is_never_derived_from_score_only_output(self):
        raw=llm.parse_assess_response('[{"交易ID":"T","模型风险分":0.6}]',["T"])
        self.assertEqual(llm.reference_opinion(raw[0]),(None,None))
        cfg=SimpleNamespace(name="mock",ready=True)
        with patch.object(llm,"get_llm_config",return_value=cfg), \
             patch.object(llm,"call_chat_completions",return_value='[{"交易ID":"T","模型风险分":0.6}]'):
            rows,status=llm.llm_assess([{**self.fields(1),"交易ID":"T"}])
        self.assertIsNone(rows)
        self.assertIn("独立参考结论",status)

    def test_user_reference_columns_are_not_sent_as_model_answers(self):
        original=self.fields(1)
        original.update({"参考结论":"正常","大模型参考风险等级":"低","大模型参考结论":"正常"})
        clean=web._strip_result_fields(original)
        for key in ("参考结论","大模型参考风险等级","大模型参考结论",*web.RESULT_FIELDS):
            self.assertNotIn(key,clean)


if __name__=="__main__":unittest.main()
