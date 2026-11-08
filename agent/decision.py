"""决策编排：结合规则命中、模型风险分与输出映射生成风险等级、处置建议与模拟标签。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .rules import RuleResult

HARD_RULES = {"P0_BLACKLIST", "P0_DATA_QUALITY"}
STRENGTHEN_RULES = {"P1_RISK_COMBO", "P1_FUND_FLOW"}
ENHANCE_RULES = STRENGTHEN_RULES | {"P2_NIGHT", "P2_ONLINE_REGION", "P2_HIGH_RISK_MCC"}


@dataclass
class DecisionOutput:
    risk_level: str  # 高 / 中 / 低 / 数据不完整
    disposal_suggestion: str
    simulated_label: str
    summary: str = ""


def decide_risk_level(
    model_score: float | None,
    rule_results: list[RuleResult],
    risk_config: dict[str, Any],
    output_mapping: dict[str, dict[str, str]],
) -> DecisionOutput:
    """依据《规则逻辑》第 5 节风险分层逻辑编排决策。"""
    hit_ids = {r.rule_id for r in rule_results if r.hit}
    high_cfg = risk_config.get("high", {})
    high_score = float(high_cfg.get("score_threshold", 0.80))
    mid_cfg = risk_config.get("mid", {})
    mid_low = float(mid_cfg.get("score_low", 0.40))
    mid_high = float(mid_cfg.get("score_high", 0.80))
    data_incomplete = "P0_DATA_QUALITY" in hit_ids or model_score is None

    if data_incomplete:
        risk_level = "数据不完整"
    elif "P0_BLACKLIST" in hit_ids or "P1_RISK_COMBO" in hit_ids:
        # P0 硬约束或高风险组合规则命中 → 高风险
        risk_level = "高"
    elif model_score is not None and model_score >= high_score and (hit_ids & ENHANCE_RULES):
        # 模型分 >= 0.80 且命中强化规则 → 高风险
        risk_level = "高"
    elif model_score is not None and mid_low <= model_score < mid_high and (hit_ids & ENHANCE_RULES):
        # 模型分在 0.40-0.80 且至少命中一项增强规则 → 中风险
        risk_level = "中"
    elif model_score is not None and model_score < mid_low:
        # 模型低分，未命中硬规则 → 低风险
        risk_level = "低"
    else:
        # 规则风险与模型结论不一致等情况，稳妥取中风险复核
        risk_level = "中"

    disposal = output_mapping.get("disposal_suggestion", {}).get(risk_level, risk_level)
    label = output_mapping.get("simulated_label", {}).get(risk_level, risk_level)

    summary = build_summary(risk_level, model_score, hit_ids)
    return DecisionOutput(risk_level, disposal, label, summary)


def build_summary(risk_level: str, model_score: float | None, hit_ids: set[str]) -> str:
    score_txt = f"{model_score:.2f}" if model_score is not None else "不可用"
    if risk_level == "数据不完整":
        return f"模型分{score_txt}，关键数据缺失，转人工核验"
    hit_txt = "、".join(sorted(hit_ids)) if hit_ids else "无"
    return f"模型分{score_txt}，命中规则[{hit_txt}]，风险等级{risk_level}"