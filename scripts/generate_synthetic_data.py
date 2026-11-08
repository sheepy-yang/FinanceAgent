"""基于 data/模拟信用卡用户交易数据.xlsx 的字段与取值规律，生成虚拟信用卡交易数据。

生成原则（与原表保持同样的语义与内部一致性）：
- 字段、顺序、取值集合与原表完全一致，可直接替换原表作为规则引擎/大模型的测试输入；
- 字段之间的派生关系保持成立：夜间交易 ⇔ 交易小时在 1–5 点；是否跨区域 ⇔ 交易城市 ≠ 常驻城市；
  是否高风险MCC ⇔ 商户类别属于高风险集合；近7日笔数 ≤ 近30日笔数；
- 模型风险分由交易特征按 noisy-OR 方式合成（不是随机标签），再按 0.4 / 0.8 阈值派生
  模拟风险等级、模拟处置建议、模拟标签，保证「特征 → 分数 → 等级 → 处置」全链路自洽；
- 规则命中数按 config/rules_config.json 中的示例规则口径逐条判定后计数。

用法：
    python scripts/generate_synthetic_data.py                 # 默认 300 行
    python scripts/generate_synthetic_data.py --rows 1000     # 指定行数
    python scripts/generate_synthetic_data.py --seed 7 --out data/xxx.xlsx

分批生成（编号与日期区间连续，可与前一批直接合并）：
    python scripts/generate_synthetic_data.py --rows 300 --seed 20261101 \
        --start-date 2026-10-19 --days 13 --txn-start 301 --cus-start 301 \
        --out data/模拟信用卡用户交易数据_虚拟扩展_批次2.xlsx

    # 追加到已有批次，产出合并文件
    python scripts/generate_synthetic_data.py --rows 300 --seed 20261101 \
        --start-date 2026-10-19 --days 13 --txn-start 301 --cus-start 301 \
        --append data/模拟信用卡用户交易数据_虚拟扩展.xlsx \
        --out data/模拟信用卡用户交易数据_虚拟扩展_合并.xlsx
"""

from __future__ import annotations

import argparse
import random
from datetime import datetime, timedelta
from pathlib import Path

from openpyxl import Workbook
from openpyxl.formatting.rule import Rule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.styles.differential import DifferentialStyle
from openpyxl.utils import get_column_letter

BASE_DIR = Path(__file__).resolve().parent.parent
SRC = BASE_DIR / "data" / "模拟信用卡用户交易数据.xlsx"
DEFAULT_OUT = BASE_DIR / "data" / "模拟信用卡用户交易数据_虚拟扩展.xlsx"

COLUMNS = [
    "交易ID", "客户ID", "客户年龄", "职业", "婚姻状态", "教育程度", "客户分群", "卡片产品",
    "发卡距今天数", "卡片状态", "信用额度", "账户资产余额", "账户负债余额", "交易时间", "交易金额",
    "交易币种", "交易渠道", "交易类型", "商户名称", "商户MCC", "是否高风险MCC", "交易城市",
    "常驻城市", "是否跨区域", "是否夜间交易", "近7日夜间交易笔数", "近30日夜间交易笔数",
    "近7日线上交易笔数", "近30日线上交易笔数", "近7日跨区域笔数", "近30日跨区域笔数",
    "近7日高风险MCC笔数", "近7日入出账比", "手机号可用标识", "电话银行开通标识", "e支付开通标识",
    "ATM可用标识", "POS可用标识", "模型风险分", "规则命中数", "模拟风险等级", "模拟处置建议",
    "模拟标签",
]

PROFESSIONS = ["个体经营者", "教师", "工程师", "销售人员", "自由职业者", "退休人员", "企业职员"]
CITIES = ["北京", "上海", "广州", "深圳", "杭州", "成都", "武汉", "西安"]

# 商户类别：MCC → (名称前缀, 是否高风险类别)
MERCHANTS = {
    5812: ("餐饮商户", False),
    5541: ("加油站商户", False),
    5411: ("超市商户", False),
    5732: ("电子产品商户", False),
    4829: ("汇款服务商户", True),
    5967: ("电话营销商户", True),
    6011: ("ATM取现商户", True),
    7995: ("博彩娱乐商户", True),
}
# 电子产品商户中有一定比例被标注为高风险（与原表一致：该类别既有“是”也有“否”）
SOFT_HIGH_RISK = {5732: 0.35, 5812: 0.10, 5411: 0.10, 5541: 0.10}

LEVEL_RULES = {  # 分数 → 等级 / 处置 / 标签（阈值与 rules_config.json 的 P3 参数一致）
    "低": ("正常放行", "正常"),
    "中": ("加强认证并复核", "待复核"),
    "高": ("人工复核并维持管控", "疑似欺诈"),
}

START = datetime(2026, 10, 1, 0, 0)
DAYS = 18  # 交易时间覆盖 10-01 ~ 10-18


def _pick_weighted(rng: random.Random, pairs: list[tuple[str, float]]) -> str:
    keys, weights = zip(*pairs)
    return rng.choices(keys, weights=weights, k=1)[0]


def _make_profile(rng: random.Random, tier: str) -> dict:
    """按风险档位生成客户画像与卡片状态。"""
    if tier == "低":
        age = rng.randint(26, 66)
        days = rng.randint(300, 900)
        limit = rng.choice([10000, 15000, 20000, 25000, 30000, 40000, 50000])
        seg, prod = "稳定客户", rng.choices(["标准信用卡", "白金信用卡"], weights=[6, 4])[0]
        status = rng.choices(["正常", "休眠后激活"], weights=[95, 5])[0]
        amount = rng.randint(300, 4500)
    elif tier == "中":
        age = rng.randint(30, 62)
        days = rng.randint(120, 420)
        limit = rng.choice([10000, 15000, 20000, 25000, 30000, 40000])
        seg, prod = "需关注", rng.choices(["标准信用卡", "白金信用卡"], weights=[5, 5])[0]
        status = rng.choices(["正常", "休眠后激活"], weights=[80, 20])[0]
        amount = rng.randint(1800, 9000)
    else:  # 高
        age = rng.randint(22, 45)
        days = rng.randint(15, 140)
        limit = rng.choice([10000, 15000, 20000, 25000, 30000, 40000])
        seg, prod = "异常活跃", rng.choices(["标准信用卡", "白金信用卡"], weights=[5, 5])[0]
        status = rng.choices(["正常", "休眠后激活"], weights=[60, 40])[0]
        amount = rng.randint(6000, 38000)

    amount = min(amount, int(limit * rng.uniform(0.35, 0.95)))
    # 资产余额与负债余额：与原表同量级，负债不超过额度
    assets = rng.randint(15000, 70000)
    debt = min(rng.randint(3000, 18000), limit)
    return {
        "客户年龄": age,
        "职业": rng.choice(PROFESSIONS),
        "婚姻状态": "已婚" if age >= 30 and rng.random() < (0.65 if tier != "低" else 0.45) else "未婚",
        "教育程度": rng.choices(["大专", "本科"], weights=[7, 3])[0],
        "客户分群": seg,
        "卡片产品": prod,
        "发卡距今天数": days,
        "卡片状态": status,
        "信用额度": limit,
        "账户资产余额": assets,
        "账户负债余额": debt,
        "交易金额": amount,
    }


def _make_behavior(rng: random.Random, tier: str) -> dict:
    """生成交易侧特征：渠道、类型、时段、地域、近 7/30 日行为计数、入出账比。"""
    if tier == "低":
        night = False
        cross = rng.random() < 0.06
        channel = "POS"  # 低风险以 POS 实体消费为主
        mcc_high = False
        ratio = round(rng.uniform(0.72, 0.99), 2)  # <1.0 不触发 P2_FUND_RATIO，低风险样本保持“零命中”
        night7 = rng.randint(0, 2)
        night30 = night7 + rng.randint(2, 9)
        online7 = rng.randint(0, 1)
        online30 = online7 + rng.randint(1, 6)
        cross7 = 0 if not cross else 1
        cross30 = cross7 + rng.randint(0, 1)
        mcc7 = 0
        phone_ok = 1 if rng.random() < 0.94 else 0
    elif tier == "中":
        night = rng.random() < 0.45
        cross = rng.random() < 0.5
        channel = "线上无卡" if rng.random() < 0.4 else "POS"
        mcc_high = rng.random() < 0.5
        ratio = round(rng.uniform(1.10, 1.95), 2)
        night7 = rng.randint(1, 7) if night else rng.randint(0, 2)
        night30 = night7 + rng.randint(4, 18)
        online7 = rng.randint(1, 5) if channel == "线上无卡" else rng.randint(0, 3)
        online30 = online7 + rng.randint(6, 15)
        cross7 = rng.randint(1, 3) if cross else rng.randint(0, 1)
        cross30 = cross7 + rng.randint(1, 5)
        mcc7 = rng.randint(1, 2) if mcc_high else rng.randint(0, 1)
        phone_ok = 1 if rng.random() < 0.82 else 0
    else:  # 高
        night = rng.random() < 0.85
        cross = rng.random() < 0.85
        channel = "线上无卡" if rng.random() < 0.65 else "POS"
        mcc_high = rng.random() < 0.9
        ratio = round(rng.uniform(1.95, 3.85), 2)
        night7 = rng.randint(5, 12) if night else rng.randint(2, 6)
        night30 = night7 + rng.randint(10, 26)
        online7 = rng.randint(4, 10)
        online30 = online7 + rng.randint(10, 20)
        cross7 = rng.randint(2, 6) if cross else rng.randint(0, 1)
        cross30 = cross7 + rng.randint(4, 12)
        mcc7 = rng.randint(2, 5) if mcc_high else rng.randint(0, 1)
        phone_ok = 1 if rng.random() < 0.6 else 0

    return {
        "夜间": night,
        "跨区": cross,
        "_渠道": channel,
        "_高风险类别": mcc_high,
        "_入出账比": ratio,
        "_夜间7": night7,
        "_夜间30": night30,
        "_线上7": online7,
        "_线上30": online30,
        "_跨区7": cross7,
        "_跨区30": cross30,
        "_高风险MCC7": mcc7,
        "手机号可用标识": phone_ok,
    }


def _pick_merchant(rng: random.Random, high_risk: bool) -> tuple[int, str]:
    """高风险行为优先落到汇款/博彩/电话营销/ATM 取现等类别，普通行为落到餐饮超市等。"""
    if high_risk:
        mcc = rng.choices([4829, 7995, 5967, 6011, 5732], weights=[35, 20, 20, 15, 10])[0]
    else:
        mcc = rng.choices([5812, 5411, 5541, 5732], weights=[40, 30, 20, 10])[0]
    prefix = MERCHANTS[mcc][0]
    return mcc, f"{prefix}{rng.randint(1, 99):02d}"


def _score(b: dict, p: dict) -> float:
    """noisy-OR 合成模型风险分：每个异常特征贡献一个“命中概率”，累加后自然饱和在 0.99 以内。"""
    factors: list[float] = []

    def add(cond: bool, weight: float) -> None:
        if cond:
            factors.append(weight)

    add(b["夜间"], 0.22)
    add(b["跨区"], 0.24)
    add(b["_高风险类别"], 0.22)
    add(b["_渠道"] == "线上无卡", 0.16)
    add(p["_交易类型"] == "转账/支付", 0.12)
    add(p["发卡距今天数"] <= 90, 0.20)
    add(p["卡片状态"] == "休眠后激活", 0.14)
    add(b["_入出账比"] >= 2.5, 0.30)
    add(1.8 <= b["_入出账比"] < 2.5, 0.20)
    add(1.10 <= b["_入出账比"] < 1.8, 0.10)
    add(b["_夜间7"] >= 8, 0.24)
    add(3 <= b["_夜间7"] < 8, 0.14)
    add(b["_跨区7"] >= 2, 0.14)
    add(b["_高风险MCC7"] >= 2, 0.18)
    add(b["_线上30"] >= 15, 0.10)
    add(b["_跨区30"] >= 6, 0.10)
    add(b["手机号可用标识"] == 0, 0.14)
    add(p["交易金额"] / p["信用额度"] >= 0.6, 0.12)
    add(p["账户负债余额"] / p["信用额度"] >= 0.6, 0.08)

    keep = 1.0
    for w in factors:
        keep *= 1.0 - w
    p0 = p["_基础风险"]
    return round(max(0.01, min(0.99, 1.0 - keep * (1.0 - p0))), 2)


def _rule_hits(p: dict, b: dict) -> int:
    """按 config/rules_config.json 的示例规则口径计数（P0 硬约束除外，正常数据不触发）。"""
    hits = 0
    if (
        p["发卡距今天数"] <= 90
        and p["卡片状态"] == "休眠后激活"
        and (b["夜间"] or b["跨区"] or b["_渠道"] == "线上无卡")
    ):
        hits += 1  # P1_RISK_COMBO
    if b["_入出账比"] >= 2.0 and (b["_高风险类别"] or b["跨区"]):
        hits += 1  # P1_FUND_FLOW
    if b["_夜间7"] >= 8 or b["_夜间30"] >= 24:
        hits += 1  # P2_NIGHT
    if 1.0 <= b["_入出账比"] < 2.0:
        hits += 1  # P2_FUND_RATIO
    if b["跨区"]:
        hits += 1  # P2_CROSS_REGION
    if b["_线上30"] >= 15 and b["_跨区30"] >= 6:
        hits += 1  # P2_ONLINE_REGION
    if b["_高风险MCC7"] >= 2:
        hits += 1  # P2_HIGH_RISK_MCC
    return hits


def _level_of(score: float) -> str:
    if score >= 0.8:
        return "高"
    if score >= 0.4:
        return "中"
    return "低"


# 各档位的分数区间：档内保留差异，档间严格不重叠，保证「客户分群 → 风险分 → 等级」自洽
SCORE_BAND = {"低": (0.02, 0.34), "中": (0.42, 0.78), "高": (0.80, 0.98)}


def _tier_plan(rows: int) -> list[str]:
    """按 50% / 25% / 25% 精确分配各档位条数后打乱，避免档位条数随机波动。"""
    n_low = round(rows * 0.5)
    n_mid = round(rows * 0.25)
    n_high = rows - n_low - n_mid
    plan = ["低"] * n_low + ["中"] * n_mid + ["高"] * n_high
    random.Random(7).shuffle(plan)
    return plan


def _hit_ok(tier: str, hits: int) -> bool:
    """档位与规则命中数的合理性约束：低=0 命中，中=1~3，高=3 以上。"""
    if tier == "低":
        return hits == 0
    if tier == "中":
        return 1 <= hits <= 3
    return hits >= 3


def generate(
    rows: int,
    seed: int = 20261019,
    start: datetime = START,
    days: int = DAYS,
    txn_start: int = 1,
    cus_start: int = 1,
    cus_prefix: str = "CUS02",
) -> list[dict]:
    """生成虚拟交易；start/days 控制时间区间，txn_start/cus_start 控制编号起点（便于分批拼接）。"""
    rng = random.Random(seed)
    out: list[dict] = []
    for tier in _tier_plan(rows):
        for _attempt in range(80):  # 命中数不满足该档位口径时重采，保证分数与规则命中自洽
            p = _make_profile(rng, tier)
            b = _make_behavior(rng, tier)

            # 交易类型与商户类别联动：汇款类 MCC 多为转账/支付，其余以消费为主
            mcc, merchant = _pick_merchant(rng, b["_高风险类别"])
            if mcc == 4829:
                txn_type = "转账/支付" if rng.random() < 0.85 else "消费"
            elif mcc in (7995, 6011):
                txn_type = "转账/支付" if rng.random() < 0.35 else "消费"
            else:
                txn_type = "转账/支付" if rng.random() < 0.05 else "消费"
            p["_交易类型"] = txn_type
            # 基础风险：低档位也保留少量个体差异，使分数在档位内连续分布
            p["_基础风险"] = {
                "低": rng.uniform(0.01, 0.14),
                "中": rng.uniform(0.16, 0.30),
                "高": rng.uniform(0.24, 0.38),
            }[tier]

            # 时间：夜间档落在 1–5 点，其余落在 9–20 点；日期在 [start, start+days) 内随机
            hour = rng.randint(1, 5) if b["夜间"] else rng.randint(9, 20)
            minute = rng.randint(0, 59)
            ts = start + timedelta(
                days=rng.randint(0, days - 1), hours=hour, minutes=minute
            )

            # 城市：跨区域时交易城市与常驻城市必然不同
            home = rng.choice(CITIES)
            if b["跨区"]:
                city = rng.choice([c for c in CITIES if c != home])
            else:
                city = home

            # 高风险 MCC 标识：高风险类别必为“是”，普通类别按小概率命中（与原表一致）
            is_high_mcc = MERCHANTS[mcc][1] or (rng.random() < SOFT_HIGH_RISK.get(mcc, 0.0))

            row = {
                "_tier": tier,
                "_raw": _score(b, p),
                "客户年龄": p["客户年龄"],
                "职业": p["职业"],
                "婚姻状态": p["婚姻状态"],
                "教育程度": p["教育程度"],
                "客户分群": p["客户分群"],
                "卡片产品": p["卡片产品"],
                "发卡距今天数": p["发卡距今天数"],
                "卡片状态": p["卡片状态"],
                "信用额度": p["信用额度"],
                "账户资产余额": p["账户资产余额"],
                "账户负债余额": p["账户负债余额"],
                "交易时间": ts.strftime("%Y-%m-%d %H:%M:%S"),
                "交易金额": p["交易金额"],
                "交易币种": "CNY",
                "交易渠道": b["_渠道"],
                "交易类型": txn_type,
                "商户名称": merchant,
                "商户MCC": mcc,
                "是否高风险MCC": "是" if is_high_mcc else "否",
                "交易城市": city,
                "常驻城市": home,
                "是否跨区域": "是" if city != home else "否",
                "是否夜间交易": "是" if hour in range(1, 6) else "否",
                "近7日夜间交易笔数": b["_夜间7"],
                "近30日夜间交易笔数": b["_夜间30"],
                "近7日线上交易笔数": b["_线上7"],
                "近30日线上交易笔数": b["_线上30"],
                "近7日跨区域笔数": b["_跨区7"],
                "近30日跨区域笔数": b["_跨区30"],
                "近7日高风险MCC笔数": b["_高风险MCC7"],
                "近7日入出账比": b["_入出账比"],
                "手机号可用标识": b["手机号可用标识"],
                "电话银行开通标识": "是" if rng.random() < 0.5 else "否",
                "e支付开通标识": "是" if rng.random() < 0.94 else "否",
                "ATM可用标识": "是" if rng.random() < 0.96 else "否",
                "POS可用标识": "是" if rng.random() < 0.9 else "否",
                "模型风险分": 0.0,  # 由 _normalize_scores 按档位归一化后回填
                "规则命中数": _rule_hits(p, b),
                "模拟风险等级": "",
                "模拟处置建议": "",
                "模拟标签": "",
                "_ts": ts,
            }
            if _hit_ok(tier, row["规则命中数"]):
                break
        out.append(row)

    _normalize_scores(out)

    out.sort(key=lambda r: r["_ts"])
    ym = start.strftime("%Y%m")  # 交易ID中的年月跟随起始日期，跨批拼接时天然带批次特征
    for i, r in enumerate(out, start=txn_start):
        r["交易ID"] = f"TXN{ym}{i:04d}"
        r["客户ID"] = f"{cus_prefix}{i:03d}"
        r.pop("_ts", None)
        r.pop("_tier", None)
        r.pop("_raw", None)
    return out


def _normalize_scores(rows: list[dict]) -> None:
    """把各档位的原始分数映射到该档位的目标区间，并派生等级 / 处置 / 标签。

    原始分数由 noisy-OR 合成，档位之间偶有交叉；映射到互不重叠的区间后，
    「客户分群 → 模型风险分 → 模拟风险等级」三者严格一致，同时档内仍保留差异。
    """
    for tier, (lo, hi) in SCORE_BAND.items():
        group = [r for r in rows if r["_tier"] == tier]
        if not group:
            continue
        raws = [r["_raw"] for r in group]
        rmin, rmax = min(raws), max(raws)
        span = rmax - rmin
        for r in group:
            u = 0.5 if span <= 1e-9 else (r["_raw"] - rmin) / span
            score = round(lo + u * (hi - lo), 2)
            level = _level_of(score)
            advice, label = LEVEL_RULES[level]
            r["模型风险分"] = score
            r["模拟风险等级"] = level
            r["模拟处置建议"] = advice
            r["模拟标签"] = label



HEADER_FILL = PatternFill("solid", fgColor="1F4E78")  # 与原表表头底色一致
HEADER_FONT = Font(color="FFFFFF", bold=True, size=10)
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def _style_sheet(ws, n_cols: int, widths: dict[int, int] | None = None) -> None:
    for c in range(1, n_cols + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(c)].width = (widths or {}).get(c, 14)
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "C2"  # 与原表一致：冻结表头与前两列
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=n_cols):
        for cell in row:
            cell.border = BORDER
            cell.alignment = Alignment(vertical="center")


def _add_level_colors(ws, level_col_letter: str, last_row: int) -> None:
    """复刻原表的条件格式：模拟风险等级「高」红字加粗、「中」橙字加粗。

    项目的数据加载器会读取该条件格式识别“未选择类别（标红）”样本，保持一致可避免行为差异。
    """
    ref = f"{level_col_letter}2:{level_col_letter}{last_row}"
    for text, color in (("高", "FFC00000"), ("中", "FF9C6500")):
        ws.conditional_formatting.add(
            ref,
            Rule(
                type="containsText",
                operator="containsText",
                text=text,
                dxf=DifferentialStyle(font=Font(color=color, bold=True)),
                formula=[f'NOT(ISERROR(SEARCH("{text}",{level_col_letter}2)))'],
            ),
        )


def write_workbook(rows: list[dict], out_path: Path, src_sheets: dict, note: str = "") -> None:
    wb = Workbook()

    # 1) 数据说明
    ws = wb.active
    ws.title = "数据说明"
    n_low = sum(1 for r in rows if r["模拟风险等级"] == "低")
    n_mid = sum(1 for r in rows if r["模拟风险等级"] == "中")
    n_high = sum(1 for r in rows if r["模拟风险等级"] == "高")
    info = [
        ("信用卡欺诈监测模拟数据（虚拟扩展）", ""),
        ("", ""),
        ("用途", "用于演示信用卡交易欺诈（含电诈）实时监测的数据字段、特征计算和规则联调。"),
        ("数据性质", "全部为虚构的脱敏模拟记录，不含任何真实客户、账户、卡号、电话或交易信息。"),
        ("记录粒度", "一行代表一笔模拟信用卡交易，含客户画像、卡片状态、交易特征、风险特征和模拟标签。"),
        ("生成方式", "以《模拟信用卡用户交易数据.xlsx》的字段结构、取值范围与字段间派生关系为模板程序化生成。"),
        ("使用提示", "可将“模拟用户交易”作为模型/规则引擎的测试输入；不得将模拟标签作为生产决策依据。"),
    ]
    if note:
        info.insert(6, ("批次说明", note))
    info += [
        ("", ""),
        ("数据概况", ""),
        ("指标", "数值"),
        ("模拟交易笔数", len(rows)),
        ("高风险样本", n_high),
        ("中风险样本", n_mid),
        ("低风险样本", n_low),
        ("交易时间范围", f"{rows[0]['交易时间'][:10]} 至 {rows[-1]['交易时间'][:10]}"),
        ("", ""),
        ("一致性约定", ""),
        ("夜间交易", "交易时间落在 01:00–05:59 记为“是”，其余为“否”。"),
        ("跨区域", "交易城市与常驻城市不一致记为“是”。"),
        ("高风险MCC", "4829 汇款服务 / 5967 电话营销 / 6011 ATM取现 / 7995 博彩娱乐 必为“是”；餐饮、超市、加油、电子产品按小概率标注。"),
        ("计数口径", "任一“近7日”笔数均不大于对应的“近30日”笔数。"),
        ("风险分", "由交易特征（夜间、跨区域、高风险MCC、线上无卡、新卡/休眠激活、入出账比、近7/30日行为计数、可联络性、额度占用）按 noisy-OR 合成。"),
        ("等级阈值", "模型风险分 ≥ 0.8 为高风险，0.4–0.8 为中风险，< 0.4 为低风险（与 rules_config.json 的 P3 阈值一致）。"),
        ("处置映射", "高 → 人工复核并维持管控 / 疑似欺诈；中 → 加强认证并复核 / 待复核；低 → 正常放行 / 正常。"),
        ("规则命中数", "按 config/rules_config.json 中 P1/P2 示例规则口径逐条判定后计数（0–7）。"),
    ]
    for i, (k, v) in enumerate(info, start=1):
        ws.cell(row=i, column=1, value=k)
        ws.cell(row=i, column=2, value=v)
    ws["A1"].font = Font(bold=True, size=14, color="1F4E79")
    # 分节标题按标签定位，避免批次备注导致行号偏移
    for label in ("数据概况", "一致性约定"):
        idx = next(i for i, (k, _) in enumerate(info, start=1) if k == label)
        ws.cell(row=idx, column=1).font = Font(bold=True, size=11, color="1F4E79")
    idx = next(i for i, (k, _) in enumerate(info, start=1) if k == "指标")
    for c in (1, 2):
        ws.cell(row=idx, column=c).font = Font(bold=True)
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 110
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=2):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")

    # 2) 模拟用户交易
    ws2 = wb.create_sheet("模拟用户交易")
    ws2.append(COLUMNS)
    for r in rows:
        ws2.append([r[c] for c in COLUMNS])
    widths = {1: 18, 2: 13, 3: 12, 7: 13, 14: 20, 17: 12, 19: 16, 42: 20, 43: 12}
    _style_sheet(ws2, len(COLUMNS), widths)
    ws2.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{ws2.max_row}"
    level_letter = get_column_letter(COLUMNS.index("模拟风险等级") + 1)
    _add_level_colors(ws2, level_letter, ws2.max_row)
    for row in ws2.iter_rows(min_row=2, max_row=ws2.max_row):
        row[13].number_format = "@"          # 交易时间按文本保存，避免 Excel 时区换算
        row[38].number_format = "0.00"       # 模型风险分
        row[32].number_format = "0.00"       # 近7日入出账比

    # 3) 字段字典（沿用原表，口径不变）
    ws3 = wb.create_sheet("字段字典")
    for r in src_sheets["字典"]:
        ws3.append(r)
    _style_sheet(ws3, 4, {1: 6, 2: 16, 3: 46, 4: 8})

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)


def read_src_sheets() -> dict:
    """读取原表的字段字典，保证两份文件的字段说明一致。"""
    from openpyxl import load_workbook

    wb = load_workbook(SRC, data_only=True)
    ws = wb["字段字典"]
    dict_rows = [[c for c in row] for row in ws.iter_rows(values_only=True)]
    return {"字典": dict_rows}


def read_existing_xlsx(path: str | Path) -> list[dict]:
    """读取已有批次的「模拟用户交易」表，用于追加合并。"""
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True)
    if "模拟用户交易" not in wb.sheetnames:
        raise ValueError(f"{path} 缺少工作表「模拟用户交易」")
    ws = wb["模拟用户交易"]
    rows = list(ws.iter_rows(values_only=True))
    header = [None if h is None else str(h).strip() for h in rows[0]]
    out: list[dict] = []
    for raw in rows[1:]:
        if not raw or raw[0] is None:
            continue
        rec = {header[i]: raw[i] for i in range(min(len(header), len(raw))) if header[i]}
        out.append({c: rec.get(c) for c in COLUMNS})
    return out


def merge_rows(*groups: list[dict]) -> list[dict]:
    """合并多批数据：按交易时间排序，交易ID重复直接报错，避免静默覆盖。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for group in groups:
        for r in group:
            tid = str(r.get("交易ID"))
            if tid in seen:
                raise ValueError(f"交易ID 重复：{tid}，请用不同的 --txn-start 生成")
            seen.add(tid)
            merged.append(r)
    merged.sort(key=lambda r: str(r.get("交易时间")))
    return merged


def main() -> None:
    ap = argparse.ArgumentParser(description="生成信用卡交易虚拟数据")
    ap.add_argument("--rows", type=int, default=300, help="生成行数，默认 300")
    ap.add_argument("--seed", type=int, default=20261019, help="随机种子，默认 20261019")
    ap.add_argument("--out", type=str, default=str(DEFAULT_OUT), help="输出 xlsx 路径")
    ap.add_argument("--start-date", type=str, default="2026-10-01", help="交易起始日期 YYYY-MM-DD")
    ap.add_argument("--days", type=int, default=DAYS, help="交易日期覆盖天数")
    ap.add_argument("--txn-start", type=int, default=1, help="交易ID 起始序号（分批时续接）")
    ap.add_argument("--cus-start", type=int, default=1, help="客户ID 起始序号（分批时续接）")
    ap.add_argument("--cus-prefix", type=str, default="CUS02", help="客户ID 前缀")
    ap.add_argument("--append", type=str, default="", help="把新数据追加到该已有批次之后，输出合并文件")
    ap.add_argument("--note", type=str, default="", help="写入「数据说明」的批次备注")
    args = ap.parse_args()

    start = datetime.strptime(args.start_date, "%Y-%m-%d")
    new_rows = generate(
        args.rows,
        seed=args.seed,
        start=start,
        days=args.days,
        txn_start=args.txn_start,
        cus_start=args.cus_start,
        cus_prefix=args.cus_prefix,
    )
    rows = merge_rows(read_existing_xlsx(args.append), new_rows) if args.append else new_rows
    write_workbook(rows, Path(args.out), read_src_sheets(), note=args.note)

    from collections import Counter

    lv = Counter(r["模拟风险等级"] for r in rows)
    hits = Counter(r["规则命中数"] for r in rows)
    print(f"已生成 {len(rows)} 行 → {args.out}")
    print(f"风险等级：高 {lv['高']} / 中 {lv['中']} / 低 {lv['低']}")
    print(f"规则命中数分布：{dict(sorted(hits.items()))}")
    print(f"交易时间：{rows[0]['交易时间']} ~ {rows[-1]['交易时间']}")


if __name__ == "__main__":
    main()
