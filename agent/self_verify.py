"""本批独立模型参考意见驱动的规则校准，附原已知样本回归保护。

评分参考库、教师参考意见和最终规则判定分别保存。本批模型分数与参考结论
固定后，搜索既有白名单参数的一步候选：本批一致数须净增，且原已知样本中
先前判对的交易不得新增退步，回归漏报/误报也不得增加。通过才持久化参数、
版本和白盒记录。仅含最终规则标签的旧反馈及本地兜底结果不作教师参照。
冷却窗口沿用既有持久化规则；显式离线脚本可单独选择known模式。
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import llm as llm_mod
from .agent import AssessmentResult, FraudAgent
from .data_loader import TransactionRecord
from .known_samples import default_library
from .rule_config import persist_config
from .database import ThreadLocalDatabase

# 反馈池 / 白盒记录文件（相对工程根定位）
POOL_FILE = "data/feedback_pool.jsonl"  # 旧版 JSONL（兼容迁移源，不再写入）
POOL_DB = "data/fraud_agent.db"         # 新版 SQLite 主存储
LOG_FILE = "rules.md"

# 判定五列 + 结论的输出键
FIVE_COLS = llm_mod.FIVE_COLS
CONCLUSIONS = llm_mod.CONCLUSIONS

# 参与阈值适配的参数白名单：rule_id -> {param: (下限, 上限, 步进类型)}
# int_step=True 表示按整数步进（如笔数阈值）；float 按乘以系数的步进
# 只列入"会真正影响风险等级/判定结论"的参数：P2_FUND_RATIO、P2_CROSS_REGION
# 仅作为命中计数与依据展示，不改变风险等级，调整它们只会在白盒记录里制造噪声。
PARAM_LIMITS: dict[str, dict[str, dict[str, Any]]] = {
    "P2_NIGHT": {
        "night_7d": {"min": 1, "max": 48, "int_step": True, "label": "近7日夜间笔数阈值"},
        "night_30d": {"min": 1, "max": 96, "int_step": True, "label": "近30日夜间笔数阈值"},
    },
    "P1_RISK_COMBO": {
        "night_7d": {"min": 1, "max": 48, "int_step": True, "label": "组合规则-近7日夜间笔数"},
        "night_30d": {"min": 1, "max": 96, "int_step": True, "label": "组合规则-近30日夜间笔数"},
        "cross_region_30d": {"min": 1, "max": 30, "int_step": True, "label": "组合规则-近30日跨区域笔数"},
    },
    "P2_ONLINE_REGION": {
        "online_30d": {"min": 1, "max": 60, "int_step": True, "label": "近30日线上笔数阈值"},
        "cross_region_30d": {"min": 1, "max": 30, "int_step": True, "label": "近30日跨区域笔数阈值"},
    },
    "P2_HIGH_RISK_MCC": {
        "high_risk_mcc_7d": {"min": 1, "max": 30, "int_step": True, "label": "近7日高风险MCC笔数阈值"},
    },
    "P1_FUND_FLOW": {
        "in_out_ratio_min": {"min": 1.2, "max": 3.0, "int_step": False, "label": "入出账比阈值"},
    },
    "P3_LOW_RECOVERY": {
        "score_max": {"min": 0.20, "max": 0.45, "int_step": False, "label": "低风险恢复分数上限"},
    },
}

# 参数对应的判定输入。分数上限使用校准时固定的风险分。
EVIDENCE_FIELDS = {
    "night_7d": ("night_7d", "近7日夜间交易笔数"),
    "night_30d": ("night_30d", "近30日夜间交易笔数"),
    "cross_region_30d": ("cross_region_30d", "近30日跨区域笔数"),
    "online_30d": ("online_30d", "近30日线上交易笔数"),
    "high_risk_mcc_7d": ("high_risk_mcc_7d", "近7日高风险MCC笔数"),
    "in_out_ratio_min": ("in_out_ratio", "近7日入出账比"),
    "score_max": (None, "风险分"),
}

# 单次自适配最多分析多少笔新样本（超出时取本批最新的 N 笔）
ANALYZE_LIMIT = 500
# 单次自适配最多采纳多少项参数调整（防一次性大幅改动规则集）
MAX_ADJUSTMENTS = 6
# 参数冷却窗口：同一参数在最近 N 个自适配批次内不再重复调整（跨进程持久化）
COOLDOWN_BATCHES = 2

# 引擎风险等级 → 三类结论（与大模型输出口径对齐，用于计算"本批一致率"）
CONCLUSION_OF_LEVEL = {
    "高": "电诈风险",
    "中": "人工复核",
    "低": "正常",
    "数据不完整": "人工复核",
}


# ---------------------------------------------------------------------------
# 反馈池
# ---------------------------------------------------------------------------
class FeedbackPool(ThreadLocalDatabase):
    """新样本反馈池：SQLite 持久化（data/fraud_agent.db）。

    兼容旧版 JSONL（data/feedback_pool.jsonl）：若数据库为空且 JSONL 存在，
    自动一次性迁移入库；迁移后仅写入 SQLite。
    """

    def __init__(
        self,
        base_dir: str | Path,
        pool_rel: str = POOL_FILE,
        db_rel: str = POOL_DB,
    ) -> None:
        self.base = Path(base_dir)
        self.pool_path = self.base / pool_rel
        self.db_path = self.base / db_rel
        self._conn: sqlite3.Connection | None = None
        self._init_db()
        self._migrate_legacy()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def _init_db(self) -> None:
        conn = self._connect()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feedback (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                sample_json TEXT    NOT NULL,
                feedback_at TEXT    NOT NULL
            )
            """
        )
        conn.commit()

    def _migrate_legacy(self) -> None:
        """旧版 JSONL 一次性迁移入库（数据库非空则跳过）。"""
        if not self.pool_path.exists():
            return
        conn = self._connect()
        row = conn.execute("SELECT COUNT(*) AS c FROM feedback").fetchone()
        if row and row["c"] > 0:
            return
        migrated = 0
        for line in self.pool_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                sample = json.loads(line)
            except json.JSONDecodeError:
                continue
            at = sample.get("feedback_at") or time.strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO feedback (sample_json, feedback_at) VALUES (?, ?)",
                (json.dumps(sample, ensure_ascii=False), at),
            )
            migrated += 1
        conn.commit()
        if migrated:
            # 迁移成功后把旧 JSONL 改名备份，避免下次重复迁移
            backup = self.pool_path.with_suffix(".jsonl.bak")
            try:
                self.pool_path.rename(backup)
            except OSError:
                pass

    def _load_all(self) -> list[dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT sample_json FROM feedback ORDER BY id"
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                items.append(json.loads(row["sample_json"]))
            except (json.JSONDecodeError, TypeError):
                continue
        return items

    def add(self, sample: dict[str, Any]) -> None:
        """追加一条反馈样本（含特征、判定五列、结论、时间）。"""
        sample = dict(sample)
        sample.setdefault("feedback_at", time.strftime("%Y-%m-%d %H:%M:%S"))
        conn = self._connect()
        conn.execute(
            "INSERT INTO feedback (sample_json, feedback_at) VALUES (?, ?)",
            (json.dumps(sample, ensure_ascii=False), sample["feedback_at"]),
        )
        conn.commit()

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._connect().execute("SELECT sample_json FROM feedback ORDER BY id DESC LIMIT ?", (max(0, limit),)).fetchall()
        items = []
        for row in reversed(rows):
            try:
                items.append(json.loads(row["sample_json"]))
            except (json.JSONDecodeError, TypeError):
                continue
        return items

    def count(self) -> int:
        conn = self._connect()
        row = conn.execute("SELECT COUNT(*) AS c FROM feedback").fetchone()
        return int(row["c"]) if row else 0


# ---------------------------------------------------------------------------
# 大模型判定结果缓存（避免对已判定数据重复调用大模型、过度消耗 token）
# ---------------------------------------------------------------------------
# 特征指纹需排除的"判定结果列"：这些列是验证依据/模型输出，不属于输入特征，
# 排除后相同的交易特征才能命中同一缓存，避免样本预填的五列影响指纹。
CACHE_EXCLUDED_KEYS = frozenset(
    FIVE_COLS
    + ["结论", "依据", "样本来源", "样本模型风险分", "判定来源", "feedback_at",
       "参考风险等级", "参考结论", "大模型参考风险等级", "大模型参考结论", "大模型参考风险分", "大模型参考依据"]
)


class AssessCache(ThreadLocalDatabase):
    """大模型判定结果缓存：按 交易ID + 客户ID + 特征指纹 复用既有判定。

    存储：data/fraud_agent.db -> assess_cache 表（与反馈池同库）。
    - 只有"大模型成功判定"的结果才写入缓存（本地引擎兜底结果每次重算，
      规则动态变化后不会被旧缓存误导，且引擎判定不消耗 token）；
    - 命中缓存直接复用，不再调用大模型，不重复入反馈池、不重复触发自适配。

    指纹口径：对交易字段排除判定结果列后规范化排序 JSON 的 sha256。
    """

    def __init__(self, base_dir: str | Path, db_rel: str = POOL_DB) -> None:
        self.base = Path(base_dir)
        self.db_path = self.base / db_rel
        self._conn: sqlite3.Connection | None = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def _init_db(self) -> None:
        conn = self._connect()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS assess_cache (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                txn_id      TEXT    NOT NULL,
                customer_id TEXT    NOT NULL DEFAULT '',
                fingerprint TEXT    NOT NULL,
                rule_fp     TEXT    NOT NULL DEFAULT '',
                result_json TEXT    NOT NULL,
                cached_at   TEXT    NOT NULL
            )
            """
        )
        # 兼容存量表：早期版本无规则指纹列，补齐后旧缓存（rule_fp=''）自动失效，
        # 规则不变时由新的规则感知键重新落库
        cols = {row[1] for row in conn.execute("PRAGMA table_info(assess_cache)").fetchall()}
        if "rule_fp" not in cols:
            conn.execute(
                "ALTER TABLE assess_cache ADD COLUMN rule_fp TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_assess_cache_key "
            "ON assess_cache (txn_id, customer_id, fingerprint, rule_fp)"
        )
        conn.commit()

    @staticmethod
    def rules_fingerprint(rules: list[dict[str, Any]], model: str = "", reference_version: str | None = None,
                          *, profile: str = "", base_url: str = "") -> str:
        """计算当前生效规则的指纹：仅取影响判定结果的字段
        （rule_id / priority / enabled / params），排序规范化后 sha256。

        规则不变（含自适配后仍无实质性变更）时指纹不变 -> 命中历史大模型
        判定直接复用；规则参数、启停或优先级任一变化 -> 指纹变化 -> 旧缓存
        失效并重新调用大模型，避免复用过期规则下的判定。

        model：大模型名称。同一笔交易在不同模型下的判定结果口径不同，
        把模型并入指纹可让缓存按模型隔离，切换模型后不复用其他模型的结果。
        """
        import hashlib

        def norm_params(p: Any) -> str:
            if isinstance(p, (dict, list)):
                return json.dumps(p, ensure_ascii=False, sort_keys=True, default=str)
            return str(p)

        key = sorted(
            (
                str(r.get("rule_id")),
                str(r.get("priority") or ""),
                bool(r.get("enabled")),
                norm_params(r.get("params")),
            )
            for r in rules
        )
        payload = json.dumps(
            {"rules": key, "model": str(model or ""), "profile": profile, "base_url": base_url.rstrip("/"),
             "assessment_contract": "validated-batch-reference-v3",
             "known_samples": reference_version or default_library().version},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def fingerprint(fields: dict[str, Any]) -> str:
        """计算交易特征指纹：排除判定结果列后规范化排序 JSON 的 sha256。"""
        import hashlib

        clean = {
            str(k): v
            for k, v in dict(fields).items()
            if str(k) not in CACHE_EXCLUDED_KEYS and v is not None and str(v) != ""
        }
        payload = json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(
        self,
        txn_id: str,
        customer_id: str,
        fingerprint: str,
        rule_fp: str = "",
    ) -> dict[str, Any] | None:
        """按交易三要素 + 规则指纹查缓存；命中返回完整判定结果 dict，未命中返回 None。

        规则指纹变化（规则被调整/自适配）时同一交易键不再命中，由调用方重新
        调用大模型后以新规则指纹写入，避免复用过期规则下的判定。
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT result_json FROM assess_cache "
            "WHERE txn_id = ? AND customer_id = ? AND fingerprint = ? AND rule_fp = ? "
            "ORDER BY id DESC LIMIT 1",
            (str(txn_id), str(customer_id or ""), str(fingerprint), str(rule_fp or "")),
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["result_json"])
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None

    def put(
        self,
        txn_id: str,
        customer_id: str,
        fingerprint: str,
        result: dict[str, Any],
        rule_fp: str = "",
    ) -> None:
        """写入一条大模型判定结果缓存（同键覆盖为新结果，键含规则指纹）。"""
        conn = self._connect()
        conn.execute(
            "DELETE FROM assess_cache WHERE txn_id = ? AND customer_id = ? AND fingerprint = ? AND rule_fp = ?",
            (str(txn_id), str(customer_id or ""), str(fingerprint), str(rule_fp or "")),
        )
        conn.execute(
            "INSERT INTO assess_cache (txn_id, customer_id, fingerprint, rule_fp, result_json, cached_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(txn_id),
                str(customer_id or ""),
                str(fingerprint),
                str(rule_fp or ""),
                json.dumps(result, ensure_ascii=False),
                time.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()

    def count(self) -> int:
        conn = self._connect()
        row = conn.execute("SELECT COUNT(*) AS c FROM assess_cache").fetchone()
        return int(row["c"]) if row else 0


# ---------------------------------------------------------------------------
# 白盒记录（rules.md）
# ---------------------------------------------------------------------------
class RulesLog(ThreadLocalDatabase):
    """规则白盒变更记录：确保 rules.md 存在初始化快照，并追加更新记录（同步归档 SQLite）。"""

    def __init__(
        self,
        base_dir: str | Path,
        log_rel: str = LOG_FILE,
        db_rel: str = POOL_DB,
    ) -> None:
        self.base = Path(base_dir)
        self.log_path = self.base / log_rel
        self.db_path = self.base / db_rel
        self._conn: sqlite3.Connection | None = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def _init_db(self) -> None:
        conn = self._connect()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rules_log (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_json TEXT NOT NULL,
                logged_at  TEXT NOT NULL
            )
            """
        )
        conn.commit()

    def _archive(self, entry: dict[str, Any]) -> None:
        """把一条白盒记录归档到 SQLite（rules_log 表）。"""
        try:
            conn = self._connect()
            conn.execute(
                "INSERT INTO rules_log (entry_json, logged_at) VALUES (?, ?)",
                (
                    json.dumps(entry, ensure_ascii=False),
                    str(entry.get("time") or time.strftime("%Y-%m-%d %H:%M:%S")),
                ),
            )
            conn.commit()
        except sqlite3.Error:
            pass  # SQLite 归档失败不影响 rules.md 白盒主链路

    def ensure_init(self, rules_config_path: str | Path) -> bool:
        """若 rules.md 不存在或为空，写入初始规则快照。返回是否新建。"""
        if self.log_path.exists() and self.log_path.read_text(encoding="utf-8").strip():
            return False
        cfg = json.loads(Path(rules_config_path).read_text(encoding="utf-8"))
        lines = [
            "# 信用卡欺诈监测 Agent - 规则白盒变更记录",
            "",
            "> 本文件记录大模型自验证机制驱动的每次规则调整（白盒）：可见**哪条规则**、**哪个参数**、",
            "> **旧值→新值**、**依据哪些数据**与**调整理由**。初始快照如下，后续调整按时间追加。",
            "",
            "## 初始规则快照",
            "",
            f"- 规则集版本: {cfg.get('meta', {}).get('rule_set_version', '1.0')}",
            f"- 快照时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "| 规则ID | 优先级 | 名称 | 启停 | 关键参数 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for r in cfg.get("rules", []):
            lines.append(
                f"| {r['rule_id']} | {r['priority']} | {r['name']} | "
                f"{'启用' if r.get('enabled', True) else '停用'} | "
                f"{json.dumps(r.get('params', {}), ensure_ascii=False)} |"
            )
        lines.append("")
        lines.append("## 变更记录")
        lines.append("")
        lines.append("| 时间 | 触发 | 规则ID | 参数 | 旧值 | 新值 | 方向 | 依据数据 | 理由 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        self.log_path.write_text("\n".join(lines), encoding="utf-8")
        return True

    def _append_line(self, line: str) -> None:
        """确保文件以换行结尾后追加一行记录。"""
        if self.log_path.exists():
            content = self.log_path.read_text(encoding="utf-8")
            if content and not content.endswith("\n"):
                with self.log_path.open("a", encoding="utf-8") as f:
                    f.write("\n")
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def append_update(self, entry: dict[str, Any]) -> None:
        """追加一条规则调整白盒记录。"""
        entry.setdefault("time", time.strftime("%Y-%m-%d %H:%M:%S"))
        row = (
            f"| {entry.get('time')} | {entry.get('trigger', '判定后自适配')} | "
            f"{entry.get('rule_id')} | {entry.get('param')} | {entry.get('old_value')} | "
            f"{entry.get('new_value')} | {entry.get('direction')} | "
            f"{entry.get('evidence') or '-'} | {entry.get('reason')} |"
        )
        self._append_line(row)
        self._archive(entry)

    def append_check_pass(self, entry: dict[str, Any]) -> None:
        """追加一条"检查通过、无需调整"的白盒记录（透明化）。"""
        entry.setdefault("time", time.strftime("%Y-%m-%d %H:%M:%S"))
        row = (
            f"| {entry.get('time')} | {entry.get('trigger', '判定后自适配')} | "
            f"- | - | - | - | 检查通过 | "
            f"{entry.get('evidence') or '-'} | {entry.get('reason')} |"
        )
        self._append_line(row)
        self._archive(entry)

    # -- 批次级白盒记录（当前主链路） --
    BATCH_HEADER = "## 自适配批次记录"

    def _has_batch_section(self) -> bool:
        if not self.log_path.exists():
            return False
        return self.BATCH_HEADER in self.log_path.read_text(encoding="utf-8")

    def recent_batches(self, limit: int = 10) -> list[dict[str, Any]]:
        """读取最近的批次级自适配记录（新→旧），供页面展示。"""
        try:
            conn = self._connect()
            rows = conn.execute(
                "SELECT entry_json FROM rules_log ORDER BY id DESC LIMIT ?", (limit * 4,)
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                entry = json.loads(row["entry_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(entry, dict) and entry.get("kind") == "batch":
                out.append(entry)
            if len(out) >= limit:
                break
        return out

    def append_block(self, text: str) -> None:
        """追加一段 Markdown（保证与前文空行分隔后写入）。"""
        if self.log_path.exists():
            content = self.log_path.read_text(encoding="utf-8")
            if content and not content.endswith("\n"):
                with self.log_path.open("a", encoding="utf-8") as f:
                    f.write("\n")
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(text.rstrip("\n") + "\n")

    def append_batch(self, entry: dict[str, Any]) -> None:
        """追加一条"批次级"自适配记录（含本批一致率变化与全部参数调整）。

        记录口径：分析样本数、大模型一致/漏报/误报、本批一致率（优化前→优化后）、
        每项参数调整的旧值→新值、方向、依据样本、优化理由，以及规则集版本变化。
        """
        entry.setdefault("time", time.strftime("%Y-%m-%d %H:%M:%S"))
        adjustments: list[dict[str, Any]] = entry.get("adjustments") or []
        rejected: list[dict[str, Any]] = entry.get("rejected") or []

        lines: list[str] = []
        if not self._has_batch_section():
            lines += [
                "",
                self.BATCH_HEADER,
                "",
                "> 每次判定 / 批量判定结束后，自适配引擎以**本批大模型判定结论**为参照，",
                "> 对可调参数做 ±1 步候选搜索，只有能提升本批一致率的调整才会被采纳并落库；",
                "> 无提升时同样记录「检查通过」，保证白盒可追溯。",
                "",
            ]

        before = float(entry.get("agreement_before") or 0.0)
        after = float(entry.get("agreement_after") or 0.0)
        lines.append(f"### 批次 {entry['time']} · {entry.get('trigger', '判定后自适配')}")
        if entry.get("model"):
            lines.append(f"- 使用模型：{entry['model']}")
        if entry.get("reference_source"):
            lines.append(f"- 校准参照：{entry['reference_source']}")
        regression = entry.get("regression")
        if regression:
            lines.append(f"- 已知样本回归：{regression['sample_count']} 笔，"
                         f"一致 {regression['agree_before']} → {regression['agree_after']}，"
                         f"新增退步 {len(regression['regressed_ids'])} 笔，"
                         f"{'通过' if regression['passed'] else '未通过'}")
        lines.append(
            f"- 分析样本：**{entry.get('analyzed', 0)}** 笔"
            f"（本批新判定 {entry.get('new_count', 0)} / 缓存复用 {entry.get('cached', 0)}"
            f" / 本批合计 {entry.get('batch_total', entry.get('analyzed', 0))}）"
        )
        lines.append(
            f"- 一致性：一致 {entry.get('agree', 0)} ｜ 漏报 {entry.get('fn', 0)}"
            f" ｜ 误报 {entry.get('fp', 0)} ｜ 其他不一致 {entry.get('other', 0)}"
            f" ｜ 本批一致率 **{before:.1%} → {after:.1%}**"
        )
        vb = entry.get("version_before") or "-"
        va = entry.get("version_after") or vb
        lines.append(
            f"- 规则集版本：v{vb} → v{va} ｜ 参数调整：**{len(adjustments)} 项**"
            + (f" ｜ 未采纳候选：{len(rejected)} 项" if rejected else "")
        )
        lines.append(f"- 结论：{entry.get('reason') or entry.get('status') or '-'}")
        lines.append("")

        if adjustments:
            lines.append(
                "| 规则ID | 参数 | 旧值 | 新值 | 方向 | 触发样本数 | 依据样本（前5） | 优化理由 |"
            )
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
            for a in adjustments:
                ev = a.get("evidence") or ""
                ev_list = [x.strip() for x in str(ev).split(",") if x.strip()]
                lines.append(
                    f"| {a.get('rule_id')} | {a.get('param')} | {a.get('old_value')} | "
                    f"{a.get('new_value')} | {a.get('direction')} | "
                    f"{a.get('evidence_count', len(ev_list))} | "
                    f"{', '.join(ev_list[:5]) or '-'} | {a.get('reason')} |"
                )
            lines.append("")
        if rejected:
            lines.append("<details><summary>未采纳的候选调整（本批一致率无提升）</summary>")
            lines.append("")
            lines.append("| 规则ID | 参数 | 候选值 | 方向 | 本批一致率变化 | 未采纳原因 |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for r in rejected:
                lines.append(
                    f"| {r.get('rule_id')} | {r.get('param')} | {r.get('old_value')} → "
                    f"{r.get('new_value')} | {r.get('direction')} | "
                    f"{float(r.get('agreement_before') or 0):.1%} → "
                    f"{float(r.get('agreement_after') or 0):.1%} | {r.get('reason')} |"
                )
            lines.append("")
            lines.append("</details>")
            lines.append("")

        self.append_block("\n".join(lines))
        self._archive(entry)


# ---------------------------------------------------------------------------
# 批次级参数校准：以本批大模型判定结论为参照搜索规则阈值
# ---------------------------------------------------------------------------
@dataclass
class AdaptSuggestion:
    """一条规则参数调整（带"本批一致率"口径的收益指标）。"""

    rule_id: str
    param: str
    old_value: Any
    new_value: Any
    direction: str  # 收紧 / 放宽
    evidence: list[str]
    reason: str
    mode: str = "batch-calibration"
    gain: int = 0                 # 本批新增一致样本数
    agreement_before: float = 0.0
    agreement_after: float = 0.0
    evidence_count: int = 0
    evidence_details: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Sample:
    """参与自适配比对的样本：交易ID + 特征快照 + 大模型结论（三类之一）。"""

    txn_id: str
    features: Any  # FeatureSnapshot
    conclusion: str
    score: float | None = None  # 本批模型分数固定；已知样本回归则使用原72条参考估分。


def _step_value(old: float, down: bool, limit: dict[str, Any]) -> float:
    """按上下限生成收紧/放宽一步后的阈值。"""
    lo, hi = float(limit["min"]), float(limit["max"])
    if limit.get("int_step"):
        step = 1
    else:
        step = round(old * 0.1, 2) or 0.05
    new = old - step if down else old + step
    if limit.get("int_step"):
        new = int(round(new))
    else:
        new = round(new, 2)
    return min(max(new, lo), hi)


def _conclusion_of(level: str) -> str:
    """引擎风险等级 → 三类结论（与大模型结论口径对齐）。"""
    return CONCLUSION_OF_LEVEL.get(str(level), "人工复核")


def _agreement_stats(levels: list[str], samples: list[_Sample]) -> dict[str, Any]:
    """本批一致率统计：一致 / 漏报（结论电诈但引擎非高）/ 误报（结论正常但引擎判高）。"""
    agree = fn = fp = 0
    for s, lv in zip(samples, levels):
        got = _conclusion_of(lv)
        if got == s.conclusion:
            agree += 1
        elif s.conclusion == "电诈风险" and lv != "高":
            fn += 1
        elif s.conclusion == "正常" and lv == "高":
            fp += 1
    total = len(samples)
    return {
        "agree": agree,
        "fn": fn,
        "fp": fp,
        "other": max(0, total - agree - fn - fp),
        "total": total,
        "agreement": (agree / total) if total else 0.0,
        "levels": levels,
    }


class _BatchEvaluator:
    """用当前规则重算一批样本的风险等级，并测量候选参数对"本批一致率"的影响。"""

    def __init__(self, agent: FraudAgent, samples: list[_Sample], guard=None) -> None:
        self.agent = agent
        self.samples = samples
        self.guard = guard
        self.guard_floor = guard.stats() if guard is not None else None
        self.rejected: list[dict[str, Any]] = []

    def levels(self) -> list[str]:
        return [self.agent.risk_level_of_features(s.features, score_override=s.score) if s.score is not None
                else self.agent.risk_level_of_features(s.features) for s in self.samples]

    def stats(self) -> dict[str, Any]:
        return _agreement_stats(self.levels(), self.samples)

    def trial(self, rule_id: str, param: str, value: Any) -> dict[str, Any] | None:
        """临时把参数改为 value 后重算整批，返回该候选下的一致率统计。"""
        rule = self.agent.engine.get_rule(rule_id)
        if rule is None:
            return None
        old = rule.params.get(param)
        rule.params[param] = value
        try:
            result = self.stats()
            if self.guard is not None:
                checked = self.guard.stats()
                floor = self.guard_floor
                regressed = [s.txn_id for i, s in enumerate(self.guard.samples)
                             if _conclusion_of(floor["levels"][i]) == s.conclusion
                             and _conclusion_of(checked["levels"][i]) != s.conclusion]
                result["regression"] = checked
                result["regression_passed"] = (not regressed and checked["agree"] >= floor["agree"]
                                                and checked["fn"] <= floor["fn"] and checked["fp"] <= floor["fp"])
                result["regressed_ids"] = regressed
            return result
        finally:
            rule.params[param] = old


def _numeric_params(agent: FraudAgent) -> list[tuple[str, str, float, dict[str, Any]]]:
    """列出当前可参与搜索的数值型参数（规则存在、已启用、参数存在）。"""
    out: list[tuple[str, str, float, dict[str, Any]]] = []
    for rule_id, params in PARAM_LIMITS.items():
        rule = agent.engine.get_rule(rule_id)
        if rule is None or not rule.enabled:
            continue
        for param, limit in params.items():
            value = rule.params.get(param)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            out.append((rule_id, param, float(value), limit))
    return out


def _search_params(
    agent: FraudAgent,
    evaluator: _BatchEvaluator,
    base: dict[str, Any],
    min_gain: int,
    max_adjust: int,
    cool: set[str],
) -> tuple[list[AdaptSuggestion], dict[str, Any], set[str], int]:
    """坐标下降搜索：逐项尝试 ±1 步，采纳能提升本批一致率的最大收益调整。

    - 每个参数每批最多调整一次，且最近调整过的参数进入冷却（cool）；
    - 仅当"本批一致样本数"净增 >= min_gain 时才采纳，避免为个别样本抖动规则；
    - 每次采纳后重算基准，继续搜索下一项，最多 max_adjust 项。
    返回 (采纳的调整, 最终基准统计, 已用参数集合, 实测候选次数)。
    """
    applied: list[AdaptSuggestion] = []
    used: set[str] = set()
    trials = 0
    for _ in range(max_adjust):
        best = None
        for rule_id, param, old, limit in _numeric_params(agent):
            key = f"{rule_id}.{param}"
            if key in used or key in cool:
                continue
            for down in (True, False):
                new = _step_value(old, down, limit)
                if new == old:
                    continue
                trials += 1
                st = evaluator.trial(rule_id, param, new)
                if st is None:
                    continue
                gain = st["agree"] - base["agree"]
                if gain < min_gain:
                    continue
                if not st.get("regression_passed", True):
                    evaluator.rejected.append({"rule_id": rule_id, "param": param, "old_value": old,
                                               "new_value": new, "agreement_before": base["agreement"],
                                               "agreement_after": st["agreement"], "direction": "收紧" if down else "放宽",
                                               "regressed_ids": st.get("regressed_ids", []),
                                               "reason": "本批有提升，但原已知样本回归检查退步，未采纳"})
                    continue
                # 同增益时优先选"漏报改善更多、其次误报改善更多"的候选
                rank = (gain, base["fn"] - st["fn"], base["fp"] - st["fp"])
                if best is None or rank > best[0]:
                    best = (rank, rule_id, param, old, new, st, down)
        if best is None:
            break
        _, rule_id, param, old, new, st, down = best
        agent.update_rule_param(rule_id, param, new)
        new_agrees = [
            (sample, before, after)
            for sample, before, after in zip(evaluator.samples, base["levels"], st["levels"])
            if _conclusion_of(before) != sample.conclusion and _conclusion_of(after) == sample.conclusion
        ]
        feature, label = EVIDENCE_FIELDS[param]
        evidence_details = []
        for sample, before, after in new_agrees:
            if feature:
                value = getattr(sample.features, feature)
            else:
                value = sample.score if sample.score is not None else agent.reference_samples.estimate(sample.features)
            evidence_details.append({"txn_id": sample.txn_id, "field": label, "value": value,
                                     "reference_conclusion": sample.conclusion,
                                     "rule_level_before": before, "rule_level_after": after})
        limit = PARAM_LIMITS[rule_id][param]
        direction = "收紧" if down else "放宽"
        applied.append(
            AdaptSuggestion(
                rule_id=rule_id,
                param=param,
                old_value=old if limit.get("int_step") else round(old, 2),
                new_value=new,
                direction=direction,
                evidence=[row["txn_id"] for row in evidence_details[:5]],
                reason=(
                    f"以 {base['total']} 笔本批参考结论为参照，"
                    f"{rule_id}.{param}（{limit.get('label', param)}）由 {old:g} {direction}至 {new:g}："
                    f"本批一致率 {base['agreement']:.1%}→{st['agreement']:.1%}，新增一致 {len(new_agrees)} 笔，"
                    f"漏报 {base['fn']}→{st['fn']}，误报 {base['fp']}→{st['fp']}；已知样本回归检查通过"
                ),
                mode="batch-calibration",
                gain=st["agree"] - base["agree"],
                agreement_before=base["agreement"],
                agreement_after=st["agreement"],
                evidence_count=len(new_agrees),
                evidence_details=evidence_details,
            )
        )
        used.add(f"{rule_id}.{param}")
        base = evaluator.stats()  # 参数已改，重算基准
        if evaluator.guard is not None:
            evaluator.guard_floor = evaluator.guard.stats()
    return applied, base, used, trials


def _llm_suggest(
    agent: FraudAgent, digest: str, conflict_examples: list[dict[str, Any]]
) -> tuple[str, list[AdaptSuggestion]]:
    """（可选）让大模型基于"本批统计摘要 + 冲突样本"提出候选调整方向。

    大模型只负责提"往哪个方向调"的候选，具体新值与是否采纳由系统用
    本批一致率实测决定（见 _validate_candidates），避免大模型凭空改阈值。
    """
    cfg = llm_mod.get_llm_config()
    if not cfg.ready:
        return "未配置大模型 API，使用数据驱动自适配", []

    rules = [
        {
            "rule_id": r.rule_id,
            "priority": r.priority,
            "name": r.name,
            "enabled": r.enabled,
            "params": r.params,
        }
        for r in agent.engine.list_rules()
    ]
    whitelist = {
        rid: {p: {"min": v["min"], "max": v["max"]} for p, v in params.items()}
        for rid, params in PARAM_LIMITS.items()
    }
    prompt = f"""你是一名信用卡反欺诈风控专家，负责基于最新一批判定样本对现有业务规则做"白盒自验证"。

## 当前规则（JSON 数组）
{json.dumps(rules, ensure_ascii=False)}

## 可调整的参数白名单（rule_id -> 参数 -> 上下限）
{json.dumps(whitelist, ensure_ascii=False)}

## 本批样本一致性统计
{digest or "（无统计摘要）"}

## 典型冲突样本（结论与规则引擎不一致的样本，最多 8 条）
{json.dumps(conflict_examples, ensure_ascii=False, indent=2)}

## 任务
判断是否存在系统性问题（漏报：结论为电诈风险但规则未覆盖；误报：结论为正常但规则判高），
只在确有系统性偏差时提出调整方向。单个样本的偶发差异不要调整规则。

## 输出格式
只输出一个 JSON 数组，每个元素：
{{"rule_id": "...", "param": "...", "direction": "收紧"|"放宽", "evidence": ["样本ID"], "reason": "..."}}
old_value/new_value 由系统按白名单和本批实测结果自动计算，你不要输出。
没有系统性偏差时输出空数组 []。只输出 JSON，不要其他文字。"""

    text = llm_mod.call_chat_completions(
        cfg,
        [
            {"role": "system", "content": "你是信用卡反欺诈风控规则自验证专家，只输出 JSON。"},
            {"role": "user", "content": prompt},
        ],
    )
    if text is None:
        return "大模型候选生成失败，使用纯数据驱动自适配", []
    import re as _re

    try:
        arr = json.loads(text.strip().lstrip("```json").rstrip("```").strip())
    except json.JSONDecodeError:
        m = _re.search(r"\[.*\]", text, _re.S)
        if not m:
            return "大模型输出解析失败，使用纯数据驱动自适配", []
        try:
            arr = json.loads(m.group(0))
        except json.JSONDecodeError:
            return "大模型输出解析失败，使用纯数据驱动自适配", []

    suggestions: list[AdaptSuggestion] = []
    for it in arr if isinstance(arr, list) else []:
        rule_id = str(it.get("rule_id", ""))
        param = str(it.get("param", ""))
        if rule_id not in PARAM_LIMITS or param not in PARAM_LIMITS[rule_id]:
            continue
        rule = agent.engine.get_rule(rule_id)
        if rule is None or not rule.enabled or param not in rule.params:
            continue
        direction = str(it.get("direction", "")).strip()
        if direction not in ("收紧", "放宽"):
            continue
        old = float(rule.params.get(param))
        limit = PARAM_LIMITS[rule_id][param]
        new = _step_value(old, down=(direction == "收紧"), limit=limit)
        if new == old:
            continue
        evidence = [str(x) for x in (it.get("evidence") or [])][:5]
        suggestions.append(
            AdaptSuggestion(
                rule_id=rule_id,
                param=param,
                old_value=old if limit.get("int_step") else round(old, 2),
                new_value=new,
                direction=direction,
                evidence=evidence or ["LLM候选"],
                reason=str(it.get("reason") or f"大模型建议{direction}{rule_id}.{param}"),
                mode="llm-candidate",
            )
        )
    return "ok", suggestions


def _validate_candidates(
    agent: FraudAgent,
    evaluator: _BatchEvaluator,
    base: dict[str, Any],
    candidates: list[AdaptSuggestion],
    min_gain: int,
    used: set[str],
    cool: set[str],
) -> tuple[list[AdaptSuggestion], list[dict[str, Any]], dict[str, Any]]:
    """用本批一致率实测校验候选调整：只有确有提升的才采纳，其余记录未采纳原因。"""
    accepted: list[AdaptSuggestion] = []
    rejected: list[dict[str, Any]] = []
    for c in candidates:
        key = f"{c.rule_id}.{c.param}"
        if key in used or key in cool:
            rejected.append(
                {
                    "rule_id": c.rule_id,
                    "param": c.param,
                    "old_value": c.old_value,
                    "new_value": c.new_value,
                    "direction": c.direction,
                    "agreement_before": base["agreement"],
                    "agreement_after": base["agreement"],
                    "reason": "同一参数在本批已调整或处于冷却期，避免振荡",
                }
            )
            continue
        st = evaluator.trial(c.rule_id, c.param, c.new_value)
        if st is None:
            continue
        gain = st["agree"] - base["agree"]
        if gain < min_gain:
            rejected.append(
                {
                    "rule_id": c.rule_id,
                    "param": c.param,
                    "old_value": c.old_value,
                    "new_value": c.new_value,
                    "direction": c.direction,
                    "agreement_before": base["agreement"],
                    "agreement_after": st["agreement"],
                    "reason": (
                        f"本批一致率仅 {base['agreement']:.1%}→{st['agreement']:.1%}"
                        f"（新增一致 {gain} 笔，低于采纳门槛 {min_gain} 笔），未采纳"
                    ),
                }
            )
            continue
        agent.update_rule_param(c.rule_id, c.param, c.new_value)
        new_agrees = [
            evaluator.samples[i].txn_id
            for i, lv in enumerate(st["levels"])
            if lv != base["levels"][i]
            and _conclusion_of(lv) == evaluator.samples[i].conclusion
        ]
        c.evidence = new_agrees[:5] or c.evidence
        c.evidence_count = len(new_agrees)
        c.gain = gain
        c.agreement_before = base["agreement"]
        c.agreement_after = st["agreement"]
        c.reason = (
            f"大模型提出候选并经本批实测采纳：{c.reason}；"
            f"本批一致率 {base['agreement']:.1%}→{st['agreement']:.1%}（新增一致 {len(new_agrees)} 笔）"
        )
        accepted.append(c)
        used.add(key)
        base = evaluator.stats()
    return accepted, rejected, base


def _build_digest(agent: FraudAgent, samples: list[_Sample], base: dict[str, Any]) -> str:
    """生成给大模型看的"本批一致性统计"摘要文本。"""
    from collections import Counter

    level_dist = Counter(base["levels"])
    concl_dist = Counter(s.conclusion for s in samples)
    return (
        f"- 本批样本数：{base['total']}\n"
        f"- 大模型结论分布：{dict(concl_dist)}\n"
        f"- 规则引擎等级分布：{dict(level_dist)}\n"
        f"- 一致 {base['agree']} 笔（一致率 {base['agreement']:.1%}）｜"
        f"漏报（电诈风险但引擎非高）{base['fn']} 笔｜误报（正常但引擎判高）{base['fp']} 笔"
    )


def _conflict_examples(
    samples: list[_Sample], base: dict[str, Any], limit: int = 8
) -> list[dict[str, Any]]:
    """挑出与引擎结论不一致的样本（含关键特征），供大模型分析系统性偏差。"""
    out: list[dict[str, Any]] = []
    for s, lv in zip(samples, base["levels"]):
        if _conclusion_of(lv) != s.conclusion:
            f = s.features
            out.append(
                {
                    "交易ID": s.txn_id,
                    "大模型结论": s.conclusion,
                    "引擎等级": lv,
                    "night_7d": f.night_7d,
                    "night_30d": f.night_30d,
                    "online_30d": f.online_30d,
                    "cross_region_30d": f.cross_region_30d,
                    "high_risk_mcc_7d": f.high_risk_mcc_7d,
                    "in_out_ratio": f.in_out_ratio,
                    "card_days": f.card_days,
                    "card_status": f.card_status,
                }
            )
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# 自适配引擎（对外主类）
# ---------------------------------------------------------------------------
class SelfVerifyEngine:
    """判定后规则自适配：反馈入库 → 冲突分析 → 应用调整 → 白盒记录。"""

    def __init__(
        self,
        agent: FraudAgent,
        base_dir: str | Path,
        rules_config_path: str | Path,
        pool_rel: str = POOL_FILE,
        log_rel: str = LOG_FILE,
    ) -> None:
        self.agent = agent
        self.base = Path(base_dir)
        self.rules_config_path = Path(rules_config_path)
        self.pool = FeedbackPool(self.base, pool_rel)
        self.log = RulesLog(self.base, log_rel)
        # 冷却：rule_id+param -> 最近一次调整的批次序号（持久化在 rules_config.meta.param_changes）
        meta = self._read_meta()
        self._seq = int(meta.get("adapt_seq") or 0)
        self._cool: dict[str, int] = {
            str(k): int(v.get("seq") or 0)
            for k, v in (meta.get("param_changes") or {}).items()
            if isinstance(v, dict)
        }

    def _read_meta(self) -> dict[str, Any]:
        try:
            cfg = json.loads(self.rules_config_path.read_text(encoding="utf-8"))
            meta = cfg.get("meta") or {}
            return meta if isinstance(meta, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def ensure_init(self) -> None:
        """确保反馈池与 rules.md 就绪。"""
        self.log.ensure_init(self.rules_config_path)

    # -- 反馈入库（判定完成后调用） --
    def submit_feedback(
        self,
        record: TransactionRecord,
        result: AssessmentResult,
        llm_row: dict[str, Any] | None = None,
        model_name: str | None = None,
    ) -> dict[str, Any]:
        """把一次判定结果写入反馈池；返回反馈样本 dict。"""
        sample: dict[str, Any] = {
            "交易ID": record.txn_id,
            "客户ID": record.customer_id,
            "fields": dict(record.fields),
            "features": result.features if result else {},
            "规则集版本": self._current_version(),
        }
        if llm_row is not None:
            # 反馈存档使用实际规则决策；大模型仅提供评分依据，不伪造最终标签。
            sample.update({"模型风险分": result.model_score, "模拟风险等级": result.risk_level,
                           "规则命中数": result.hit_rule_count, "模拟处置建议": result.disposal_suggestion,
                           "模拟标签": result.simulated_label,
                           "结论": llm_mod.conclusion_of_risk_level(result.risk_level),
                           "依据": result.summary + "；大模型评分依据：" + str(llm_row.get("依据") or "")})
            sample["判定来源"] = "大模型"
            level, conclusion = llm_mod.reference_opinion(llm_row)
            if level and conclusion:
                sample.update({"大模型参考风险等级": level, "大模型参考结论": conclusion,
                               "大模型参考风险分": llm_row.get("模型风险分"),
                               "大模型参考依据": str(llm_row.get("依据") or ""),
                               "reference_model": model_name})
        else:
            # 本地引擎结果按同样口径落库
            sample.update(
                {
                    "模型风险分": result.model_score,
                    "模拟风险等级": result.risk_level,
                    "规则命中数": result.hit_rule_count,
                    "模拟处置建议": result.disposal_suggestion,
                    "模拟标签": result.simulated_label,
                    "结论": llm_mod.conclusion_of_risk_level(result.risk_level),
                    "依据": result.summary,
                    "判定来源": "本地引擎",
                }
            )
        sample["_engine_result"] = result
        self.pool.add({k: v for k, v in sample.items() if not k.startswith("_")})
        return sample

    # -- 触发自适配（判定后调用） --
    def adapt(
        self,
        trigger: str = "判定后自适配",
        samples: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """以"本批新判定样本"为参照做规则参数校准，并把批次结果写入 rules.md。

        参数：
        - samples：本批新判定样本（submit_feedback 的返回值）。不传时读取反馈池
          最近ANALYZE_LIMIT条，仅采纳保存有独立模型参考意见的记录。
        - meta   ：批次元信息（model / new / cached / total），用于白盒记录。

        返回：[批次汇总条目（kind="batch"）, 各参数调整条目（含 rule_id）...]。
        两处落库：rules.md 追加"批次块"，SQLite rules_log 归档同一条目。
        """
        meta = meta or {}
        # 正常批次以新数据的大模型独立参考意见校准；原72条只用于回归保护。
        # known模式仅供显式离线校准脚本使用，不暴露为导入接口的用户参数。
        known_mode = meta.get("reference_mode") == "known"
        raw = (self.agent.reference_samples.labeled_feedback() if known_mode else
               list(samples) if samples is not None else self.pool.recent(limit=ANALYZE_LIMIT))
        selected = raw  # 显式传入的本批数据完整参与；只有历史池重跑使用查询上限。
        prepared = self._prepare(selected, require_reference=not known_mode, model_name=meta.get("model_key"))
        guard_raw = self.agent.reference_samples.labeled_feedback()
        guard_samples = self._prepare(guard_raw)
        guard = _BatchEvaluator(self.agent, guard_samples)
        guard_before = guard.stats()
        def regression_summary():
            after = guard.stats()
            regressed = [s.txn_id for i, s in enumerate(guard_samples)
                         if _conclusion_of(guard_before["levels"][i]) == s.conclusion
                         and _conclusion_of(after["levels"][i]) != s.conclusion]
            return {"sample_count": len(guard_samples), "expected_sample_count": len(guard_raw), "agree_before": guard_before["agree"],
                    "agree_after": after["agree"], "agreement_before": round(guard_before["agreement"], 4),
                    "agreement_after": round(after["agreement"], 4), "regressed_ids": regressed,
                    "passed": len(guard_samples) == len(guard_raw) and bool(guard_samples)
                              and not regressed and after["agree"] >= guard_before["agree"]
                              and after["fn"] <= guard_before["fn"] and after["fp"] <= guard_before["fp"]}
        reference_source = "Excel已知样本标签（显式离线校准）" if known_mode else "本批大模型独立参考结论"
        version_before = self._current_version()
        model_name = str(meta.get("model") or "")
        batch_counts = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "received_count": len(raw),
                        "truncated_count": 0}

        guard_incomplete = len(guard_samples) != len(guard_raw) or not guard_samples
        if not prepared or guard_incomplete:
            entry = {
                **batch_counts,
                "kind": "batch",
                "reference_source": reference_source,
                "regression": regression_summary(),
                "excluded_count": len(selected),
                "trigger": trigger,
                "model": model_name,
                "analyzed": 0,
                "new_count": int(meta.get("new") or 0),
                "cached": int(meta.get("cached") or 0),
                "batch_total": int(meta.get("total") or 0),
                "agree": 0,
                "fn": 0,
                "fp": 0,
                "other": 0,
                "agreement_before": 0.0,
                "agreement_after": 0.0,
                "adjustments": [],
                "rejected": [],
                "version_before": version_before,
                "version_after": version_before,
                "status": "回归样本不完整" if guard_incomplete else "无可用样本",
                "reason": ("当前必填配置使部分基准样本无法完成回归，暂停校准，规则保持不变" if guard_incomplete
                           else "本批没有完整且带独立大模型参考结论的样本，已跳过校准；旧记录或本地兜底结果不作为教师参照"),
            }
            self.log.append_batch(entry)
            return [entry]

        evaluator = _BatchEvaluator(self.agent, prepared, guard=guard)
        base = evaluator.stats()
        baseline_agreement = float(base["agreement"])
        n = len(prepared)

        # 样本量过少时只做记录，不调整规则（避免单一偶发样本抖动整个规则集）
        if n < 3:
            entry = {
                **batch_counts,
                "kind": "batch",
                "reference_source": reference_source,
                "regression": regression_summary(),
                "excluded_count": len(selected) - n,
                "trigger": trigger,
                "model": model_name,
                "analyzed": n,
                "new_count": int(meta.get("new") or n),
                "cached": int(meta.get("cached") or 0),
                "batch_total": int(meta.get("total") or n),
                "agree": base["agree"],
                "fn": base["fn"],
                "fp": base["fp"],
                "other": base["other"],
                "agreement_before": round(baseline_agreement, 4),
                "agreement_after": round(baseline_agreement, 4),
                "adjustments": [],
                "rejected": [],
                "version_before": version_before,
                "version_after": version_before,
                "status": "样本量不足",
                "reason": (
                    f"本批仅 {n} 笔可比对样本（<3），一致率 {baseline_agreement:.1%}；"
                    "样本量不足，本次不做参数校准，规则保持不变"
                ),
            }
            # 样本量不足不写 rules.md（避免单笔交互判定把白盒记录刷满），
            # 原因通过接口返回给页面说明
            return [entry]
        # 采纳门槛：本批至少 0.5% 的样本由"错"变"对"，避免为个别样本改动规则
        min_gain = max(1, int(round(n * 0.005)))
        # 大批次少改几项，小批次允许更细的调整
        max_adjust = MAX_ADJUSTMENTS if n <= 30 else 4
        # 冷却窗口：最近 COOLDOWN_BATCHES 个批次内调整过的参数本批不再动（防来回振荡）
        self._seq += 1
        current_seq = self._seq
        cool = {
            k for k, s in self._cool.items() if current_seq - int(s) <= COOLDOWN_BATCHES
        }

        # 1) 数据驱动：对白名单参数做 ±1 步坐标下降搜索（本批一致率实测）
        engine_before = copy.deepcopy(self.agent.engine)
        cool_before = dict(self._cool)
        try:
            applied, base, used, trials = _search_params(
                self.agent, evaluator, base, min_gain, max_adjust, cool
            )
        except Exception:
            self.agent.engine = engine_before
            self._seq -= 1
            raise

        # 2) 不额外调用大模型；固定本批模型分数和独立参考意见，只搜索既有白名单参数。
        rejected = evaluator.rejected
        llm_note = ""

        # 3) 持久化并记录版本变化（只有真的改了规则才升版本）
        version_after = version_before
        if applied:
            for a in applied:
                self._cool[f"{a.rule_id}.{a.param}"] = current_seq
            try:
                self._persist_config(applied)
            except Exception:
                self.agent.engine = engine_before
                self._cool = cool_before
                self._seq -= 1
                raise
            version_after = self._current_version()

        adjustments = [
            {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "trigger": trigger,
                "rule_id": a.rule_id,
                "rule_name": self.agent.engine.get_rule(a.rule_id).name,
                "param": a.param,
                "old_value": a.old_value,
                "new_value": a.new_value,
                "direction": a.direction,
                "evidence": ", ".join(a.evidence),
                "evidence_count": a.evidence_count,
                "evidence_details": a.evidence_details[:5],
                "all_evidence_details": a.evidence_details,
                "reason": a.reason,
                "mode": a.mode,
                "gain": a.gain,
                "agreement_before": round(a.agreement_before, 4),
                "agreement_after": round(a.agreement_after, 4),
            }
            for a in applied
        ]

        if applied:
            status = f"已优化 {len(applied)} 项参数"
            reason = (
                f"以 {n} 笔{reference_source}为参照，本批参考一致率 "
                f"{baseline_agreement:.1%} → {base['agreement']:.1%}，"
                f"采纳 {len(applied)} 项参数调整，规则集版本 v{version_before} → v{version_after}"
            )
        else:
            status = "检查通过"
            reason = (
                f"本批 {n} 笔样本一致率 {base['agreement']:.1%}"
                f"（一致 {base['agree']} / 漏报 {base['fn']} / 误报 {base['fp']}"
                f" / 其他不一致 {base['other']}）；"
                f"对 {trials} 个候选参数（白名单参数 ±1 步）逐一实测，"
                f"未发现同时满足本批一致数提升 ≥{min_gain} 笔和已知样本回归不退步的候选，规则参数保持不变"
            )
        if llm_note and llm_note != "ok":
            reason += f"；大模型候选：{llm_note}"

        entry = {
            **batch_counts,
            "kind": "batch",
            "reference_source": reference_source,
            "reference_version": self.agent.reference_samples.version,
            "regression": regression_summary(),
            "excluded_count": len(selected) - n,
            "trigger": trigger,
            "model": model_name,
            "analyzed": n,
            "new_count": int(meta.get("new") or n),
            "cached": int(meta.get("cached") or 0),
            "batch_total": int(meta.get("total") or n),
            "agree": base["agree"],
            "fn": base["fn"],
            "fp": base["fp"],
            "other": base["other"],
            "agreement_before": round(baseline_agreement, 4),
            "agreement_after": round(base["agreement"], 4),
            "adjustments": adjustments,
            "rejected": rejected,
            "version_before": version_before,
            "version_after": version_after,
            "status": status,
            "reason": reason,
        }
        self.log.append_batch(entry)
        return [entry] + adjustments

    # -- 内部工具 --
    def _prepare(self, samples: list[dict[str, Any]], *, require_reference: bool = False,
                 model_name: str | None = None) -> list[_Sample]:
        """把反馈样本转成比对样本（特征快照 + 大模型结论），剔除字段不全的样本。"""
        from .features import FeatureSnapshot

        out: list[_Sample] = []
        if require_reference:
            # 同一ID保留最后一条，避免重复记录通过最小样本量门槛。
            samples = list({str(s.get("交易ID") or (s.get("fields") or {}).get("交易ID") or i): s
                            for i, s in enumerate(samples)}.values())
        seen_features = set()
        for s in samples:
            fields = {
                k: v
                for k, v in (s.get("fields") or {}).items()
                if v is not None and v != ""
            }
            if not fields:
                continue
            try:
                feats = self.agent.features_of_fields(fields)
            except Exception:
                continue
            if feats.missing_fields:
                continue  # 数据不完整的样本不参与一致性比对
            score = None
            if require_reference:
                if s.get("判定来源") != "大模型":
                    continue
                if model_name and s.get("reference_model") != model_name:
                    continue
                conclusion = s.get("大模型参考结论")
                if conclusion not in ("电诈风险", "正常", "人工复核"):
                    continue
                try:
                    value = s.get("大模型参考风险分")
                    if isinstance(value, bool):
                        continue
                    score = float(value)
                    if not math.isfinite(score) or not 0 <= score <= 1:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                from .single_input import PROVIDED, single_input_schema, validate_single_input
                if validate_single_input(fields, single_input_schema(self.agent), PROVIDED).errors:
                    continue
                from .known_samples import signature
                fingerprint = signature(feats)
                if fingerprint in seen_features:
                    continue
                seen_features.add(fingerprint)
            else:
                conclusion = str(s.get("结论") or s.get("conclusion") or "").strip()
            if conclusion not in ("电诈风险", "正常", "人工复核"):
                risk = str(s.get("模拟风险等级") or "")
                conclusion = (
                    llm_mod.conclusion_of_risk_level(risk) if risk else "人工复核"
                )
            if conclusion not in ("电诈风险", "正常", "人工复核"):
                conclusion = "人工复核"
            out.append(
                _Sample(
                    txn_id=str(s.get("交易ID") or fields.get("交易ID") or "手工输入"),
                    features=feats,
                    conclusion=conclusion,
                    score=score,
                )
            )
        return out

    def _current_version(self) -> str:
        try:
            cfg = json.loads(self.rules_config_path.read_text(encoding="utf-8"))
            return str(cfg.get("meta", {}).get("rule_set_version", "1.0"))
        except (OSError, json.JSONDecodeError):
            return "1.0"

    def _persist_config(self, applied: list[AdaptSuggestion] | None = None) -> None:
        """把引擎当前规则与 meta 写回 config/rules_config.json。

        同时持久化自适配序号（adapt_seq）与参数调整轨迹（param_changes）：
        冷却窗口跨进程生效，重启后不会对同一参数反复来回调整。
        """
        cfg = json.loads(self.rules_config_path.read_text(encoding="utf-8"))
        cfg.setdefault("meta", {})
        cfg["meta"]["rule_set_version"] = _bump_version(
            str(cfg.get("meta", {}).get("rule_set_version", "1.0"))
        )
        cfg["meta"]["updated_at"] = time.strftime("%Y-%m-%d")
        cfg["meta"]["last_self_adapt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        cfg["meta"]["adapt_seq"] = self._seq
        changes = cfg["meta"].get("param_changes")
        if not isinstance(changes, dict):
            changes = {}
        for a in applied or []:
            changes[f"{a.rule_id}.{a.param}"] = {
                "seq": self._seq,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "from": a.old_value,
                "to": a.new_value,
                "direction": a.direction,
            }
        # 只保留最近 30 条参数调整轨迹，避免配置文件无限膨胀
        if len(changes) > 30:
            ordered = sorted(
                changes.items(), key=lambda kv: int(kv[1].get("seq") or 0), reverse=True
            )[:30]
            changes = dict(ordered)
        cfg["meta"]["param_changes"] = changes
        rules_out = []
        for r in self.agent.engine.list_rules():
            rules_out.append(
                {
                    "rule_id": r.rule_id,
                    "priority": r.priority,
                    "name": r.name,
                    "rule_type": r.rule_type,
                    "enabled": r.enabled,
                    "params": r.params,
                    "description": r.description,
                }
            )
        cfg["rules"] = rules_out
        persist_config(self.rules_config_path, cfg)


def _bump_version(version: str) -> str:
    """规则集版本号自增：1.0 -> 1.1 -> 2.0。"""
    try:
        major, minor = str(version).split(".")
        return f"{major}.{int(minor) + 1}"
    except (ValueError, IndexError):
        return f"{version}.1"
