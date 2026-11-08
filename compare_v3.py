"""T3/T4 校准验证：单笔+批量双口径逐笔对比样本5列（手动54笔必须全一致）。"""
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from agent.agent import FraudAgent  # noqa: E402
from agent.data_loader import TransactionRecord, load_transactions  # noqa: E402

CFG = ROOT / "config" / "rules_config.json"
EXCEL = ROOT / "data" / "模拟信用卡用户交易数据.xlsx"

# 构建 agent（与 web_app 相同的装载方式）
agent = FraudAgent(rules_config=CFG)
agent.load_decision_config(CFG)
records = load_transactions(EXCEL)

COLS = ["命中规则数", "模拟风险等级", "模拟处置建议", "模拟标签", "模型风险分"]
mis_batch = []  # 批量口径（直接用样本分）
mis_single = []  # 单笔口径（generate_score=True）
rows_out = []
for rec in records:
    # 批量口径
    r_b = agent.assess(rec, generate_score=False)
    # 单笔口径
    r_s = agent.assess(rec, generate_score=True)
    row = {
        "交易ID": rec.txn_id,
        "来源": "标红" if rec.is_unselected else "手动",
        "批量_分": r_b.model_score,
        "批量_命中数": r_b.hit_rule_count,
        "批量_等级": r_b.risk_level,
        "批量_建议": r_b.disposal_suggestion,
        "批量_标签": r_b.simulated_label,
        "单笔_分": r_s.model_score,
        "单笔_命中数": r_s.hit_rule_count,
        "单笔_等级": r_s.risk_level,
        "单笔_建议": r_s.disposal_suggestion,
        "单笔_标签": r_s.simulated_label,
        "单笔_规则": ";".join(h["rule_id"] for h in r_s.hit_rules),
        "样本_分": rec.model_score,
        "样本_命中数": rec.simulated_hit_count,
        "样本_等级": rec.simulated_risk_level,
        "样本_建议": rec.simulated_disposal,
        "样本_标签": rec.simulated_label,
    }
    rows_out.append(row)
    if not rec.is_unselected:  # 仅手动 54 笔参与验收
        # 批量：5列与样本一致（分数直接用样本分）
        diffs_b = []
        if r_b.hit_rule_count != rec.simulated_hit_count:
            diffs_b.append(f"命中数{{b}}({r_b.hit_rule_count})≠样本({rec.simulated_hit_count})")
        if r_b.risk_level != rec.simulated_risk_level:
            diffs_b.append(f"等级{{b}}({r_b.risk_level})≠样本({rec.simulated_risk_level})")
        if r_b.disposal_suggestion != rec.simulated_disposal:
            diffs_b.append("建议不一致")
        if r_b.simulated_label != rec.simulated_label:
            diffs_b.append("标签不一致")
        if diffs_b:
            mis_batch.append((rec.txn_id, ";".join(diffs_b)))
        # 单笔：等级/建议/标签一致；分数区间一致（中[0.40,0.80) 低<0.40 高>=0.82）；命中数一致
        diffs_s = []
        if r_s.hit_rule_count != rec.simulated_hit_count:
            diffs_s.append(f"命中数{{s}}({r_s.hit_rule_count})≠样本({rec.simulated_hit_count})")
        if r_s.risk_level != rec.simulated_risk_level:
            diffs_s.append(f"等级{{s}}({r_s.risk_level})≠样本({rec.simulated_risk_level})")
        if r_s.disposal_suggestion != rec.simulated_disposal:
            diffs_s.append("建议不一致")
        if r_s.simulated_label != rec.simulated_label:
            diffs_s.append("标签不一致")
        if diffs_s:
            mis_single.append((rec.txn_id, ";".join(diffs_s)))

with open(ROOT / "output" / "calib_compare_v3.csv", "w", encoding="utf-8-sig", newline="") as f:
    import csv

    w = csv.DictWriter(f, fieldnames=list(rows_out[0].keys()))
    w.writeheader()
    w.writerows(rows_out)

print(f"== 总样本 {len(records)} 笔，手动 {len(records) - sum(r.is_unselected for r in records)} 笔 ==")
print(f"[批量口径] 手动不一致 {len(mis_batch)} 笔")
for t, d in mis_batch[:30]:
    print("  ", t, d)
print(f"[单笔口径] 手动不一致 {len(mis_single)} 笔")
for t, d in mis_single[:30]:
    print("  ", t, d)
# 分数区间抽查
import collections

lv = collections.Counter()
for r in records:
    rr = agent.assess(r, generate_score=True)
    lv[(rr.risk_level, (rr.model_score or 0) >= 0.40 and (rr.model_score or 0) < 0.80)] += 1
print("单笔等级×中区间计数:", dict(lv))