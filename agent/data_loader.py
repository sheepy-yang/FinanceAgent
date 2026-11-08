"""样本数据加载：读取模拟信用卡用户交易数据，识别标红"未选择类别"样本与手动输入样本。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.formatting.rule import Rule

DATA_SHEET = "模拟用户交易"
SCORE_COL = "模型风险分"
HIT_COUNT_COL = "规则命中数"
RISK_LEVEL_COL = "模拟风险等级"
DISPOSAL_COL = "模拟处置建议"
LABEL_COL = "模拟标签"

# 条件格式标红列：模拟风险等级（AO 列附近按表头定位，兼容列序变化）
RED_RULE_TEXT = "高"


@dataclass
class TransactionRecord:
    """一笔模拟信用卡交易的完整字段快照。"""

    txn_id: str
    customer_id: str
    fields: dict[str, Any]
    is_unselected: bool = False  # True=标红"未选择类别"；False=手动输入样本
    model_score: float | None = None
    simulated_hit_count: int | None = None
    simulated_risk_level: str | None = None
    simulated_disposal: str | None = None
    simulated_label: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def source_label(self) -> str:
        if self.extra.get("known_sample"):
            return "已知样本"
        return "未选择类别(标红)" if self.is_unselected else "手动输入"


def _is_reddish(rgb: str | None) -> bool:
    """判断字体颜色是否为红色系（红通道明显高于绿/蓝），用于识别"标红"。"""
    if not rgb:
        return False
    val = str(rgb).upper()
    if val.startswith("FF") and len(val) == 8:
        val = val[2:]
    try:
        r = int(val[0:2], 16)
        g = int(val[2:4], 16)
        b = int(val[4:6], 16)
    except (ValueError, IndexError):
        return False
    # 红色系：红通道显著占优，且绿/蓝通道远弱于红（排除橙色 FF9C6500 等）
    return r > 120 and g < r * 0.5 and b < r * 0.5


def _read_red_rule_texts(ws: Any) -> set[str]:
    """读取条件格式中字体颜色为红色系（标红）的 containsText 规则文本。

    样本中「模拟风险等级」列："高"=红色字体（标红，即未选择类别），
    "中"=橙色字体，不计入标红。
    """
    texts: set[str] = set()
    try:
        for cf in ws.conditional_formatting:
            for rule in cf.rules:  # type: Rule
                if rule.type != "containsText" or not getattr(rule, "text", None):
                    continue
                dxf_font = getattr(rule, "dxf", None).font if getattr(rule, "dxf", None) else None
                color = getattr(dxf_font, "color", None) if dxf_font else None
                rgb = getattr(color, "rgb", None) if color else None
                if _is_reddish(rgb):
                    texts.add(str(rule.text))
    except Exception:
        texts = set()
    return texts


def load_transactions(
    xlsx_path: str | Path, red_rule_text: str = RED_RULE_TEXT
) -> list[TransactionRecord]:
    """加载 Excel 样本，返回交易记录列表。

    标红判定：先看条件格式（模拟风险等级列 containsText '高'），
    若无条件格式或无法读取，则回退为模拟风险等级等于红色规则文本（'高'）。
    """
    path = Path(xlsx_path)
    if not path.exists():
        raise FileNotFoundError(f"样本数据不存在: {path}")

    wb = openpyxl.load_workbook(path, data_only=True)
    if DATA_SHEET not in wb.sheetnames:
        raise ValueError(f"缺少工作表: {DATA_SHEET}（实际: {wb.sheetnames}）")
    ws = wb[DATA_SHEET]

    red_texts = _read_red_rule_texts(ws)
    red_texts.add(red_rule_text)

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise ValueError("样本数据为空")
    header = [None if h is None else str(h).strip() or None for h in rows[0]]
    if header[0] != "交易ID":
        raise ValueError(f"表头格式异常，首列应为交易ID，实际: {header[0]}")

    records: list[TransactionRecord] = []
    for raw in rows[1:]:
        if raw is None or raw[0] is None:
            continue
        # 仅保留有效表头列，避免空表头（None/空白）混入字段字典导致 JSON 排序异常
        row_map = {
            header[i]: raw[i]
            for i in range(len(raw))
            if i < len(header) and header[i] is not None
        }
        txn_id = str(row_map.get("交易ID", "")).strip()
        if not txn_id:
            continue

        score = row_map.get(SCORE_COL)
        risk_level = row_map.get(RISK_LEVEL_COL)
        is_unselected = False
        # 已有明确等级的高风险样本即使标红，也属于有标签样本。
        if risk_level is None or str(risk_level) not in {"高", "中", "低"}:
            is_unselected = True

        records.append(
            TransactionRecord(
                txn_id=txn_id,
                customer_id=str(row_map.get("客户ID", "")).strip(),
                fields=row_map,
                is_unselected=is_unselected,
                model_score=float(score) if _is_number(score) else None,
                simulated_hit_count=_to_int(row_map.get(HIT_COUNT_COL)),
                simulated_risk_level=str(risk_level) if risk_level is not None else None,
                simulated_disposal=(
                    str(row_map.get(DISPOSAL_COL)) if row_map.get(DISPOSAL_COL) is not None else None
                ),
                simulated_label=(
                    str(row_map.get(LABEL_COL)) if row_map.get(LABEL_COL) is not None else None
                ),
                extra={"row_data": row_map, "known_sample": not is_unselected},
            )
        )
    return records


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def summarize(records: list[TransactionRecord]) -> dict[str, int]:
    """按来源与模拟风险等级统计样本数量。"""
    total = len(records)
    unselected = sum(1 for r in records if r.is_unselected)
    manual = total - unselected
    levels: dict[str, int] = {}
    for r in records:
        lv = r.simulated_risk_level or "未知"
        levels[lv] = levels.get(lv, 0) + 1
    return {"total": total, "unselected": unselected, "manual": manual, "levels": levels,
            "known": sum(1 for r in records if r.extra.get("known_sample"))}
