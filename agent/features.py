"""特征计算：从交易原始字段计算规则所需的标准化特征快照。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from .input_contract import blank, boolean_value, field_errors, normalize_fields

TRUE_VALUES = {"是", "true", "1", 1, "Y", "y"}
FALSE_VALUES = {"否", "false", "0", 0, "N", "n"}


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _bool(value: Any) -> bool:
    return boolean_value(value) is True


@dataclass
class FeatureSnapshot:
    """规则判定所需的特征快照。"""

    txn_id: str
    customer_id: str
    card_status: str
    card_days: float
    in_out_ratio: float
    night_7d: int
    night_30d: int
    online_7d: int | None
    online_30d: int
    cross_region_7d: int
    cross_region_30d: int
    high_risk_mcc_7d: int
    is_night_txn: bool
    is_cross_region: bool
    is_online_cardless: bool
    is_high_risk_mcc: bool
    phone_available: bool
    remote_control_on: bool
    amount: float
    missing_fields: list[str] = field(default_factory=list)
    raw_fields: dict[str, Any] = field(default_factory=dict, repr=False)
    window_errors: list[str] = field(default_factory=list)

    @classmethod
    def from_record_fields(cls, fields: dict[str, Any]) -> "FeatureSnapshot":
        fields = normalize_fields(fields)
        invalid = field_errors(fields, check_windows=False)
        missing: list[str] = list(invalid)
        window_errors = [key for key in field_errors(fields) if key not in invalid]
        # 「模型风险分」是 Agent 输出而非输入：单笔判定由引擎动态生成，不再作为必填输入字段
        required = ["交易ID", "客户ID", "交易金额", "交易时间"]

        def get(name: str) -> Any:
            return fields.get(name)

        def int_field(name: str, *, optional: bool = False) -> int | None:
            if optional and (get(name) is None or get(name) == ""):
                return None
            try:
                return int(float(get(name)))
            except (TypeError, ValueError, OverflowError):
                missing.append(name)
                return 0

        def num_field(name: str) -> float:
            v = get(name)
            if v is None:
                missing.append(name)
                return 0.0
            if name in invalid:
                return 0.0
            try:
                return float(v)
            except (TypeError, ValueError):
                missing.append(name)
                return 0.0

        for f in required:
            if blank(get(f)):
                missing.append(f)

        channel = str(get("交易渠道") or "")
        return cls(
            txn_id=str(get("交易ID") or ""),
            customer_id=str(get("客户ID") or ""),
            card_status=str(get("卡片状态") or ""),
            card_days=num_field("发卡距今天数"),
            in_out_ratio=num_field("近7日入出账比"),
            night_7d=int_field("近7日夜间交易笔数"),
            night_30d=int_field("近30日夜间交易笔数"),
            online_7d=int_field("近7日线上交易笔数", optional=True),
            online_30d=int_field("近30日线上交易笔数"),
            cross_region_7d=int_field("近7日跨区域笔数"),
            cross_region_30d=int_field("近30日跨区域笔数"),
            high_risk_mcc_7d=int_field("近7日高风险MCC笔数"),
            is_night_txn=_bool(get("是否夜间交易")),
            is_cross_region=_bool(get("是否跨区域")),
            is_online_cardless="线上无卡" in channel,
            is_high_risk_mcc=_bool(get("是否高风险MCC")),
            phone_available=_bool(get("手机号可用标识")),
            remote_control_on=_bool(get("e支付开通标识")),
            amount=num_field("交易金额"),
            missing_fields=list(dict.fromkeys(missing)),
            raw_fields=fields,
            window_errors=window_errors,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "txn_id": self.txn_id,
            "customer_id": self.customer_id,
            "card_status": self.card_status,
            "card_days": self.card_days,
            "in_out_ratio": self.in_out_ratio,
            "night_7d": self.night_7d,
            "night_30d": self.night_30d,
            "online_7d": self.online_7d,
            "online_30d": self.online_30d,
            "cross_region_7d": self.cross_region_7d,
            "cross_region_30d": self.cross_region_30d,
            "high_risk_mcc_7d": self.high_risk_mcc_7d,
            "is_night_txn": self.is_night_txn,
            "is_cross_region": self.is_cross_region,
            "is_online_cardless": self.is_online_cardless,
            "is_high_risk_mcc": self.is_high_risk_mcc,
            "phone_available": self.phone_available,
            "remote_control_on": self.remote_control_on,
            "amount": self.amount,
        }
