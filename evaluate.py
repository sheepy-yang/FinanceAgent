"""evaluate.py：模型评估验证。

以样本数据中"模型风险分"列至"模拟标签"列为验证依据，对比 Agent 输出：
- 风险等级 vs 模拟风险等级
- 处置建议 vs 模拟处置建议
- 输出标签 vs 模拟标签
- 命中规则数 vs 模拟规则命中数
标红"未选择类别"样本不参与类别验证（仅输出规则与风险分）。

用法：
    python evaluate.py [--data data/模拟信用卡用户交易数据.xlsx]
                       [--config config/rules_config.json]
                       [--outdir output]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from agent.agent import FraudAgent
from agent.data_loader import load_transactions

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = BASE_DIR / "data" / "模拟信用卡用户交易数据.xlsx"
DEFAULT_CONFIG = BASE_DIR / "config" / "rules_config.json"
DEFAULT_OUTDIR = BASE_DIR / "output"


def _acc(actual_list, sim_list, names) -> dict:
    total = len(actual_list)
    correct = sum(1 for a, s in zip(actual_list, sim_list) if a == s)
    matrix = Counter((a, s) for a, s in zip(actual_list, sim_list) if a != s)
    return {
        "维度": names,
        "样本数": total,
        "一致数": correct,
        "一致率": round(correct / total, 4) if total else 0.0,
        "不一致明细(前10)": [{"Agent": str(a), "模拟": str(s), "次数": n} for (a, s), n in matrix.most_common(10)],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="信用卡欺诈监测 Agent 模型评估验证")
    parser.add_argument("--data", default=str(DEFAULT_DATA))
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--outdir", default=str(DEFAULT_OUTDIR))
    args = parser.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    records = load_transactions(args.data)
    agent = FraudAgent(rules_config=args.config)
    agent.load_decision_config(args.config)
    results = agent.assess_batch(records)

    manual = [r for r in results if r.simulated_risk_level in {"高", "中", "低"}]
    unselected = [r for r in results if r.source_label == "未选择类别(标红)"]

    print("=" * 70)
    print("模型评估验证（依据：模型风险分 → 模拟标签）")
    print("=" * 70)
    print(f"总样本 {len(results)} 笔 | 手动输入(参与类别验证) {len(manual)} 笔 | "
          f"标红未选择类别(仅规则与风险分输出) {len(unselected)} 笔")

    metrics: list[dict] = []

    # 手动输入样本的风险等级验证
    if manual:
        metrics.append(
            _acc(
                [r.risk_level for r in manual],
                [r.simulated_risk_level for r in manual],
                "风险等级(已知样本)",
            )
        )
        metrics.append(
            _acc(
                [r.disposal_suggestion for r in manual],
                [r.simulated_disposal for r in manual],
                "处置建议(已知样本)",
            )
        )
        metrics.append(
            _acc(
                [r.simulated_label for r in manual],
                [r.simulated_label_col for r in manual],
                "输出标签(已知样本)",
            )
        )
        metrics.append(
            _acc(
                [r.hit_rule_count for r in manual],
                [r.simulated_hit_count for r in manual],
                "命中规则数(已知样本)",
            )
        )

    # 标红未选择类别：仅输出规则命中与风险分（不纳入类别验证）
    unselected_stats = {
        "维度": "标红未选择类别样本规则命中分布",
        "样本数": len(unselected),
        "命中规则数分布": dict(Counter(r.hit_rule_count for r in unselected)),
        "风险等级分布": dict(Counter(r.risk_level for r in unselected)),
        "说明": "按需求仅做规则命中与风险分输出，不参与类别验证",
    }
    metrics.append(unselected_stats)

    for m in metrics:
        print()
        for k, v in m.items():
            if k == "不一致明细(前10)" and v:
                print(f"  {k}:")
                for item in v:
                    print(f"    Agent={item['Agent']} vs 模拟={item['模拟']} x{item['次数']}")
            else:
                print(f"  {k}: {v}")

    report = {
        "评估依据": "样本数据'模型风险分'列至'模拟标签'列",
        "样本构成": {
            "总样本": len(results),
            "手动输入": len(manual),
            "已知样本": len(manual),
            "标红未选择类别": len(unselected),
        },
        "指标": metrics,
    }
    report_path = outdir / "evaluation_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n评估报告已写入: {report_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
