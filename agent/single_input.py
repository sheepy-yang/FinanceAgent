"""单笔输入契约：校验数据，不修改规则阈值、评分权重或风险分层。

依赖取自 features.py、known_samples.py 和 rules.py 的实际读取路径。
历史信息不足允许完成数据质量判断，但不得把未知历史当成零风险。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from .input_contract import normalize_fields, field_errors, boolean_value

PROVIDED = "已提供历史数据"
NO_HISTORY = "无历史记录"
UNKNOWN = "未提供历史数据"
HISTORY_KEY = "历史数据状态"
HISTORY_COUNTS = (
    "近7日夜间交易笔数", "近30日夜间交易笔数", "近7日线上交易笔数",
    "近30日线上交易笔数", "近7日跨区域笔数", "近30日跨区域笔数",
    "近7日高风险MCC笔数",
)
# 近7日线上笔数虽被特征对象保留，但未参与当前规则或评分，故为选填。
SCORING_HISTORY = (
    "近7日夜间交易笔数", "近30日夜间交易笔数", "近30日线上交易笔数",
    "近30日跨区域笔数", "近7日高风险MCC笔数", "近7日入出账比",
)
BASE_REQUIRED = (
    "交易ID", "客户ID", "交易金额", "交易时间", "发卡距今天数",
    "交易渠道", "是否高风险MCC", "是否跨区域", "是否夜间交易", "手机号可用标识",
)
RULE_HISTORY = {
    "P1_FUND_FLOW": ["近7日入出账比"],
    "P1_RISK_COMBO": ["近7日夜间交易笔数", "近30日夜间交易笔数", "近30日跨区域笔数"],
    "P2_NIGHT": ["近7日夜间交易笔数", "近30日夜间交易笔数"],
    "P2_FUND_RATIO": ["近7日入出账比"],
    "P2_ONLINE_REGION": ["近30日线上交易笔数", "近30日跨区域笔数"],
    "P2_HIGH_RISK_MCC": ["近7日高风险MCC笔数"],
    "P3_LOW_RECOVERY": ["近7日跨区域笔数"],
}
BOOLEAN_VALUES = ("是", "否", "true", "false", "1", "0", "Y", "y", "N", "n")


def blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def single_input_schema(agent: Any) -> dict[str, Any]:
    # 当前特征完整性检查始终读取近7日跨区域笔数，P3_LOW_RECOVERY也会使用。
    history = [*SCORING_HISTORY, "近7日跨区域笔数"]
    # 新卡条件已满足时，组合规则无需再靠休眠状态成立；其余情况须明确卡片状态。
    combo = agent.engine.get_rule("P1_RISK_COMBO")
    card_limit = float(combo.params.get("new_card_days", 90)) if combo and combo.enabled else None
    specs: dict[str, dict[str, Any]] = {}
    for name in ("客户年龄", "发卡距今天数", *HISTORY_COUNTS):
        specs[name] = {"type": "integer", "min": 0}
    for name in ("交易金额", "近7日入出账比", "信用额度"):
        specs[name] = {"type": "number", "min": 0}
    for name in ("账户资产余额", "账户负债余额"):
        specs[name] = {"type": "number"}
    for name in ("是否高风险MCC", "是否跨区域", "是否夜间交易", "手机号可用标识",
                 "电话银行开通标识", "e支付开通标识", "ATM可用标识", "POS可用标识"):
        specs[name] = {"type": "boolean", "values": list(BOOLEAN_VALUES)}
    specs["交易时间"] = {"type": "datetime"}
    quality = agent.engine.get_rule("P0_DATA_QUALITY")
    required = list(BASE_REQUIRED)
    if quality and quality.enabled:
        required = list(dict.fromkeys(required + quality.params.get("required_fields", [])))
    return {
        "base_required": required, "history_required": history,
        "history_counts": list(HISTORY_COUNTS), "history_key": HISTORY_KEY,
        "history_statuses": [PROVIDED, NO_HISTORY, UNKNOWN],
        "card_status_after_days": card_limit, "fields": specs,
        "window_pairs": [["近7日夜间交易笔数", "近30日夜间交易笔数"],
                         ["近7日线上交易笔数", "近30日线上交易笔数"],
                         ["近7日跨区域笔数", "近30日跨区域笔数"]],
    }


@dataclass
class SingleInput:
    fields: dict[str, Any]
    history_status: str
    errors: dict[str, str]
    unavailable: list[str]


def validate_single_input(fields: dict[str, Any], schema: dict[str, Any],
                          history_status: Any = None) -> SingleInput:
    values = normalize_fields(fields)
    history = schema["history_required"]
    status = history_status if history_status is not None else values.get(HISTORY_KEY)
    # 兼容旧调用及72条完整样本；ID是否存在于样本库不参与判断。
    if status is None:
        status = PROVIDED if all(not blank(values.get(k)) for k in history) else UNKNOWN
    errors: dict[str, str] = {}
    if not isinstance(status, str) or status not in schema["history_statuses"]:
        errors[HISTORY_KEY] = "请选择历史数据状态"
        status = UNKNOWN
    values[HISTORY_KEY] = status
    required = set(schema["base_required"])
    if status == PROVIDED:
        required.update(history)
    days = values.get("发卡距今天数")
    try:
        if schema["card_status_after_days"] is not None and float(days) > schema["card_status_after_days"]:
            required.add("卡片状态")
    except (TypeError, ValueError):
        pass
    for name in required:
        if blank(values.get(name)):
            errors[name] = "此字段为当前场景必填项"
    for name, value in values.items():
        if name == HISTORY_KEY or blank(value):
            continue
        spec = schema["fields"].get(name, {"type": "text"})
        kind = spec["type"]
        if kind in ("integer", "number"):
            try:
                if isinstance(value, (bool, list, dict)):
                    raise ValueError
                number = float(value)
                if not math.isfinite(number) or (kind == "integer" and not number.is_integer()):
                    raise ValueError
                if "min" in spec and number < spec["min"]:
                    raise ValueError
                # 保留原有JSON数值类型，避免完整样本的既有缓存仅因1变成1.0而失效。
                values[name] = int(number) if kind == "integer" else (
                    value if isinstance(value, (int, float)) else number)
            except (TypeError, ValueError, OverflowError):
                errors[name] = "请输入非负整数" if kind == "integer" else (
                    "请输入有限的非负数值" if "min" in spec else "请输入有限数值")
        elif kind == "boolean":
            if boolean_value(value) is None:
                errors[name] = "请填写是/否或0/1"
            else:
                values[name] = "是" if boolean_value(value) else "否"
        elif kind == "datetime":
            try:
                # 只校验格式和日期合法性，不新增交易时段风险标准。
                if not isinstance(value, str) or len(value) < 16:
                    raise ValueError
                datetime.fromisoformat(value)
            except (TypeError, ValueError):
                errors[name] = "请输入有效交易时间，如2026-11-05 14:30:00"
        elif isinstance(value, (dict, list, bool)):
            errors[name] = "请输入文本或编号"
        elif name in ("交易ID", "客户ID"):
            values[name] = str(value)
    if status == NO_HISTORY:
        for name in HISTORY_COUNTS:
            value = values.get(name)
            if not blank(value) and value != 0:
                errors[name] = "无历史记录时历史交易笔数应为0；如有历史请切换状态"
            elif name not in errors:
                values[name] = 0  # 用户明确声明无历史，才有依据确认笔数为0。
        if not blank(values.get("近7日入出账比")):
            errors["近7日入出账比"] = "无历史记录时入出账比不可计算，请留空"
    for short, long in schema["window_pairs"]:
        if short in errors or long in errors or blank(values.get(short)) or blank(values.get(long)):
            continue
        if values[short] > values[long]:
            errors[short] = "近7日笔数不能大于近30日笔数"
    unavailable = [k for k in history if blank(values.get(k))]
    errors.update(field_errors(values))
    # 声明未提供时，即使填入了部分数值，也不能据此声称历史完整。
    if status == UNKNOWN and not unavailable:
        unavailable = ["历史数据完整性未确认"]
    return SingleInput(values, status, errors, unavailable)
