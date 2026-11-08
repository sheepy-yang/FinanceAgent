"""规则引擎：P0/P1/P2/P3 分级业务规则的加载、判定与动态更新。"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .features import FeatureSnapshot
from .input_contract import blank


@dataclass
class RuleResult:
    """单条规则的判定结果。"""

    rule_id: str
    priority: str
    name: str
    hit: bool
    reason: str = ""


@dataclass
class Rule:
    """一条可配置、可更新的业务规则。"""

    rule_id: str
    priority: str
    name: str
    rule_type: str  # hard | strengthen | enhance | review
    enabled: bool
    params: dict[str, Any]
    description: str = ""
    version: str = "1.0"

    def clone(self) -> "Rule":
        return copy.deepcopy(self)


class RuleEngine:
    """以 P0/P1/P2/P3 为核心分级的规则判定引擎。

    支持运行时更新规则：阈值调整、启停、增删规则均可动态生效，
    用于满足"模型在判断过程中可以更新这些规则"的要求。
    """

    def __init__(self, rules: list[Rule] | None = None):
        self._rules: dict[str, Rule] = {}
        if rules:
            for r in rules:
                self._rules[r.rule_id] = r

    # ---------- 配置加载 ----------
    @classmethod
    def from_config(cls, config_path: str | Path) -> "RuleEngine":
        cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        rules = [
            Rule(
                rule_id=r["rule_id"],
                priority=r["priority"],
                name=r["name"],
                rule_type=r["rule_type"],
                enabled=r["enabled"],
                params=r.get("params", {}),
                description=r.get("description", ""),
                version=cfg.get("meta", {}).get("rule_set_version", "1.0"),
            )
            for r in cfg.get("rules", [])
        ]
        return cls(rules)

    def to_config_dict(self) -> dict[str, Any]:
        return {
            "rules": [
                {
                    "rule_id": r.rule_id,
                    "priority": r.priority,
                    "name": r.name,
                    "rule_type": r.rule_type,
                    "enabled": r.enabled,
                    "params": r.params,
                    "description": r.description,
                    "version": r.version,
                }
                for r in self._rules.values()
            ]
        }

    # ---------- 规则更新（判断过程中可调用） ----------
    def update_rule_param(self, rule_id: str, key: str, value: Any) -> bool:
        """更新某条规则的单个参数（如阈值）。返回是否成功。"""
        rule = self._rules.get(rule_id)
        if rule is None:
            return False
        rule.params[key] = value
        return True

    def update_rule_params(self, rule_id: str, updates: dict[str, Any]) -> bool:
        if rule_id not in self._rules:
            return False
        # 忽略 None 与空字符串，避免前端空输入或脏数据误清空必要参数
        clean = {k: v for k, v in updates.items() if v is not None and v != ""}
        self._rules[rule_id].params.update(clean)
        return True

    def set_rule_enabled(self, rule_id: str, enabled: bool) -> bool:
        rule = self._rules.get(rule_id)
        if rule is None:
            return False
        rule.enabled = enabled
        return True

    def add_rule(self, rule: Rule) -> None:
        self._rules[rule.rule_id] = rule

    def remove_rule(self, rule_id: str) -> bool:
        return self._rules.pop(rule_id, None) is not None

    def rename_rule(self, rule_id: str, name: str) -> bool:
        rule = self._rules.get(rule_id)
        if rule is None:
            return False
        rule.name = name
        return True

    def get_rule(self, rule_id: str) -> Rule | None:
        return self._rules.get(rule_id)

    def list_rules(self) -> list[Rule]:
        prio = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
        return sorted(self._rules.values(), key=lambda r: (prio.get(r.priority, 9), r.rule_id))

    def snapshot(self) -> dict[str, Rule]:
        return dict(self._rules)

    # ---------- 判定 ----------
    def evaluate(
        self,
        features: FeatureSnapshot,
        model_score: float | None,
        hit_so_far: list[RuleResult] | None = None,
    ) -> list[RuleResult]:
        """对一笔交易执行全部启用规则的判定，返回按优先级排序的结果。"""
        hit_so_far = hit_so_far if hit_so_far is not None else []
        prior_hit_ids = {r.rule_id for r in hit_so_far}
        results: list[RuleResult] = []
        for rule in self.list_rules():
            if not rule.enabled:
                continue
            hit, reason = self._eval_one(rule, features, model_score, prior_hit_ids)
            results.append(RuleResult(rule.rule_id, rule.priority, rule.name, hit, reason))
            if hit:
                prior_hit_ids.add(rule.rule_id)
        return results

    def _eval_one(
        self,
        rule: Rule,
        f: FeatureSnapshot,
        score: float | None,
        prior_hit_ids: set[str],
    ) -> tuple[bool, str]:
        rule_id = rule.rule_id
        params = rule.params

        if rule_id == "P0_BLACKLIST":
            return self._eval_blacklist(rule, f, params)
        if rule_id == "P0_DATA_QUALITY":
            return self._eval_data_quality(rule, f, params)
        if rule_id == "P1_RISK_COMBO":
            return self._eval_risk_combo(rule, f, params)
        if rule_id == "P1_FUND_FLOW":
            return self._eval_fund_flow(rule, f, params)
        if rule_id == "P2_NIGHT":
            return self._eval_night(rule, f, params)
        if rule_id == "P2_FUND_RATIO":
            return self._eval_fund_ratio_care(rule, f, params)
        if rule_id == "P2_CROSS_REGION":
            return self._eval_cross_region_care(rule, f, params)
        if rule_id == "P2_ONLINE_REGION":
            return self._eval_online_region(rule, f, params)
        if rule_id == "P2_HIGH_RISK_MCC":
            return self._eval_high_risk_mcc(rule, f, params)
        if rule_id == "P3_MID_REVIEW":
            return self._eval_mid_review(rule, f, params, score, prior_hit_ids)
        if rule_id == "P3_LOW_RECOVERY":
            return self._eval_low_recovery(rule, f, params, score, prior_hit_ids)
        return False, "未知规则"

    @staticmethod
    def _eval_blacklist(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        hit_values = params.get("blacklist_hit_values", [])
        fields = params.get("blacklist_fields", [])
        if not hit_values:
            return False, "生产黑名单未配置（示例占位）"
        for name in fields:
            value = f.raw_fields.get(name, f.__dict__.get(name))
            if value is not None and str(value) in hit_values:
                return True, f"字段[{name}]命中黑名单值[{value}]"
        return False, "未命中黑名单"

    @staticmethod
    def _eval_data_quality(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        issues = list(f.missing_fields)
        issues.extend(name for name in params.get("required_fields", []) if blank(f.raw_fields.get(name)))
        if params.get("time_window_check", True):
            issues.extend(f.window_errors)
        if issues:
            return True, f"字段缺失或无效: {', '.join(dict.fromkeys(issues))}"
        return False, "关键字段完整，数据质量正常"

    @staticmethod
    def _eval_risk_combo(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        new_card_days = float(params.get("new_card_days", 90))
        sleep_status = params.get("sleep_reactivate_status", "休眠后激活")
        night_7d = float(params.get("night_7d", 5))
        night_30d = float(params.get("night_30d", 12))
        cross_region_30d = float(params.get("cross_region_30d", 6))
        min_cnt = int(params.get("min_abnormal_count", 2))

        is_new_card = bool(f.card_days <= new_card_days)
        is_sleep = f.card_status == sleep_status
        if not (is_new_card or is_sleep):
            return False, f"非新开卡(发卡{f.card_days:.0f}天>{new_card_days:.0f}天)且非{sleep_status}"

        abnormal: list[str] = []
        if f.night_7d >= night_7d or f.night_30d >= night_30d:
            abnormal.append(f"夜间高频(7日{f.night_7d}/{night_7d:.0f},30日{f.night_30d}/{night_30d:.0f})")
        if f.cross_region_30d >= cross_region_30d:
            abnormal.append(f"跨区域(30日{f.cross_region_30d}笔>={cross_region_30d:.0f})")
        if f.is_online_cardless:
            abnormal.append("线上无卡交易")

        hit = len(abnormal) >= min_cnt
        reason = (
            f"{('新开卡' if is_new_card else '休眠后激活')}且异常项{len(abnormal)}项:{';'.join(abnormal) or '无'}"
            if hit
            else f"{('新开卡' if is_new_card else '休眠后激活')}但异常项不足{min_cnt}项"
        )
        return hit, reason

    @staticmethod
    def _eval_fund_flow(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        ratio_min = float(params.get("in_out_ratio_min", 2.0))
        require_mcc_or_region = bool(params.get("require_high_risk_mcc_or_cross_region", True))
        if f.in_out_ratio < ratio_min:
            return False, f"入出账比{f.in_out_ratio:.2f}<{ratio_min:.2f}"
        if require_mcc_or_region and not (f.is_high_risk_mcc or f.is_cross_region):
            return False, "入出账比达标但无高风险MCC/跨区域伴随"
        return True, f"入出账比{f.in_out_ratio:.2f}>={ratio_min:.2f}且伴随{'高风险MCC' if f.is_high_risk_mcc else ''}{'跨区域' if f.is_cross_region else ''}"

    @staticmethod
    def _eval_night(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        night_7d = float(params.get("night_7d", 5))
        night_30d = float(params.get("night_30d", 12))
        if f.night_7d >= night_7d or f.night_30d >= night_30d:
            return True, f"近7日夜间{f.night_7d}笔(>={night_7d:.0f})或近30日夜间{f.night_30d}笔(>={night_30d:.0f})"
        return False, f"近7日夜间{f.night_7d}笔,近30日夜间{f.night_30d}笔,均低于阈值"

    @staticmethod
    def _eval_fund_ratio_care(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        rmin = float(params.get("in_out_ratio_min", 1.0))
        rmax = float(params.get("in_out_ratio_max", 2.0))
        if rmin <= f.in_out_ratio < rmax:
            return True, f"近7日入出账比{f.in_out_ratio:.2f}处于[{rmin:.2f},{rmax:.2f})，资金流温和上升关注"
        if f.in_out_ratio >= rmax:
            return False, f"入出账比{f.in_out_ratio:.2f}>={rmax:.2f}，归入显著异常规则(P1_FUND_FLOW)"
        return False, f"入出账比{f.in_out_ratio:.2f}<{rmin:.2f}，资金流正常"

    @staticmethod
    def _eval_cross_region_care(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        values = params.get("cross_region_values", ["是"])
        # FeatureSnapshot.is_cross_region 为布尔；配置值"是"表示跨区域=True
        hit = bool(f.is_cross_region) if "是" in [str(v) for v in values] else not bool(f.is_cross_region)
        if hit:
            return True, "当前交易标记为跨区域交易，纳入跨区域关注"
        return False, "当前交易非跨区域，无需跨区域关注"

    @staticmethod
    def _eval_online_region(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        online_30d = float(params.get("online_30d", 15))
        cross_30d = float(params.get("cross_region_30d", 6))
        if f.online_30d >= online_30d or f.cross_region_30d >= cross_30d:
            return True, f"近30日线上{f.online_30d}笔(>={online_30d:.0f})或跨区域{f.cross_region_30d}笔(>={cross_30d:.0f})"
        return False, f"近30日线上{f.online_30d}笔,跨区域{f.cross_region_30d}笔,均低于阈值"

    @staticmethod
    def _eval_high_risk_mcc(rule: Rule, f: FeatureSnapshot, params: dict[str, Any]) -> tuple[bool, str]:
        threshold = float(params.get("high_risk_mcc_7d", 2))
        if f.high_risk_mcc_7d >= threshold:
            return True, f"近7日高风险MCC交易{f.high_risk_mcc_7d}笔(>={threshold:.0f})"
        return False, f"近7日高风险MCC交易{f.high_risk_mcc_7d}笔,低于阈值"

    @staticmethod
    def _eval_mid_review(
        rule: Rule,
        f: FeatureSnapshot,
        params: dict[str, Any],
        score: float | None,
        prior_hit_ids: set[str],
    ) -> tuple[bool, str]:
        low = float(params.get("score_low", 0.40))
        high = float(params.get("score_high", 0.80))
        require_enhance = bool(params.get("require_enhance_rule", True))
        if score is None or not (low <= score < high):
            return False, f"模型分{score}不在[{low:.2f},{high:.2f})区间"
        if require_enhance:
            enhance_hit = prior_hit_ids & {"P1_RISK_COMBO", "P1_FUND_FLOW", "P2_NIGHT", "P2_ONLINE_REGION", "P2_HIGH_RISK_MCC"}
            if not enhance_hit:
                return False, "模型分处于中间区间但未命中增强规则"
            return True, f"模型分{score:.2f}处于中间区间且命中增强规则{','.join(sorted(enhance_hit))}"
        return True, f"模型分{score:.2f}处于中间区间"

    @staticmethod
    def _eval_low_recovery(
        rule: Rule,
        f: FeatureSnapshot,
        params: dict[str, Any],
        score: float | None,
        prior_hit_ids: set[str],
    ) -> tuple[bool, str]:
        score_max = float(params.get("score_max", 0.40))
        stable_cross = float(params.get("stable_cross_region_7d", 3))
        if score is None or score >= score_max:
            return False, f"模型分{score}不满足<{score_max:.2f}"
        hard_hit = prior_hit_ids & {"P0_BLACKLIST", "P0_DATA_QUALITY"}
        if hard_hit:
            return False, "命中硬约束规则，不可恢复"
        if f.cross_region_7d > stable_cross:
            return False, f"近7日跨区域{f.cross_region_7d}笔>={stable_cross:.0f}，行为不稳定"
        return True, f"模型分{score:.2f}<{score_max:.2f}且行为稳定、远程操控风险低"
