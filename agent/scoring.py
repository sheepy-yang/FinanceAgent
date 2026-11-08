"""旧评分API的兼容入口；现统一使用已知样本参考，不再手写加分或按等级反向调分。"""
from __future__ import annotations

from .features import FeatureSnapshot
from .known_samples import default_library


def feature_score(features: FeatureSnapshot) -> float | None:
    return default_library().estimate(features)


def apply_rule_bonus(score: float, hit_ids: set[str]) -> float:
    """保留旧调用签名；命中规则影响决策，不再改写模型参考分。"""
    return score


def calibrate(score: float | None, risk_level: str) -> float | None:
    """保留旧调用签名；数据不完整时无分数，其余保留原始参考评分。"""
    return None if risk_level == "数据不完整" else score
