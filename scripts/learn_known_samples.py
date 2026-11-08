"""准备已知样本参考库、回测参考估分，并可按已知标签校准白名单规则参数。"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent.agent import FraudAgent
from agent.known_samples import DEFAULT_SOURCE, KnownSampleLibrary
from agent.data_loader import load_transactions
from agent.self_verify import SelfVerifyEngine


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--config", type=Path, default=ROOT / "config/rules_config.json")
    parser.add_argument("--apply-rules", action="store_true")
    args = parser.parse_args()
    records = load_transactions(args.data)
    library = KnownSampleLibrary(records)
    agent = FraudAgent(rules_config=args.config)
    agent.reference_samples = library
    agent.load_decision_config(args.config)

    def metrics():
        predicted = agent.assess_batch(records)
        return {
            "已知样本数": len(records),
            "风险等级一致数": sum(p.risk_level == r.simulated_risk_level for r,p in zip(records,predicted)),
            "风险等级一致率": round(sum(p.risk_level == r.simulated_risk_level for r,p in zip(records,predicted))/len(records),4),
            "风险分平均绝对误差": round(sum(abs(p.model_score-r.model_score) for r,p in zip(records,predicted))/len(records),4),
            "逐笔结果": [{"交易ID": r.txn_id, "参考分": r.model_score, "预测参考分": p.model_score,
                         "已知等级": r.simulated_risk_level, "规则判定等级": p.risk_level,
                         "实际命中数": p.hit_rule_count, "样本参考命中数": r.simulated_hit_count}
                        for r,p in zip(records,predicted)],
        }

    before = metrics()
    adjustments = []
    if args.apply_rules:
        sv = SelfVerifyEngine(agent, ROOT, args.config)
        adjustments = sv.adapt(trigger="72条已知样本规则校准", meta={"reference_mode":"known", "model":"相似已知样本参考分", "new":0, "cached":0, "total":len(records)})
    report = {"方法":"已知样本检索参考学习；未微调大模型权重", "源文件":str(args.data),
              "样本库版本":library.version, "已知标签分布":dict(Counter(r.simulated_risk_level for r in records)),
              "评分依据":"每笔排除自身及完全相同特征案例，取相似已知样本的加权参考分；不调用真实大模型",
              "评估边界":"固定72条参考库的留一案例回测；校准使用同一已知标签集，不能作为独立新交易准确率",
              "校准前":before, "规则校准":adjustments, "校准后":metrics()}
    output = ROOT / "output/known_sample_learning.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2), encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({"样本数":len(records), "标签分布":report["已知标签分布"],
                      "校准前等级一致率":before["风险等级一致率"],
                      "校准后等级一致率":report["校准后"]["风险等级一致率"],
                      "风险分平均绝对误差":report["校准后"]["风险分平均绝对误差"],
                      "报告":str(output)},ensure_ascii=False))


if __name__ == "__main__":
    main()
