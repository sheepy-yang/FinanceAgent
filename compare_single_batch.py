"""一次性验证：单笔口径(generate_score=True) vs 批量口径(generate_score=False) 是否完全一致。"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent.agent import FraudAgent
from agent.data_loader import load_transactions

CFG = ROOT / "config" / "rules_config.json"
EXCEL = ROOT / "data" / "模拟信用卡用户交易数据.xlsx"

agent = FraudAgent(rules_config=CFG)
agent.load_decision_config(CFG)
records = load_transactions(EXCEL)

FIELDS = ["命中规则数", "风险等级", "处置建议", "输出标签"]
diff_rows = []
score_diff = {k: 0 for k in ["同分", "同区间", "异区间"]}
hit_rule_diff = []
same_cnt = 0
for rec in records:
    r_b = agent.assess(rec, generate_score=False)  # 批量口径
    r_s = agent.assess(rec, generate_score=True)   # 单笔口径

    # 1) 命中规则清单一致性（规则ID集合）
    ids_b = {h["rule_id"] for h in r_b.hit_rules}
    ids_s = {h["rule_id"] for h in r_s.hit_rules}
    if ids_b != ids_s:
        hit_rule_diff.append(
            (rec.txn_id, sorted(ids_b), sorted(ids_s))
        )

    # 2) 四个判定字段一致性
    diffs = {}
    for f in FIELDS:
        vb = getattr(r_b, "hit_rule_count" if f == "命中规则数" else f.replace("输出标签", "simulated_label").replace("风险等级", "risk_level").replace("处置建议", "disposal_suggestion"))
        vs = getattr(r_s, "hit_rule_count" if f == "命中规则数" else f.replace("输出标签", "simulated_label").replace("风险等级", "risk_level").replace("处置建议", "disposal_suggestion"))
        if vb != vs:
            diffs[f] = (vb, vs)
    if diffs:
        diff_rows.append((rec.txn_id, diffs))
    else:
        same_cnt += 1

    # 3) 分数：同分 / 同等级区间 / 异区间
    sb, ss = r_b.model_score, r_s.model_score
    if sb == ss:
        score_diff["同分"] += 1
    else:
        def band(x):
            if x is None:
                return "NA"
            if x >= 0.80:
                return "高"
            if x >= 0.40:
                return "中"
            return "低"
        score_diff["同区间" if band(sb) == band(ss) else "异区间"] += 1

print(f"总样本 {len(records)} 笔（手动 54 / 标红 18）")
print(f"[A] 命中规则清单不一致: {len(hit_rule_diff)} 笔")
for t, ib, is_ in hit_rule_diff:
    print("    ", t, "批量:", ib, " 单笔:", is_)
print(f"[B] 四个判定字段(命中数/等级/建议/标签)全部一致: {same_cnt}/{len(records)} 笔")
for t, d in diff_rows:
    print("    ", t, d)
print(f"[C] 模型风险分: 同分 {score_diff['同分']} 笔, 仅数值不同但同等级区间 {score_diff['同区间']} 笔, 跨区间 {score_diff['异区间']} 笔")
print(f"[D] 单笔分数区间异常(min/max by 等级):")
import collections
agg = collections.defaultdict(list)
for rec in records:
    r_s = agent.assess(rec, generate_score=True)
    agg[r_s.risk_level].append(r_s.model_score or 0)
for lv in ["高", "中", "低", "数据不完整"]:
    if lv in agg:
        vals = agg[lv]
        print(f"    {lv}: n={len(vals)} min={min(vals)} max={max(vals)}")