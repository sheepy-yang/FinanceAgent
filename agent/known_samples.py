"""72条已知样本参考库：按业务特征检索案例，不把查询交易的答案作为输入。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .data_loader import TransactionRecord, load_transactions
from .features import FeatureSnapshot

DEFAULT_SOURCE = Path(__file__).resolve().parents[1] / "data" / "模拟信用卡用户交易数据.xlsx"
NUMERIC = ("card_days", "in_out_ratio", "night_7d", "night_30d", "online_30d",
           "cross_region_7d", "cross_region_30d", "high_risk_mcc_7d", "amount")
CATEGORICAL = ("card_status", "is_night_txn", "is_cross_region", "is_online_cardless",
               "is_high_risk_mcc", "phone_available")
RAW_FEATURES = ("发卡距今天数", "卡片状态", "交易金额", "交易渠道", "是否高风险MCC",
                "是否跨区域", "是否夜间交易", "手机号可用标识", "近7日夜间交易笔数",
                "近30日夜间交易笔数", "近30日线上交易笔数", "近7日跨区域笔数",
                "近30日跨区域笔数", "近7日高风险MCC笔数", "近7日入出账比")


def signature(features: FeatureSnapshot) -> tuple:
    return tuple(getattr(features, k) for k in NUMERIC + CATEGORICAL)


class KnownSampleLibrary:
    def __init__(self, records: list[TransactionRecord]):
        self.records = []
        self.features = []
        for rec in records:
            features = FeatureSnapshot.from_record_fields(rec.fields)
            if features.missing_fields or rec.model_score is None or not 0 <= rec.model_score <= 1:
                continue
            if rec.simulated_risk_level not in ("高", "中", "低"):
                continue
            self.records.append(rec)
            self.features.append(features)
        if not self.records:
            raise ValueError("已知样本库没有完整的参考特征和已知评分/等级")
        self.scales = {k: max(max(getattr(f, k) for f in self.features) -
                             min(getattr(f, k) for f in self.features), 1e-9) for k in NUMERIC}
        payload = [{"fields": r.fields, "score": r.model_score, "level": r.simulated_risk_level}
                   for r in self.records]
        self.version = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                                default=str).encode("utf-8")).hexdigest()[:16]
        self._estimates: dict[tuple, float | None] = {}

    def distance(self, query: FeatureSnapshot, reference: FeatureSnapshot) -> float:
        parts = [min(abs(getattr(query, k) - getattr(reference, k)) / self.scales[k], 1.0)
                 for k in NUMERIC]
        parts += [float(getattr(query, k) != getattr(reference, k)) for k in CATEGORICAL
                  if getattr(query, k) not in (None, "")]
        return sum(parts) / len(parts)

    def nearest(self, features: FeatureSnapshot, *, count: int = 8,
                exclude_ids: set[str] | None = None, exclude_signatures: set[tuple] | None = None):
        excluded = (exclude_ids or set()) | {features.txn_id}
        signatures = (exclude_signatures or set()) | {signature(features)}
        candidates = [(self.distance(features, other), rec) for rec, other in zip(self.records, self.features)
                      if rec.txn_id not in excluded and signature(other) not in signatures]
        return sorted(candidates, key=lambda pair: (pair[0], pair[1].txn_id))[:count]

    def estimate(self, features: FeatureSnapshot) -> float | None:
        """离线兜底是相似已知案例的加权参考分，不是手写风险加分，也不声称训练了大模型。"""
        if features.missing_fields:
            return None
        key = (features.txn_id, signature(features))
        if key in self._estimates:
            return self._estimates[key]
        cases = self.nearest(features, count=5)
        if not cases:
            return None
        weights = [1 / max(distance, 0.001) ** 2 for distance, _ in cases]
        score = round(sum(w * rec.model_score for w, (_, rec) in zip(weights, cases)) / sum(weights), 2)
        self._estimates[key] = score
        return score

    def context(self, queries: list[dict[str, Any]]) -> dict[str, Any]:
        features = [FeatureSnapshot.from_record_fields(q) for q in queries]
        ids = {f.txn_id for f in features}
        signatures = {signature(f) for f in features if not f.missing_fields}
        eligible = [r for r, f in zip(self.records, self.features)
                    if r.txn_id not in ids and signature(f) not in signatures]
        examples = []
        for query in features:
            if query.missing_fields:
                continue
            cases = self.nearest(query, exclude_ids=ids, exclude_signatures=signatures)
            examples.append({"待判定交易ID": query.txn_id, "相似已知案例": [
                {"参考交易ID": rec.txn_id, "特征距离": round(distance, 4),
                 "输入特征": {k: rec.fields.get(k) for k in RAW_FEATURES},
                 "已知模型风险分": rec.model_score, "已知规则命中数": rec.simulated_hit_count,
                 "已知风险等级": rec.simulated_risk_level, "已知处置建议": rec.simulated_disposal,
                 "已知标签": rec.simulated_label}
                for distance, rec in cases]})
        ranges = {}
        for level in ("低", "中", "高"):
            scores = [r.model_score for r in eligible if r.simulated_risk_level == level]
            if scores:
                ranges[level] = {"样本数": len(scores), "最小分": min(scores), "最大分": max(scores),
                                 "平均分": round(sum(scores) / len(scores), 4)}
        return {"样本库版本": self.version, "已知样本总数": len(self.records),
                "可用参考样本数": len(eligible), "参考分布": ranges,
                "已排除查询交易自身及完全相同特征的案例": True, "逐笔参考": examples}

    def labeled_feedback(self) -> list[dict[str, Any]]:
        conclusions = {"高": "电诈风险", "中": "人工复核", "低": "正常"}
        return [{"交易ID": r.txn_id, "fields": dict(r.fields),
                 "结论": conclusions[r.simulated_risk_level], "判定来源": "Excel已知样本标签"}
                for r in self.records]


_default: KnownSampleLibrary | None = None
_stamp: tuple | None = None


def default_library() -> KnownSampleLibrary:
    global _default, _stamp
    stat = DEFAULT_SOURCE.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    if _default is None or _stamp != stamp:
        _default = KnownSampleLibrary(load_transactions(DEFAULT_SOURCE))
        _stamp = stamp
    return _default
