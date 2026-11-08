"""所有入口共用的标量输入校验与规范化。结果参考列不作为预测输入。"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

COUNTS = ("近7日夜间交易笔数", "近30日夜间交易笔数", "近7日线上交易笔数",
          "近30日线上交易笔数", "近7日跨区域笔数", "近30日跨区域笔数", "近7日高风险MCC笔数")
INTEGERS = ("客户年龄", "发卡距今天数", *COUNTS)
NONNEGATIVE = ("交易金额", "近7日入出账比", "信用额度")
NUMBERS = (*NONNEGATIVE, "账户资产余额", "账户负债余额")
BOOLEANS = ("是否高风险MCC", "是否跨区域", "是否夜间交易", "手机号可用标识",
            "电话银行开通标识", "e支付开通标识", "ATM可用标识", "POS可用标识")
WINDOWS = ((COUNTS[0], COUNTS[1]), (COUNTS[2], COUNTS[3]), (COUNTS[4], COUNTS[5]))


def blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def boolean_value(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (str, int, float)):
        text = str(value).strip().lower()
        if text in {"是", "true", "1", "1.0", "y"}:
            return True
        if text in {"否", "false", "0", "0.0", "n"}:
            return False
    return None


def normalize_fields(fields: dict[str, Any]) -> dict[str, Any]:
    values = {}
    for key, value in fields.items():
        if isinstance(value, datetime):
            value = value.isoformat(sep=" ")
        elif isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, str):
            value = value.strip()
        if key in BOOLEANS and not blank(value):
            parsed = boolean_value(value)
            if parsed is not None:
                value = "是" if parsed else "否"
        values[key] = value
    return values


def field_errors(fields: dict[str, Any], *, check_windows: bool = True) -> dict[str, str]:
    errors = {}
    numbers = {}
    for key, value in fields.items():
        if blank(value):
            continue
        if isinstance(value, (list, dict)):
            errors[key] = "字段值必须为文本、数字或布尔值"
            continue
        if key in INTEGERS or key in NUMBERS:
            try:
                if isinstance(value, (bool, list, dict)):
                    raise ValueError
                number = float(value)
                if not math.isfinite(number) or (key in INTEGERS and not number.is_integer()):
                    raise ValueError
                if key in (*INTEGERS, *NONNEGATIVE) and number < 0:
                    raise ValueError
                numbers[key] = number
            except (TypeError, ValueError, OverflowError):
                errors[key] = "请输入有限的非负整数" if key in INTEGERS else "请输入合法的有限数值"
        elif key in BOOLEANS and boolean_value(value) is None:
            errors[key] = "请填写是/否或0/1"
        elif key == "交易时间":
            try:
                if not isinstance(value, str) or len(value) < 16:
                    raise ValueError
                datetime.fromisoformat(value)
            except (ValueError, TypeError):
                errors[key] = "请输入有效交易时间"
        elif isinstance(value, float) and not math.isfinite(value):
            errors[key] = "数值必须有限"
    if check_windows:
        for short, long in WINDOWS:
            if short in numbers and long in numbers and numbers[short] > numbers[long]:
                errors[short] = "近7日笔数不能大于近30日笔数"
    return errors


def deduplicate_fields(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique = {}
    for index, row in enumerate(rows):
        row = normalize_fields(row)
        txn_id = str(row.get("交易ID") or "").strip()
        unique[("id", txn_id) if txn_id else ("row", index)] = row
    return list(unique.values())
