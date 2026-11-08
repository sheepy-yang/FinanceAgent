"""FraudAgent 主入口：串联数据加载、特征计算、规则判定与决策编排。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .data_loader import TransactionRecord
from .decision import DecisionOutput, decide_risk_level
from .features import FeatureSnapshot
from .rules import Rule, RuleEngine, RuleResult
from .known_samples import default_library

_UNSET = object()

# 计入"命中规则数"的规则类型（风险提示类）；低风险恢复规则属于通过/恢复建议，不计入命中数
HIT_COUNT_EXCLUDED = {"P3_LOW_RECOVERY"}


@dataclass
class AssessmentResult:
    """单个用户（交易）的完整判定结果。"""

    txn_id: str
    customer_id: str
    source_label: str  # 未选择类别(标红) / 手动输入
    model_score: float | None
    features: dict[str, Any]
    rule_results: list[RuleResult]
    sample_model_score: float | None = None  # 样本/输入中的模型风险分，仅作验证依据对照
    hit_rules: list[dict[str, str]] = field(default_factory=list)
    risk_level: str = ""
    disposal_suggestion: str = ""
    simulated_label: str = ""
    hit_rule_count: int = 0
    summary: str = ""
    simulated_hit_count: int | None = None
    simulated_risk_level: str | None = None
    simulated_disposal: str | None = None
    simulated_label_col: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "交易ID": self.txn_id,
            "客户ID": self.customer_id,
            "样本来源": self.source_label,
            "模型风险分": self.model_score,
            "样本模型风险分": self.sample_model_score,
            "命中规则数": self.hit_rule_count,
            "风险等级": self.risk_level,
            "处置建议": self.disposal_suggestion,
            "输出标签": self.simulated_label,
            "命中规则清单": self.hit_rules,
            "判定摘要": self.summary,
            "模拟命中数": self.simulated_hit_count,
            "模拟风险等级": self.simulated_risk_level,
            "模拟处置建议": self.simulated_disposal,
            "模拟标签": self.simulated_label_col,
        }


class FraudAgent:
    """信用卡欺诈监测 Agent。

    特性：
    - 以 P0/P1/P2/P3 分级业务规则为核心进行判定；
    - 规则支持在判断过程中动态更新（阈值/启停/增删）；
    - 每个被判断用户输出命中的规则清单。
    """

    def __init__(
        self,
        rules_config: str | Path | None = None,
        rules: list[Rule] | None = None,
    ) -> None:
        self.reference_samples = default_library()
        if rules is not None:
            self.engine = RuleEngine(rules)
        elif rules_config is not None:
            self.engine = RuleEngine.from_config(rules_config)
        else:
            self.engine = RuleEngine()
        self.risk_config: dict[str, Any] = {
            "high": {"score_threshold": 0.80},
            "mid": {"score_low": 0.40, "score_high": 0.80},
            "low": {"score_max": 0.40},
        }
        self.output_mapping: dict[str, dict[str, str]] = {
            "disposal_suggestion": {},
            "simulated_label": {},
        }

    #
    # 规则动态更新接口（可在判断过程中调用）
    #
    def update_rule_param(self, rule_id: str, key: str, value: Any) -> bool:
        return self.engine.update_rule_param(rule_id, key, value)

    def update_rule_params(self, rule_id: str, updates: dict[str, Any]) -> bool:
        return self.engine.update_rule_params(rule_id, updates)

    def set_rule_enabled(self, rule_id: str, enabled: bool) -> bool:
        return self.engine.set_rule_enabled(rule_id, enabled)

    def add_rule(self, rule: Rule) -> None:
        self.engine.add_rule(rule)

    def remove_rule(self, rule_id: str) -> bool:
        return self.engine.remove_rule(rule_id)

    def rename_rule(self, rule_id: str, name: str) -> bool:
        return self.engine.rename_rule(rule_id, name)

    def configure_decision(self, risk_config: dict[str, Any], output_mapping: dict[str, dict[str, str]]) -> None:
        self.risk_config = risk_config
        self.output_mapping = output_mapping

    def load_decision_config(self, path: str | Path) -> None:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        self.risk_config = cfg.get("risk_level_config", self.risk_config)
        self.output_mapping = cfg.get("output_mapping", self.output_mapping)

    #
    # 判定主流程
    #
    def assess(
        self, record: TransactionRecord, generate_score: bool = False, *, score_override: Any = _UNSET
    ) -> AssessmentResult:
        """对一笔交易/一个用户执行完整判定。

        分数由已知样本参考生成，或由大模型参考评分显式传入score_override。
        generate_score参数保留兼容；输入中的模型分仅作验证对照，不能参与预测。
        """
        features = self.features_of_fields(record.fields)
        if score_override is not _UNSET:
            import math
            valid_score = isinstance(score_override, (int, float)) and not isinstance(score_override, bool) and math.isfinite(score_override) and 0 <= score_override <= 1
            model_score_used = None if features.missing_fields or not valid_score else score_override
            results = self.engine.evaluate(features, model_score_used)
        else:
            model_score_used, results = self._assess_generated(features)

        hit = [r for r in results if r.hit]
        hit_rules = [
            {"rule_id": r.rule_id, "priority": r.priority, "name": r.name, "reason": r.reason}
            for r in hit
        ]
        decision: DecisionOutput = decide_risk_level(
            model_score_used, results, self.risk_config, self.output_mapping
        )
        # 风险分来自样本参考/大模型评分，不能根据最终等级反向改写分数。
        final_score = model_score_used
        hit_count = len(
            [
                r
                for r in hit
                if r.rule_id not in HIT_COUNT_EXCLUDED
            ]
        )
        return AssessmentResult(
            txn_id=record.txn_id,
            customer_id=record.customer_id,
            source_label=record.source_label,
            model_score=final_score,
            sample_model_score=record.model_score,
            features=features.as_dict(),
            rule_results=results,
            hit_rules=hit_rules,
            risk_level=decision.risk_level,
            disposal_suggestion=decision.disposal_suggestion,
            simulated_label=decision.simulated_label,
            hit_rule_count=hit_count,
            summary=decision.summary,
            simulated_hit_count=record.simulated_hit_count,
            simulated_risk_level=record.simulated_risk_level,
            simulated_disposal=record.simulated_disposal,
            simulated_label_col=record.simulated_label,
        )

    def features_of_fields(self, fields: dict[str, Any]) -> FeatureSnapshot:
        from .input_contract import blank
        from .single_input import single_input_schema, validate_single_input
        features = FeatureSnapshot.from_record_fields(fields)
        checked = validate_single_input(fields, single_input_schema(self))
        features.missing_fields.extend(checked.errors)
        features.missing_fields.extend(checked.unavailable)
        quality = self.engine.get_rule("P0_DATA_QUALITY")
        if quality and quality.enabled:
            features.missing_fields.extend(name for name in quality.params.get("required_fields", [])
                                           if blank(features.raw_fields.get(name)))
            if quality.params.get("time_window_check", True):
                features.missing_fields.extend(features.window_errors)
        features.missing_fields = list(dict.fromkeys(features.missing_fields))
        return features

    def _assess_generated(
        self, features: FeatureSnapshot
    ) -> tuple[float | None, list[RuleResult]]:
        """无大模型时，按相似已知样本参考分运行实际规则。"""
        return self._score_and_results(features)

    def _score_and_results(
        self, features: FeatureSnapshot
    ) -> tuple[float | None, list[RuleResult]]:
        """按特征生成风险分并运行全部规则（_assess_generated 与
        risk_level_of_features 共用的唯一实现）。"""
        raw = self.reference_samples.estimate(features)
        if raw is None:  # 关键输入缺失 → 数据不完整，不生成分
            return None, self.engine.evaluate(features, None)
        return raw, self.engine.evaluate(features, raw)

    def risk_level_of_features(self, features: FeatureSnapshot, *, score_override: Any = _UNSET) -> str:
        """只用特征快照算出风险等级（不构造记录、不落库）。

        供规则自适配的参数搜索使用：同一批样本在候选参数下反复重算，
        必须走与正式判定完全一致的口径（分数生成 + 规则命中 + 决策编排）。
        """
        if score_override is _UNSET:
            score, results = self._score_and_results(features)
        else:
            score = None if features.missing_fields else score_override
            results = self.engine.evaluate(features, score)
        return decide_risk_level(
            score, results, self.risk_config, self.output_mapping
        ).risk_level

    def assess_batch(self, records: list[TransactionRecord]) -> list[AssessmentResult]:
        return [self.assess(r) for r in records]
