"""web_app.py：信用卡欺诈监测 Agent 本地 Web 应用入口。

复用现有规则引擎（agent/）与样本数据（data/），提供浏览器操作页面：
- 单笔判定：从样本选择或手工输入交易字段（选项字段以下拉选择），输出风险等级与聚合判定结果（命中明细仅留存后端）；
- 批量判定：对内置样本逐笔判定，或导入 Excel/CSV 文件批量判定；
- 规则管理：在线查看/更新 P0/P1/P2/P3 规则参数与启停状态，更新后对后续判定立即生效；
- 模型评估：以"模型风险分"至"模拟标签"列核对验证结果（标红"未选择类别"样本不参与类别验证）。

用法：
    python web_app.py [--host 127.0.0.1] [--port 8000]
                      [--data data/模拟信用卡用户交易数据.xlsx]
                      [--config config/rules_config.json]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import copy
import re
import secrets
import time
import threading
from bisect import bisect_right
from contextvars import copy_context
from zipfile import BadZipFile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl
from flask import Flask, jsonify, render_template, request, g
from itsdangerous import BadData, URLSafeTimedSerializer

from agent import symbolic as sr
from agent.agent import AssessmentResult, FraudAgent
from agent.data_loader import TransactionRecord, load_transactions, summarize, _to_int
from agent.llm import (
    CONFIG_REL,
    ENGINE_LABEL,
    ENGINE_MODEL,
    FIVE_COLS,
    call_chat_completions,
    conclusion_of_risk_level,
    config_info,
    get_active_model,
    get_llm_config,
    is_engine_model,
    list_llm_models,
    llm_assess,
    llm_config_path,
    reload_llm_config,
    resolve_model_name,
    reference_opinion,
    set_active_model,
)
from agent.self_verify import AssessCache, SelfVerifyEngine
from agent.single_input import (
    HISTORY_KEY, NO_HISTORY, SingleInput, single_input_schema, validate_single_input,
)
from agent.decision import decide_risk_level
from agent.rules import RuleResult
from agent.known_samples import KnownSampleLibrary
from agent.import_store import ImportedTransactionStore
from agent.input_contract import deduplicate_fields, normalize_fields, field_errors
from agent.rule_config import atomic_json_write, persist_config, validate_rule_changes
from agent.live_context import CURRENT_RUN, emit, registry as context_registry
from agent.context_management import policy_fingerprint

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = BASE_DIR / "data" / "模拟信用卡用户交易数据.xlsx"
DEFAULT_CONFIG = BASE_DIR / "config" / "rules_config.json"
# 页面版本号：页面右上角展示，用于确认浏览器加载到的是不是最新服务端
APP_VERSION = "2026.11.21-sr-clm"

# 每次调用大模型最多判定的笔数（防提示词过长、单次响应过大；批次内各笔结果按序对齐）
LLM_BATCH_SIZE = 6

# 分类候选从样本数据提取；前端布尔字段用下拉，其余分类允许输入新值。
OPTION_FIELDS = [
    "职业", "婚姻状态", "教育程度", "卡片产品", "卡片状态",
    "交易币种", "交易渠道", "交易类型",
    "是否高风险MCC", "是否跨区域", "是否夜间交易",
    "电话银行开通标识", "e支付开通标识", "ATM可用标识", "POS可用标识",
]

# 判定结果列：模型输出/模拟结果，不作为输入项，仅作结果展示与评估验证
RESULT_FIELDS = ["模型风险分", "规则命中数", "模拟风险等级", "模拟处置建议", "模拟标签"]

app = Flask(__name__)
# 模板改动后即使服务未重启也立即生效（避免长时间运行的进程一直吐旧页面）
app.jinja_env.auto_reload = True
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024


@app.after_request
def _no_cache_html(resp):
    """页面与接口响应禁止浏览器缓存，避免改动后仍加载旧版前端脚本。"""
    if resp.mimetype in ("text/html", "application/json"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp

# 全局单例：样本与规则引擎（进程内保持状态，规则更新后对后续判定生效）
_agent: FraudAgent | None = None
_records: list[TransactionRecord] = []
_records_by_id: dict[str, TransactionRecord] = {}
_sv: SelfVerifyEngine | None = None
_cache: AssessCache | None = None
_state_lock = threading.RLock()
_sr_tokens = URLSafeTimedSerializer(secrets.token_hex(32), salt="sr-assessment")
SR_EXPLANATION_SALT = "sr-field-explanation"


@app.before_request
def _start_live_context():
    if request.endpoint not in {"api_assess", "api_assess_batch", "api_assess_import", "api_llm_assess"}:
        return
    mode = request.headers.get("X-Context-Mode", "auto")
    if mode not in {"auto", "always", "observe"}:
        return jsonify({"error": "无效的上下文模式"}), 400
    try:
        run = context_registry.start(request.headers.get("X-Context-Run-ID"), request.endpoint, mode)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    g.live_context_run = run
    g.live_context_token = CURRENT_RUN.set(run)


@app.after_request
def _finish_live_context(response):
    run = getattr(g, "live_context_run", None)
    if run:
        run.finish("completed" if response.status_code < 400 else "failed")
        response.headers["X-Context-Run-ID"] = run.id
    return response


@app.teardown_request
def _reset_live_context(error=None):
    run = getattr(g, "live_context_run", None)
    if error and run and run.state["status"] == "running":
        run.finish("failed")
    token = g.pop("live_context_token", None)
    if token is not None:
        CURRENT_RUN.reset(token)


@app.before_request
def _lock_rule_state():
    # 模型请求等待网络时不占有状态锁；其最终规则计算和校准单独加锁。
    if request.endpoint not in {"api_assess", "api_assess_batch", "api_assess_import", "api_llm_assess",
                                "index", "static", "api_health", "api_llm_models", "api_context", "api_sr_explain"}:
        _state_lock.acquire()
        g.rule_state_locked = True


@app.teardown_request
def _release_request_resources(error=None):
    for owner in (_cache, getattr(_sv, "pool", None), getattr(_sv, "log", None)):
        if owner is not None:
            owner.close()
    if getattr(g, "rule_state_locked", False):
        g.rule_state_locked = False
        _state_lock.release()


@app.errorhandler(ValueError)
def _invalid_request(error):
    return jsonify({"error": str(error)}), 400


def init_agent(data_path: str | Path, config_path: str | Path) -> None:
    """初始化 Agent 与样本数据（进程启动时调用一次）。"""
    global _agent, _records, _records_by_id, _sv, _cache
    _agent = FraudAgent(rules_config=config_path)
    _agent.load_decision_config(config_path)
    _records = load_transactions(data_path)
    _agent.reference_samples = KnownSampleLibrary(_records)
    _records_by_id = {r.txn_id: r for r in _records}
    _sv = SelfVerifyEngine(_agent, BASE_DIR, config_path)
    _sv.ensure_init()  # 确保 SQLite 反馈池（data/fraud_agent.db）与 rules.md 白盒记录就绪
    _cache = AssessCache(BASE_DIR)  # 大模型判定结果缓存（同库 data/fraud_agent.db -> assess_cache）


def _get_cache() -> AssessCache:
    if _cache is None:
        raise RuntimeError("缓存尚未初始化")
    return _cache


def _get_agent() -> FraudAgent:
    if _agent is None:
        raise RuntimeError("Agent 尚未初始化")
    return _agent


def _get_import_store() -> ImportedTransactionStore:
    base = _sv.base if _sv is not None else BASE_DIR
    return ImportedTransactionStore(base / "data" / "fraud_agent.db")


def _rule_config_path() -> Path:
    return _sv.rules_config_path if _sv is not None else DEFAULT_CONFIG


def _monitored_records() -> list[TransactionRecord]:
    records = {record.txn_id: record for record in _records}
    for txn_id, fields in _get_import_store().load_fields().items():
        record = _build_record(fields)
        record.extra["imported"] = True
        records[txn_id] = record
    return list(records.values())


def _find_transaction(txn_id: str) -> TransactionRecord | None:
    fields = _get_import_store().load_fields().get(txn_id)
    if fields is not None:
        record = _build_record(fields)
        record.extra["imported"] = True
        return record
    return _records_by_id.get(txn_id)


def _to_score(value: Any) -> float | None:
    """把字段值转为模型风险分（不可解析时返回 None）。"""
    if value is None:
        return None
    try:
        score = float(value)
        return score if math.isfinite(score) else None
    except (TypeError, ValueError):
        return None


def _acc_dict(actual: list[Any], simulated: list[Any], name: str) -> dict[str, Any]:
    """计算一致率指标（与 evaluate.py 口径一致）。"""
    total = len(actual)
    correct = sum(1 for a, s in zip(actual, simulated, strict=True) if a == s)
    matrix = Counter((a, s) for a, s in zip(actual, simulated, strict=True) if a != s)
    return {
        "维度": name,
        "样本数": total,
        "一致数": correct,
        "一致率": round(correct / total, 4) if total else 0.0,
        "不一致明细(前10)": [
            {"Agent": str(a), "模拟": str(s), "次数": n}
            for (a, s), n in matrix.most_common(10)
        ],
    }


# ---------------- 页面 ----------------
@app.route("/")
def index():
    return render_template("index.html")


@app.get("/api/context/<uuid:run_id>")
def api_context(run_id):
    run = context_registry.get(str(run_id))
    if run is None:
        return jsonify({"error": "上下文尚未建立或已过期"}), 404
    snapshot = run.snapshot()
    if request.args.get("after") == str(snapshot["revision"]):
        return jsonify({"unchanged": True, "revision": snapshot["revision"], "status": snapshot["status"]})
    return jsonify(snapshot)


# ---------------- 样本 ----------------
@app.route("/api/summary")
def api_summary():
    return jsonify(summarize(_records))


@app.route("/api/dashboard")
def api_dashboard():
    """只读总览：按当前规则评估内置及上传交易，不调用大模型或调整规则。"""
    agent = _get_agent()
    records = _monitored_records()
    transactions = []
    for record in records:
        result = agent.assess(record)
        fields = record.fields
        transactions.append({
            "id": record.txn_id,
            "customer_id": record.customer_id,
            "amount": fields.get("交易金额"),
            "currency": fields.get("交易币种"),
            "time": str(fields.get("交易时间") or ""),
            "city": fields.get("交易城市"),
            "channel": fields.get("交易渠道"),
            "source": "批量上传" if record.extra.get("imported") else record.source_label,
            "level": result.risk_level,
            "score": result.model_score,
            "hit_count": result.hit_rule_count,
            "disposal": result.disposal_suggestion,
            "label": result.simulated_label,
            "summary": _public_summary(result.summary),
            "basis": _risk_basis(result.hit_rules),
        })
    levels = {level: 0 for level in ("低", "中", "高", "数据不完整")}
    levels.update(Counter(item["level"] for item in transactions))
    rules = agent.engine.list_rules()
    return jsonify({
        "total": len(transactions),
        "levels": levels,
        "sources": dict(Counter(item["source"] for item in transactions)),
        "sample_count": sum(not record.extra.get("imported") for record in records),
        "imported_count": sum(bool(record.extra.get("imported")) for record in records),
        "rules": {"total": len(rules), "enabled": sum(bool(rule.enabled) for rule in rules)},
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_date": max((item["time"][:10] for item in transactions), default=""),
        "assessment_mode": "local_rules",
        "transactions": transactions,
    })


@app.route("/api/samples")
def api_samples():
    """样本下拉列表：交易ID、客户ID、样本来源、模拟风险等级、模型风险分。"""
    items = [
        {
            "交易ID": r.txn_id,
            "客户ID": r.customer_id,
            "来源": r.source_label,
            "模拟风险等级": r.simulated_risk_level,
            "模型风险分": r.model_score,
        }
        for r in _records
    ]
    return jsonify(items)


@app.route("/api/sample/<path:txn_id>")
def api_sample(txn_id: str):
    rec = _find_transaction(txn_id)
    if rec is None:
        return jsonify({"error": f"未找到交易 {txn_id}"}), 404
    return jsonify({"交易ID": rec.txn_id,
                    "来源": "批量上传" if rec.extra.get("imported") else rec.source_label,
                    "字段": rec.fields})


@app.route("/api/field_options")
def api_field_options():
    """选项字段的候选值：从样本数据提取，供下拉选择（含未选择类别样本）。"""
    options: dict[str, list[str]] = {}
    for name in OPTION_FIELDS:
        seen: set[str] = set()
        for r in _records:
            v = r.fields.get(name)
            if v is not None and str(v).strip():
                seen.add(str(v).strip())
        options[name] = sorted(seen)
    return jsonify({"option_fields": OPTION_FIELDS, "options": options,
                    "single_schema": single_input_schema(_get_agent())})


# ---------------- 判定 ----------------
@app.route("/api/assess", methods=["POST"])
def api_assess():
    """单笔判定（大模型优先 → 缓存复用 → 本地引擎兜底）。

    请求体二选一：
    - {"txn_id": "TXN2026090001"}: 从样本数据取该笔的交易特征输入；
    - {"fields": {...}}: 手工输入交易字段构造一笔判定。

    已判定过的数据（同交易ID+客户ID+特征指纹命中 SQLite 缓存）直接复用
    既有大模型结果，不再重复调用大模型。输出五列：模型风险分/模拟风险等级/
    规则命中数/模拟处置建议/模拟标签 + 结论 + 判定来源 + 引擎对照 + 样本对照。
    """
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "请求体必须为JSON对象"}), 400
    # 明确传入fields时始终使用实际输入，不能被已选样本覆盖。
    if "fields" in body:
        if not isinstance(body["fields"], dict):
            return jsonify({"error": "fields必须为字段对象"}), 400
        fields = dict(body["fields"])
        # 手工输入中的结果列不能用作输入，也不能伪装为样本标签。
        for key in RESULT_FIELDS + ["结论", "依据", "样本模型风险分", "风险等级", "输出标签"]:
            fields.pop(key, None)
    elif "txn_id" in body:
        rec = _find_transaction(str(body["txn_id"]))
        if rec is None:
            return jsonify({"error": f"未找到交易 {body['txn_id']}"}), 404
        fields = dict(rec.fields)
    else:
        return jsonify({"error": "请求体需包含 txn_id 或 fields"}), 400

    checked = validate_single_input(fields, single_input_schema(_get_agent()), body.get("history_status"))
    if checked.errors:
        return jsonify({"error": "请先完善必填字段", "field_errors": checked.errors}), 400
    fields = checked.fields
    if checked.unavailable:
        return jsonify(_single_incomplete_detail(checked))

    # 完整历史状态是表单元信息；不改变原有特征指纹，兼容已有完整样本缓存。
    fields = {k: v for k, v in fields.items() if k != HISTORY_KEY}
    data = run_llm_assess([fields], model_name=body.get("model"))
    results = data.get("results") or []
    if not results:
        return jsonify({"error": "判定失败，未生成结果"}), 500
    result = results[0]
    result["判定笔数"] = data["判定笔数"]
    result["缓存命中数"] = data["缓存命中数"]
    result["新判定数"] = data["新判定数"]
    result["大模型调用次数"] = data["大模型调用次数"]
    result["llm_used"] = data["llm_used"]
    result["status"] = data["status"]
    result["模型"] = data.get("model_display")
    result["adapt_batch"] = data.get("adapt_batch")
    result["adapt_note"] = data.get("adapt_note", "")
    result[HISTORY_KEY] = checked.history_status
    analysis = result.get("sr_analysis")
    if analysis and analysis["status"] == "ready":
        analysis["formula_terms"] = data["sr_summary"]["formula_terms"]
    return jsonify(result)


def _single_incomplete_detail(checked: SingleInput) -> dict[str, Any]:
    """复用现有数据不完整分层；不对缺失历史评分，不调用LLM或写入反馈/缓存。"""
    agent = _get_agent()
    rec = _build_record(checked.fields)
    if checked.history_status == NO_HISTORY:
        reason = "已确认无历史记录，历史笔数为0；近7日入出账比无法计算，不能据此推断零风险"
    else:
        reason = "历史数据未完整提供，不能将缺失值视为0或正常"
    reason += "；待补充：" + "、".join(checked.unavailable)
    rule = agent.engine.get_rule("P0_DATA_QUALITY")
    results = [RuleResult(rule.rule_id, rule.priority, rule.name, True, reason)] if rule and rule.enabled else []
    decision = decide_risk_level(None, results, agent.risk_config, agent.output_mapping)
    assessed = AssessmentResult(
        txn_id=rec.txn_id, customer_id=rec.customer_id, source_label=rec.source_label,
        model_score=None, features={}, rule_results=results,
        hit_rules=[{"rule_id": r.rule_id, "priority": r.priority, "name": r.name, "reason": r.reason} for r in results],
        risk_level=decision.risk_level, disposal_suggestion=decision.disposal_suggestion,
        simulated_label=decision.simulated_label, hit_rule_count=len(results), summary=reason,
    )
    detail = _compose_detail(rec, None, assessed, source_label="本地引擎（数据质量检查）")
    detail.update({
        HISTORY_KEY: checked.history_status, "待补充字段": checked.unavailable,
        "判定笔数": 1, "缓存命中数": 0, "新判定数": 1, "大模型调用次数": 0,
        "llm_used": False, "status": "数据不完整，需补齐数据或人工核验",
        "adapt_note": "历史数据不完整，本次仅执行数据质量检查。",
    })
    run = CURRENT_RUN.get()
    detail["sr_analysis"] = sr.explain(None, rec.fields, assessed.risk_level, unavailable=reason)
    if run:
        run.snapshot_batch("runtime", kind="runtime", stage="data_quality", engine_mode=True,
                           inputs=[_strip_result_fields(checked.fields)],
                           unavailable=checked.unavailable, results=[detail])
        emit("data_quality", "历史数据不完整，仅执行本地数据质量检查，未调用模型")
    return detail


@app.route("/api/assess_batch", methods=["POST"])
def api_assess_batch():
    """批量判定：对全部样本逐笔判定（大模型优先 → 缓存复用 → 本地引擎兜底）。

    返回逐笔五列结果（模型风险分/模拟风险等级/规则命中数/模拟处置建议/模拟标签）、
    结论、判定来源与引擎对照；重复判定命中缓存时不再调用大模型。
    """
    data = run_llm_assess([r.fields for r in _records])
    return jsonify(data)


def _read_table(file_bytes: bytes, filename: str) -> tuple[list[str], list[list[Any]]]:
    """解析上传文件为表头与数据行（支持 .xlsx 与 .csv）。"""
    fname = (filename or "").lower()
    if fname.endswith(".csv") or fname.endswith(".txt"):
        raw = file_bytes
        text = None
        for enc in ("utf-8-sig", "utf-8", "gbk"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError("CSV 编码无法识别（支持 UTF-8 / GBK）")
        reader = csv.reader(io.StringIO(text))
        rows = [row for row in reader if row and any(c.strip() for c in row)]
    else:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        ws = wb.active
        rows = [
            list(row)
            for row in ws.iter_rows(values_only=True)
            if any(v is not None for v in row)
        ]
    if not rows:
        raise ValueError("文件内容为空")
    header = [str(h).strip() if h is not None else "" for h in rows[0]]
    if not header or not header[0]:
        raise ValueError("文件缺少表头")
    data = rows[1:]
    return header, data


def _records_from_rows(header: list[str], data: list[list[Any]]) -> tuple[list[TransactionRecord], list[dict[str, Any]]]:
    """把导入行转成交易记录；返回 (记录, 跳过明细)。"""
    col_index = {name: i for i, name in enumerate(header) if name}
    records: list[TransactionRecord] = []
    skipped: list[dict[str, Any]] = []
    for row_no, raw in enumerate(data, start=2):
        row_map: dict[str, Any] = {}
        for name, i in col_index.items():
            if i < len(raw):
                row_map[name] = raw[i]
        txn_id = str(row_map.get("交易ID") or "").strip()
        if not txn_id:
            skipped.append({"行号": row_no, "原因": "缺少交易ID"})
            continue
        row_map["交易ID"] = txn_id
        row_map = normalize_fields(row_map)
        errors = field_errors(row_map)
        if errors:
            skipped.append({"行号": row_no, "原因": "；".join(f"{key}：{value}" for key, value in errors.items())})
            continue
        score = row_map.get("模型风险分")
        try:
            if score not in (None, "") and not math.isfinite(float(score)):
                raise ValueError("参考分必须有限")
            records.append(
                TransactionRecord(
                    txn_id=txn_id,
                    customer_id=str(row_map.get("客户ID", "")).strip(),
                    fields=row_map,
                    is_unselected=False,
                    model_score=float(score) if score not in (None, "") else None,
                    simulated_hit_count=_to_int(row_map.get("规则命中数")),
                    simulated_risk_level=(
                        str(row_map.get("模拟风险等级"))
                        if row_map.get("模拟风险等级") is not None else None
                    ),
                    simulated_disposal=(
                        str(row_map.get("模拟处置建议"))
                        if row_map.get("模拟处置建议") is not None else None
                    ),
                    simulated_label=(
                        str(row_map.get("模拟标签"))
                        if row_map.get("模拟标签") is not None else None
                    ),
                )
            )
        except (TypeError, ValueError):
            skipped.append({"行号": row_no, "原因": f"模型风险分[{score}]无法解析"})
    return records, skipped


@app.route("/api/assess_import", methods=["POST"])
def api_assess_import():
    """数据导入批量判定：上传 Excel/CSV，按表头逐行解析并判定，返回明细与跳过统计。"""
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "请选择要导入的文件（Excel/CSV）"}), 400
    try:
        header, data = _read_table(f.read(), f.filename)
    except (ValueError, BadZipFile, openpyxl.utils.exceptions.InvalidFileException) as e:
        return jsonify({"error": str(e)}), 400

    records, skipped = _records_from_rows(header, data)
    if not records:
        return jsonify({"error": "未解析到有效交易记录（每行需有交易ID）", "跳过明细": skipped}), 400

    original_valid = len(records)
    by_id = {record.txn_id: record for record in records}
    records = list(by_id.values())
    result = run_llm_assess([r.fields for r in records])
    monitoring = _get_import_store().upsert(
        [record.fields for record in records], {record.txn_id for record in _records}
    )
    return jsonify(
        {
            **monitoring,
            "文件名": f.filename,
            "总行数": len(data),
            "有效记录": len(records),
            "重复记录": original_valid - len(records),
            "跳过": len(skipped),
            "跳过明细": skipped,
            "结果": result["results"],
            "sr_summary": result.get("sr_summary"),
            "判定笔数": result["判定笔数"],
            "缓存命中数": result["缓存命中数"],
            "新判定数": result["新判定数"],
            "大模型调用次数": result["大模型调用次数"],
            "llm_used": result["llm_used"],
            "status": result["status"],
            "self_adapt": result.get("self_adapt", []),
            "adapt_batch": result.get("adapt_batch"),
            "adapt_note": result.get("adapt_note", ""),
            "rule_set_version": result.get("rule_set_version", "1.0"),
            "rules_log": result.get("rules_log", ""),
        }
    )


# ---------------- 大模型判定 + 规则自适配 ----------------
def _build_record(fields: dict[str, Any]) -> TransactionRecord:
    """把用户输入的字段字典构造为一笔待判定交易。"""
    fields = {k: v for k, v in normalize_fields(fields).items() if v is not None and v != ""}
    return TransactionRecord(
        txn_id=str(fields.get("交易ID") or "手工输入"),
        customer_id=str(fields.get("客户ID") or ""),
        fields=fields,
        is_unselected=False,
        model_score=_to_score(fields.get("模型风险分")),
    )


def _strip_result_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """剔除判定结果列（验证依据/模型输出），只保留输入特征后传给大模型。

    样本 Excel 的「模型风险分」至「模拟标签」列是模型评估的验证依据，
    若原样塞给大模型，模型会直接照抄预填列，判定结果将失去独立生成意义。
    """
    excluded = set(RESULT_FIELDS) | {"参考风险等级", "参考结论", "大模型参考风险等级", "大模型参考结论",
                                   "大模型参考风险分", "大模型参考依据", "结论", "依据", "风险等级", "输出标签"}
    return {k: v for k, v in fields.items() if k not in excluded}


def _public_summary(summary: str) -> str:
    """前后端分离：对外摘要不携带命中规则枚举。

    命中明细（规则编码、名称、阈值原因）仅留存后端：反馈池、rules.md
    白盒记录与规则管理页；前端只展示风险分/等级/结论/处置建议等聚合结果。
    """
    return re.sub(r"，命中规则\[[^\]]*\]", "", summary or "")


# 命中规则 -> 对外风险信号措辞：概括成一行「风险依据」，不逐条展开、不带优先级编号
_RULE_SIGNALS = {
    "P0_BLACKLIST": "交易主体有既往风险记录，需重点核实",
    "P1_FUND_FLOW": "资金进出模式明显偏离平时，需核实资金来源与用途",
    "P2_FUND_RATIO": "近期资金进出节奏偏快，值得留意",
    "P1_RISK_COMBO": "多种用卡异常同时出现，建议尽快复核",
    "P2_NIGHT": "近期深夜时段交易偏多，与平时活动节奏不符",
    "P2_CROSS_REGION": "交易地点不在常活动地区，需核实用卡场景",
    "P2_ONLINE_REGION": "线上或异地交易明显增多，建议加强认证",
    "P2_HIGH_RISK_MCC": "多在易涉风险的商户类型交易，值得留意",
    "P3_MID_REVIEW": "风险介于高低之间，建议人工再看一眼",
    "P3_LOW_RECOVERY": "用卡习惯平稳、整体风险偏低，可按正常流程处理",
}


def _risk_basis(hit_rules: list[dict[str, Any]] | None) -> str:
    """把命中明细概括为一行风险依据：只列信号措辞，不暴露规则名称/阈值/逐条对应。"""
    ids = [r.get("rule_id") for r in hit_rules or []]
    if "P0_DATA_QUALITY" in ids:
        return "关键交易信息缺失，需补齐数据或人工核验后才能给出完整结论"
    signals = list(dict.fromkeys(_RULE_SIGNALS[i] for i in ids if i in _RULE_SIGNALS))
    if not signals:
        return "本笔交易特征整体平稳，暂未发现明显异常"
    if signals == [_RULE_SIGNALS["P3_LOW_RECOVERY"]]:
        return "整体交易特征平稳、风险较低，可按恢复流程处理"
    return "；".join(signals)


def _compose_detail(
    rec: TransactionRecord,
    row: dict[str, Any] | None,
    engine_res: AssessmentResult,
    from_cache: bool = False,
    fallback_status: str = "",
    source_label: str = "",
) -> dict[str, Any]:
    """组装单笔判定的统一返回结构（五列 + 结论 + 依据 + 判定来源 + 引擎对照 + 样本对照）。"""
    if row is not None:
        detail: dict[str, Any] = {
            "交易ID": str(row.get("交易ID") or rec.txn_id),
            "客户ID": rec.customer_id,
            "样本来源": rec.source_label,
            "模型风险分": engine_res.model_score,
            "模拟风险等级": engine_res.risk_level,
            "规则命中数": engine_res.hit_rule_count,
            "模拟处置建议": engine_res.disposal_suggestion,
            "模拟标签": engine_res.simulated_label,
            "结论": conclusion_of_risk_level(engine_res.risk_level),
            "依据": _public_summary(engine_res.summary) + "；大模型评分依据：" + str(row.get("依据") or ""),
            "判定来源": "缓存复用(大模型)" if from_cache else "大模型",
        }
    else:
        conclusion = conclusion_of_risk_level(engine_res.risk_level)
        detail = {
            "交易ID": rec.txn_id,
            "客户ID": rec.customer_id,
            "样本来源": rec.source_label,
            "模型风险分": engine_res.model_score,
            "模拟风险等级": engine_res.risk_level,
            "规则命中数": engine_res.hit_rule_count,
            "模拟处置建议": engine_res.disposal_suggestion,
            "模拟标签": engine_res.simulated_label,
            "结论": conclusion,
            "依据": _public_summary(engine_res.summary),
            "判定来源": source_label or f"本地引擎（{fallback_status or '大模型不可用'}）",
        }
    detail["风险依据"] = _risk_basis(engine_res.hit_rules)
    reference_level, reference_conclusion = reference_opinion(row)
    detail["大模型参考风险等级"] = reference_level
    detail["大模型参考结论"] = reference_conclusion
    detail["大模型参考"] = ({"模型风险分": row.get("模型风险分"), "风险等级": reference_level,
                             "结论": reference_conclusion, "依据": str(row.get("依据") or "")}
                            if row is not None and reference_conclusion else None)
    detail["引擎对照"] = {
        "模型风险分": engine_res.model_score,
        "模拟风险等级": engine_res.risk_level,
        "规则命中数": engine_res.hit_rule_count,
        "处置建议": engine_res.disposal_suggestion,
        "输出标签": engine_res.simulated_label,
    }
    if any(
        v is not None
        for v in (
            rec.model_score,
            rec.simulated_hit_count,
            rec.simulated_risk_level,
            rec.simulated_disposal,
            rec.simulated_label,
        )
    ):
        detail["样本对照"] = {
            "模型风险分": rec.model_score,
            "模拟风险等级": rec.simulated_risk_level,
            "规则命中数": rec.simulated_hit_count,
            "模拟处置建议": rec.simulated_disposal,
            "模拟标签": rec.simulated_label,
        }
    return detail


def run_llm_assess(
    fields_list: list[dict[str, Any]], model_name: str | None = None
) -> dict[str, Any]:
    report = sr.load_report(BASE_DIR)
    if not app.config.get("ISOLATE_RUNTIME", False):
        return _attach_sr(_run_llm_assess(fields_list, model_name), fields_list, report)
    with _state_lock:
        agent = copy.copy(_get_agent())
        agent.engine = copy.deepcopy(agent.engine)
        base = _sv.base if _sv is not None else BASE_DIR
        path = _sv.rules_config_path if _sv is not None else DEFAULT_CONFIG
    sv = SelfVerifyEngine(agent, base, path)
    cache = AssessCache(base)
    try:
        return _attach_sr(_run_llm_assess(fields_list, model_name, _runtime=(agent, sv, cache)), fields_list, report)
    finally:
        for owner in (sv.pool, sv.log, cache):
            owner.close()


def _sr_overview_items(items):
    selected = items[:3]
    # Give the overview a relevant combination even when individual fields dominate.
    if not any(item["kind"] == "组合" for item in selected):
        combination = next((item for item in items if item["kind"] == "组合"), None)
        if combination is not None:
            selected.append(combination)
    return selected


def _attach_sr(result, fields_list, report):
    rows = result.get("results", [])
    fields_list = deduplicate_fields(fields_list)
    if not report or len(rows) != len(fields_list):
        return result
    rules_path = _sv.rules_config_path if _sv is not None else DEFAULT_CONFIG
    active = sr.active_review(BASE_DIR, rules_path, result.get("model"))
    policy = report["replay"]["comparison"].get("sr", {}).get("policy")
    for row, fields in zip(rows, fields_list, strict=True):
        grade = row["模拟风险等级"]
        analysis = sr.explain(report, fields, grade, unavailable="基础判定所需数据不完整" if grade == "数据不完整" else None)
        if analysis["status"] == "ready" and analysis["impacts"]:
            analysis["explanation_token"] = _sr_tokens.dumps({
                "version": report["version"],
                "scope": "transaction",
                "score": analysis["score"],
                "items": {
                    item["id"]: {
                        "without": item["without"],
                        "inputs": {
                            name: value for name, value in item["inputs"].items()
                            if sr.finite(value) or isinstance(value, bool) or value in ("是", "否")
                        },
                    }
                    for item in _sr_overview_items(analysis["impacts"])
                },
            }, salt=SR_EXPLANATION_SALT)
        if grade in sr.LABELS:
            trigger = sr.review_condition(policy, fields, grade)
            analysis["review_token"] = _sr_tokens.dumps({
                "txn": row["交易ID"], "fingerprint": AssessCache.fingerprint(fields), "grade": grade,
                "rules": row.get("规则集版本", result.get("rule_set_version")),
                "source": row.get("判定来源"), "formula": report["version"], "trigger": trigger,
                "candidate_inputs": {name: fields.get(name) for name in policy["fields"]} if policy else {},
                "impacts": [item["id"] for item in analysis.get("impacts", [])[:3]],
            })
            if (active and row.get("规则集版本") == active["rules"] and row.get("大模型参考")
                    and sr.review_condition(active["policy"], fields, grade)):
                analysis["review_suggestion"] = active["policy"]["name"]
                analysis["review_version"] = active["version"]
        row["sr_analysis"] = analysis
    summary = sr.summarize(rows, report)
    summary["cohort"] = report["cohort"]
    summary["formula_terms"] = [
        {key: term[key] for key in ("name", "coefficient", "center", "scale")}
        for term in report["formula"]["terms"]
    ]
    if summary["items"]:
        summary["explanation_token"] = _sr_tokens.dumps({
            "version": report["version"],
            "scope": "batch",
            "total": summary["total"],
            "scored": summary["scored"],
            "items": {
                item["id"]: {key: item[key] for key in ("average", "up", "down")}
                for item in _sr_overview_items(summary["items"])
            },
        }, salt=SR_EXPLANATION_SALT)
    result["sr_summary"] = summary
    return result


@app.get("/api/sr/report")
def api_sr_report():
    report = sr.load_report(BASE_DIR)
    return jsonify(report) if report else (jsonify({"error": "暂无 SR 实验报告"}), 404)


@app.post("/api/sr/explain")
def api_sr_explain():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("token"), str):
        return jsonify({"error": "请先完成判定，再生成解释"}), 400
    try:
        facts = _sr_tokens.loads(body["token"], salt=SR_EXPLANATION_SALT, max_age=86400)
    except BadData:
        return jsonify({"error": "这笔判定的解释凭证已失效，请重新判定"}), 400

    report = sr.load_report(BASE_DIR)
    if not report or facts["version"] != report["version"]:
        return jsonify({"error": "SR 公式已更新，请重新判定后再解释"}), 409
    items_by_id = {item["id"]: item for item in report["importance"]}
    if not facts["items"] or any(key not in items_by_id for key in facts["items"]):
        return jsonify({"error": "暂无可用于解读的字段影响数据"}), 404

    model = get_llm_config(get_active_model())
    if not model.ready:
        return jsonify({"error": "当前没有可用的大模型，可在「模型与记录」选择已配置的模型"}), 503

    batch = facts["scope"] == "batch"
    thresholds = report["formula"]["thresholds"]
    cohort = report["cohort"]
    target = ("数据集自带的参考风险等级" if cohort.get("target") == "dataset_grade"
              else "Agent 历史判定等级")
    evidence = {"SR 拟合目标": target, "字段影响": []}
    if batch:
        evidence.update({"本批交易笔数": facts["total"], "可计算笔数": facts["scored"]})
    else:
        evidence["本笔 SR 分数"] = round(facts["score"], 3)
        evidence["本笔 SR 估计等级"] = sr.LEVELS[bisect_right(thresholds, facts["score"])]

    for key, impact in facts["items"].items():
        item = items_by_id[key]
        test = item["test"]
        interval = test["interval"]
        if interval and interval[0] > 0:
            validation = f"保留此项后，公式在测试集上更接近{target}"
        elif interval and interval[1] < 0:
            validation = f"去掉此项后，公式在测试集上更接近{target}"
        else:
            validation = "整体作用尚不确定"
        entry = {
            "类型": item["kind"],
            "字段或组合": item["name"],
            "涉及字段": item["fields"],
            "测试集结论": validation,
        }
        if batch:
            entry.update({"本批平均影响幅度": round(impact["average"], 3),
                          "推高笔数": impact["up"], "压低笔数": impact["down"]})
        else:
            entry.update({
                "本笔字段值": impact["inputs"],
                "本笔分数影响（正为推高，负为压低）": round(facts["score"] - impact["without"], 3),
                "移除后 SR 分数": round(impact["without"], 3),
                "移除后 SR 估计等级": sr.LEVELS[bisect_right(thresholds, impact["without"])],
            })
        evidence["字段影响"].append(entry)
    if batch:
        focus = (
            "说清本批哪个因素影响最大，以及它在这些交易里大多把 SR 分数推向哪边。"
            "再选一个与它有明显差异的因素，结合测试集的结果解释这种差异。"
        )
    else:
        focus = (
            "如果某个因素单独拿掉就会改变 SR 的估计等级，从这个变化讲起，并说清是哪个因素。"
            "再说另一项在本笔怎么起作用，或这种作用在测试集里是否也看得见。"
            "没有等级变化时，就讲最明显的分数影响，以及测试集上观察到了什么。"
        )
    messages = [
        {"role": "system", "content": (
            "给同事发一小段中文说明，用两三句讲清一件主要发现，全段约 90 至 130 字。"
            + focus +
            "可用一两个数字点明差异。组合有明显作用时可一并说明，测试结果支持时才说它对拟合目标有额外解释力。"
            "依据所给候选项和证据判断，别说‘唯一’，别合计各项分差。等级只指 SR 估计。"
            "只交付给同事看的正文，省掉开场、公式、指标名、计算口径及逐项汇报。"
            "用日常措辞，也别推断欺诈原因或提出处置建议。"
        )},
        {"role": "user", "content": json.dumps(evidence, ensure_ascii=False)},
    ]
    text = call_chat_completions(model, messages, temperature=0.1)
    if not text or not text.strip():
        return jsonify({"error": "大模型暂未返回解读"}), 502
    explanation = " ".join(text.split())
    return jsonify({"explanation": explanation, "model": model.display})


@app.post("/api/sr/review")
def api_sr_review():
    report = sr.load_report(BASE_DIR)
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("grade") not in sr.LEVELS or not isinstance(body.get("token"), str):
        return jsonify({"error": "请选择人工复核等级"}), 400
    try:
        assessment = _sr_tokens.loads(body["token"], max_age=86400)
    except BadData:
        return jsonify({"error": "判定记录已过期，请重新判定"}), 400
    if not report or assessment["formula"] != report["version"]:
        return jsonify({"error": "公式版本已更新，请重新判定"}), 409
    case_id = sr.digest([assessment["txn"], assessment["fingerprint"], assessment["rules"],
                         assessment["source"], assessment["formula"]])[:24]
    grade = body["grade"]
    replay = report["replay"]
    comparison = replay["comparison"].get("sr", {})
    checked = {"triggered": assessment["trigger"], "held_out_reviews": comparison.get("reviews"),
               "held_out_mid_high": comparison.get("high", 0) + comparison.get("medium", 0),
               "status": "通过" if replay["passed"] else "继续观察", "reasons": replay["reasons"]}
    review = {**assessment, "reference_grade": grade, "source_of_reference": "人工复核录入",
              "recorded_at": datetime.now(timezone.utc).isoformat(), "candidate_check": checked}
    workspace = _sv.base if _sv is not None else BASE_DIR
    atomic_json_write(workspace / "output" / "sr" / report["version"] / "reviews" / f"{case_id}.json", review)
    return jsonify({"id": case_id, "different": grade != assessment["grade"], "validation": checked})


def _run_llm_assess(
    fields_list: list[dict[str, Any]], model_name: str | None = None, *, _runtime=None
) -> dict[str, Any]:
    """单笔/批量判定主流程（大模型优先 → 缓存复用 → 本地引擎兜底 → 规则自适配）。

    model_name：使用配置文件 config/llm_config.json 中的哪个模型；为空则用当前
    生效模型（页面「模型选择」所选，缺省取配置文件的 default_model）。

    1. 对每笔按 交易ID + 客户ID + 特征指纹 查 SQLite 判定缓存：
       命中直接复用既有大模型结果（判定来源=缓存复用(大模型)），不再调用大模型、
       不再重复入反馈池，避免重复消耗 token；缓存按「模型 + 规则指纹」隔离，
       切换模型后旧模型的结果不会当作当前模型的判定复用；
    2. 未命中的笔分批（LLM_BATCH_SIZE）调用大模型；给大模型的输入剔除
       「模型风险分」至「模拟标签」等验证列，确保五列是独立生成的判定结果；
    3. 大模型未配置/调用失败/输出解析失败 → 该批降级本地规则引擎兜底
       （generate_score=True 动态生成风险分），其余批次仍尝试大模型；
    4. 只有"大模型成功判定"的结果写入缓存；新判定样本（含引擎兜底）入反馈池
       并触发规则自适配（白盒记录追加到 rules.md）。
    """
    agent = _runtime[0] if _runtime else _get_agent()
    sv = _runtime[1] if _runtime else _sv if _sv is not None else SelfVerifyEngine(agent, BASE_DIR, DEFAULT_CONFIG)
    cache = _runtime[2] if _runtime else _cache if _cache is not None else AssessCache(BASE_DIR)
    input_count = len(fields_list)
    fields_list = deduplicate_fields(fields_list)
    for fields in fields_list:
        errors = field_errors(fields)
        if errors:
            raise ValueError("交易输入无效：" + "、".join(errors))
    records = [_build_record(f) for f in fields_list]
    emit("validated", f"已校验 {len(records)} 笔交易，正在检索缓存与参考样本")

    # 本次使用的模型（来自固定配置文件），用于缓存隔离与结果展示
    llm_cfg = get_llm_config(model_name)
    active_model = llm_cfg.name or get_active_model()
    # 选择「默认（原始规则引擎）」：完全不调用大模型，直接用原始规则集判定
    engine_mode = llm_cfg.name == ENGINE_MODEL

    # 大模型参考输入：当前规则摘要 + 历史反馈池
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
    history = []  # 自动预测反馈不再作为有标签训练样本。
    run = CURRENT_RUN.get()
    if run:
        run.snapshot_batch("runtime", stage="cache_lookup", kind="runtime", rules=rules,
                           inputs=[_strip_result_fields(record.fields) for record in records],
                           model=llm_cfg.display, engine_mode=engine_mode)
    # 当前生效规则指纹 + 模型名：规则或模型变化时旧缓存自动失效
    rules_fp = AssessCache.rules_fingerprint(
        rules, model=ENGINE_MODEL if engine_mode else llm_cfg.model,
        reference_version=agent.reference_samples.version,
        profile=llm_cfg.name, base_url=getattr(llm_cfg, "base_url", ""),
    )
    # Context strategy/budget/mode changes invalidate old model assessments.
    rules_fp = policy_fingerprint(rules_fp, run.mode if run else "auto")

    # 1) 缓存命中直接复用（不重复调用大模型）
    todo: list[tuple[int, TransactionRecord, str]] = []  # (全局下标, 记录, 特征指纹)
    hit_details: dict[int, dict[str, Any]] = {}
    model_rows: dict[int, dict[str, Any]] = {}
    cached_hits = 0
    for i, rec in enumerate(records):
        if agent.features_of_fields(rec.fields).missing_fields:
            hit_details[i] = _compose_detail(rec, None, agent.assess(rec), source_label="本地引擎（数据质量检查）")
            continue
        fp = cache.fingerprint(rec.fields)
        cached = cache.get(rec.txn_id, rec.customer_id, fp, rules_fp)
        if cached is not None:
            model_rows[i] = dict(cached)
            cached_hits += 1
            hit_details[i] = _compose_detail(
                rec, dict(cached), agent.assess(rec, score_override=cached.get("模型风险分")), from_cache=True
            )
        else:
            todo.append((i, rec, fp))
    emit("cache_checked", f"复用缓存 {cached_hits} 笔，待判定 {len(todo)} 笔",
         cached=cached_hits, pending=len(todo))
    if run:
        run.snapshot_batch("runtime", cached=cached_hits, pending=len(todo),
                           stage="local_rules" if engine_mode else "cache_checked")

    # 2) 未命中笔分批调大模型（输入剔除验证列，结果按输入顺序对齐）；
    #    未配置/占位 Key 不发起请求，大模型调用次数按真实请求计
    llm_used = False
    fallback_status = ""
    llm_calls = 0
    llm_rows_by_idx: dict[int, dict[str, Any]] = {}
    fp_by_idx = {i: fp for i, _, fp in todo}
    if todo:
        if engine_mode:
            # 页面选择「默认（原始规则引擎）」：不发起任何大模型请求
            fallback_status = "已选择「默认（原始规则引擎）」：按原始规则集判定，未调用大模型"
        elif llm_cfg.ready:
            pending = [rec for _, rec, _ in todo]
            sanitized = [_strip_result_fields(rec.fields) for rec in pending]
            # 分批并行调用大模型：批次相互独立，并发缩短批量判定的总等待时长；
            # 结果按输入顺序（start 升序）收集，保证逐笔对齐与串行时完全一致
            batch_starts = list(range(0, len(sanitized), LLM_BATCH_SIZE))
            batch_res: dict[int, tuple[list[dict[str, Any]] | None, str]] = {}
            if len(batch_starts) > 1 and getattr(llm_cfg, "llm_batch_workers", 1) > 1:
                from concurrent.futures import ThreadPoolExecutor

                workers = llm_cfg.llm_batch_workers
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = {
                        pool.submit(
                            copy_context().run, llm_assess,
                            sanitized[s : s + LLM_BATCH_SIZE],
                            rules=rules,
                            history=history,
                            model_name=active_model,
                            known_samples=agent.reference_samples.context(sanitized[s : s + LLM_BATCH_SIZE]),
                        ): s
                        for s in batch_starts
                    }
                    for fut in futs:
                        start = futs[fut]
                        batch_res[start] = fut.result()
            else:
                for start in batch_starts:
                    batch_res[start] = llm_assess(
                        sanitized[start : start + LLM_BATCH_SIZE],
                        rules=rules,
                        history=history,
                        model_name=active_model,
                        known_samples=agent.reference_samples.context(sanitized[start : start + LLM_BATCH_SIZE]),
                    )
            llm_calls += len(batch_starts)
            for start in batch_starts:
                llm_rows, status = batch_res[start]
                if llm_rows is not None:
                    llm_used = True
                    for j, row in enumerate(llm_rows):
                        if start + j < len(todo):
                            llm_rows_by_idx[todo[start + j][0]] = row
                else:
                    fallback_status = status  # 该批降级引擎兜底，剩余批次继续尝试大模型
        else:
            fallback_status = (
                f"模型「{llm_cfg.name or '默认'}」未配置可用的 api_key"
                f"（配置：{CONFIG_REL}），降级到本地规则引擎"
            )

    with _state_lock:
        emit("rules_evaluating", "正在执行规则引擎与结果校验")
        if _runtime:
            # 等待模型期间可能发生手动更新，最终决策使用最新已提交规则。
            agent.engine = copy.deepcopy(_get_agent().engine)
            current_meta = sv._read_meta()
            sv._seq = int(current_meta.get("adapt_seq") or 0)
            sv._cool = {str(key): int(value.get("seq") or 0)
                        for key, value in current_meta.get("param_changes", {}).items()}
        # 3) 组装明细 + 反馈入池（仅新判定样本）
        details: list[dict[str, Any]] = []
        feedback_batch: list[tuple[TransactionRecord, Any, dict[str, Any] | None]] = []
        for i, rec in enumerate(records):
            if i in hit_details:
                details.append(hit_details[i])
                continue
            row = llm_rows_by_idx.get(i)
            if row is not None:
                model_rows[i] = row
            engine_res = (agent.assess(rec, score_override=row.get("模型风险分")) if row is not None
                          else agent.assess(rec, generate_score=True))
            if row is not None:
                cache.put(rec.txn_id, rec.customer_id, fp_by_idx[i], dict(row), rules_fp)
                feedback_batch.append((rec, engine_res, row))
                details.append(_compose_detail(rec, row, engine_res))
            else:
                feedback_batch.append((rec, engine_res, None))
                details.append(
                    _compose_detail(
                        rec,
                        None,
                        engine_res,
                        fallback_status=fallback_status,
                        source_label="原始规则引擎" if engine_mode else "",
                    )
                )

        # 4) 判定后规则自适配：以"本批全部新判定样本"为验证集做参数校准
        #    「默认（原始规则引擎）」模式要求按原始规则判定，因此不入池、不自适配
        adapt_records: list[dict[str, Any]] = []
        adapt_batch: dict[str, Any] | None = None
        if feedback_batch and not engine_mode:
            emit("adapting", "正在校验本批参考一致率与基准回归，评估规则自适配")
            new_samples: list[dict[str, Any]] = []
            for rec, engine_res, row in feedback_batch:
                new_samples.append(sv.submit_feedback(rec, engine_res, llm_row=row, model_name=active_model))
            adapt_records = sv.adapt(
                trigger="大模型判定后自适配",
                samples=new_samples,
                meta={
                    "model": llm_cfg.display or active_model,
                    "model_key": active_model,
                    "new": len(feedback_batch),
                    "cached": cached_hits,
                    "total": len(details),
                },
            )
            if adapt_records and adapt_records[0].get("kind") == "batch":
                adapt_batch = adapt_records[0]

        # 未触发自适配时给出明确说明（避免"看不到记录=没执行"的误解）
        adapt_note = ""
        if engine_mode:
            adapt_note = "当前为「默认（原始规则引擎）」模式：不入反馈池、不触发规则自适配"
        elif cached_hits == len(records):
            adapt_note = (
                f"本批 {len(details)} 笔全部命中判定缓存，没有新判定样本，"
                "本次未触发规则自适配（规则参数保持不变）。"
                "如需基于这些已判定样本重新校准，可在「规则管理」页点「用已有反馈样本重新校准」。"
            )
        elif not feedback_batch:
            adapt_note = "本批仅完成数据质量检查，未调用大模型，也未参与规则自适配"

        cfg_meta = json.loads(sv.rules_config_path.read_text(encoding="utf-8")).get("meta", {})
        # 评分及模型参考意见固定；采纳参数后只重跑规则，让返回结果与新配置一致。
        for i, (rec, previous) in enumerate(zip(records, details)):
            previous_rule = {k: previous.get(k) for k in ("模拟风险等级", "规则命中数", "模拟处置建议", "模拟标签", "结论")}
            if adapt_batch and adapt_batch.get("adjustments"):
                row = model_rows.get(i)
                updated = (agent.assess(rec, score_override=row.get("模型风险分")) if row is not None
                           else agent.assess(rec, generate_score=True))
                fresh = _compose_detail(rec, row, updated, from_cache=i in hit_details,
                                        fallback_status=fallback_status, source_label="原始规则引擎" if engine_mode else "")
                details[i] = fresh
            details[i]["调整前规则判定"] = previous_rule
            details[i]["规则集版本"] = cfg_meta.get("rule_set_version", "1.0")
        learning = agent.reference_samples.context([_strip_result_fields(r.fields) for r in records])
        for detail in details:
            detail["样本学习信息"] = {"已知样本总数": learning["已知样本总数"],
                                     "样本库版本": learning["样本库版本"],
                                     "方法": "已知样本参考学习（不修改大模型权重）",
                                     "评分来源": "大模型参考评分" if "大模型" in detail["判定来源"] else "相似已知样本加权参考分",
                                     "自身答案已排除": True}
        if _runtime:
            _get_agent().engine = agent.engine
            if _sv is not None:
                _sv._seq, _sv._cool = sv._seq, dict(sv._cool)
        if run:
            rule_update = adapt_batch if adapt_batch and adapt_batch.get("adjustments") else None
            run.snapshot_batch("runtime", stage="decided", rule_update=rule_update, results=[
                {key: detail.get(key) for key in ("交易ID", "模型风险分", "模拟风险等级", "判定来源", "命中规则清单")}
                for detail in details])
            if rule_update:
                emit("rules_updated", f"规则集已更新 v{rule_update['version_before']} → v{rule_update['version_after']}")
            emit("decided", f"已完成 {len(details)} 笔规则判定；实时上下文保留供检查")
        return {
            "llm_used": llm_used,
            "engine_mode": engine_mode,
            "status": ("大模型判定完成（部分交易使用本地检查或降级）" if llm_used and len(model_rows) < len(records)
                       else "大模型判定成功" if llm_used else "全部复用大模型缓存" if cached_hits == len(records) and records
                       else fallback_status or ("原始规则引擎判定" if engine_mode else "本地规则引擎或数据质量检查")),
            "model": llm_cfg.model,
            "model_name": active_model,
            "model_display": llm_cfg.display,
            "判定笔数": len(details),
            "输入笔数": input_count,
            "重复记录": input_count - len(records),
            "缓存命中数": cached_hits,
            "新判定数": len(records) - cached_hits,
            "大模型调用次数": run.state["model_calls"] if run else llm_calls,
            "上下文管理调用次数": run.state["context_model_calls"] if run else 0,
            "results": details,
            "self_adapt": adapt_records,
            "adapt_batch": adapt_batch,
            "adapt_note": adapt_note,
            "rule_set_version": cfg_meta.get("rule_set_version", "1.0"),
            "rules_log": str(BASE_DIR / "rules.md"),
        }


@app.route("/api/llm_assess", methods=["POST"])
def api_llm_assess():
    """大模型单笔/批量判定。

    请求体（三选一）：
    - {"fields": {...}}            单笔手工输入（一个用户/交易的信息）
    - {"records": [{...}, ...]}    批量手工输入（多个用户/交易的信息）
    - {"txn_ids": ["TXN..."]}      从样本数据按交易ID批量取

    每个用户输出五列（模型风险分/模拟风险等级/规则命中数/模拟处置建议/模拟标签）
    与三类结论（电诈风险/正常/人工复核）；判定后触发规则自适配并返回白盒记录。
    """
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "请求体必须为JSON对象"}), 400
    fields_list: list[dict[str, Any]] = []
    if "txn_ids" in body and isinstance(body["txn_ids"], list):
        for tid in body["txn_ids"]:
            rec = _find_transaction(str(tid))
            if rec is None:
                return jsonify({"error": f"未找到交易 {tid}"}), 404
            fields_list.append(dict(rec.fields))
    elif "records" in body and isinstance(body["records"], list) and body["records"]:
        fields_list = [dict(r) for r in body["records"] if isinstance(r, dict) and r]
    elif "fields" in body and isinstance(body["fields"], dict) and body["fields"]:
        fields_list = [dict(body["fields"])]
    else:
        return (
            jsonify({"error": "请求体需包含 fields（单笔）或 records（批量）或 txn_ids（样本）"}),
            400,
        )
    if not fields_list:
        return jsonify({"error": "未解析到任何用户/交易输入"}), 400

    return jsonify(run_llm_assess(fields_list, model_name=body.get("model")))


@app.route("/api/llm_models", methods=["GET", "POST"])
def api_llm_models():
    """模型列表 / 切换当前模型。

    - GET ：返回配置文件（config/llm_config.json）中配置的全部模型、默认模型、
            当前生效模型与配置文件路径，供页面「模型选择」下拉使用；
    - POST：{"model": "deepseek-chat"} 切换当前生效模型（对后续所有判定生效）。

    页面不再提供 Base URL / API Key 输入，模型与密钥统一由工程配置文件维护。
    """
    if request.method == "POST":
        reload_llm_config()  # 切换前先重读配置，避免刚改过的配置文件读到旧内容
        body = request.get_json(force=True, silent=True) or {}
        name = str(body.get("model", "")).strip()
        models = list_llm_models()
        names = {m["name"] for m in models}
        if not name:
            return jsonify({"error": "请求缺少 model 参数"}), 400
        if name != ENGINE_MODEL and name not in names:
            info = config_info()
            detail = f"；配置文件解析失败：{info['error']}" if info.get("error") else ""
            avail = "、".join(sorted(names)) or "（无）"
            return jsonify({"error": f"模型「{name}」不在配置文件中，可选模型：{avail}、{ENGINE_LABEL}{detail}"}), 404
        active = set_active_model(name)  # 写回配置文件的 active_model，重启后仍生效
        if active == ENGINE_MODEL:
            return jsonify(
                {
                    "ok": True,
                    "active": active,
                    "ready": True,
                    "engine": True,
                    "message": f"已保存模型配置：{ENGINE_LABEL}；后续判定与批量判定均按原始规则集执行，不调用大模型",
                }
            )
        display = next((m["label"] or m["name"] for m in models if m["name"] == active), active)
        ready = next((m["ready"] for m in models if m["name"] == active), False)
        tail = "" if ready else "；该模型未配置 api_key，判定会自动降级本地规则引擎"
        return jsonify(
            {
                "ok": True,
                "active": active,
                "ready": ready,
                "engine": False,
                "message": f"已保存模型配置：{display}（对后续判定与批量判定立即生效，重启后仍是该模型）{tail}",
            }
        )

    reload_llm_config()  # 配置文件可能被手工修改，每次读取都重新加载
    models = list_llm_models()
    info = config_info()
    active = get_active_model()
    return jsonify(
        {
            "config_path": info["path"],
            "config_exists": info["exists"],
            "config_source": info["source"],
            "config_error": info["error"],
            "config_legacy_path": info["legacy_path"],
            "default": resolve_model_name(None),
            "active": active,
            "engine_mode": is_engine_model(active),
            # 下拉第一项：默认（原始规则引擎），选中后不调用大模型
            "engine_option": {"name": ENGINE_MODEL, "label": ENGINE_LABEL},
            "models": models,
        }
    )


@app.route("/api/rules_log")
def api_rules_log():
    """规则白盒变更记录（rules.md）全文：可见哪条规则、哪个参数、依据哪些数据被更新。"""
    log_path = _sv.log.log_path if _sv is not None else BASE_DIR / "rules.md"
    if not log_path.exists():
        return jsonify({"text": "（rules.md 尚未生成，执行一次判定后自动创建）"})
    return jsonify({"text": log_path.read_text(encoding="utf-8")})


@app.route("/api/adapt_log")
def api_adapt_log():
    """最近若干次"批次级自适配"记录（从 SQLite rules_log 表读，最新在前）。

    返回每条批次的结构化数据：分析样本数、一致/漏报/误报、优化前后一致率、
    参数调整明细与规则集版本变化，供规则管理页展示。
    """
    limit = request.args.get("limit", default=10, type=int)
    limit = max(1, min(limit, 50))
    from agent.self_verify import RulesLog

    log = _sv.log if _sv is not None else RulesLog(BASE_DIR)
    try:
        entries = log.recent_batches(limit)
    finally:
        if _sv is None:
            log.close()
    return jsonify(
        {
            "total": len(entries),
            "entries": entries,
            "rules_log": str(BASE_DIR / "rules.md"),
        }
    )


@app.route("/api/adapt_rerun", methods=["POST"])
def api_adapt_rerun():
    """用反馈池中已有的样本重新做一次批次校准（不调用大模型）。

    适用场景：之前的批量判定已完成、样本已在反馈池里，但当时没留下自适配记录
    （或想换一批样本量重新校准）。请求体可选 {"limit": 300}，默认取最近 100 条。
    """
    body = request.get_json(force=True, silent=True) or {}
    try:
        limit = int(body.get("limit") or 100)
    except (TypeError, ValueError):
        limit = 100
    limit = max(3, min(limit, 500))

    sv = _sv if _sv is not None else SelfVerifyEngine(_get_agent(), BASE_DIR, DEFAULT_CONFIG)
    samples = sv.pool.recent(limit=limit)
    if not samples:
        return jsonify({"error": "反馈池为空：请先执行一次大模型判定，再重新校准"}), 400

    entries = sv.adapt(
        trigger="手动重新校准（已有反馈样本）",
        samples=samples,
        meta={
            "model": get_active_model(),
            "model_key": get_active_model(),
            "new": len(samples),
            "cached": 0,
            "total": len(samples),
        },
    )
    batch = entries[0] if entries and entries[0].get("kind") == "batch" else None
    try:
        meta = json.loads(_rule_config_path().read_text(encoding="utf-8")).get("meta", {})
    except (OSError, json.JSONDecodeError):
        meta = {}
    return jsonify(
        {
            "ok": True,
            "adapt_batch": batch,
            "self_adapt": entries,
            "rule_set_version": meta.get("rule_set_version", "1.0"),
            "rules_log": str(BASE_DIR / "rules.md"),
            "message": (
                f"已用最近 {len(samples)} 条反馈样本重新校准："
                + (batch.get("status") if batch else "无结果")
            ),
        }
    )


# ---------------- 规则管理 ----------------
@app.route("/api/rules")
def api_rules():
    """规则列表：P0/P1/P2/P3 规则、参数、启停状态与说明（引擎当前生效值）。"""
    rules = _get_agent().engine.list_rules()
    items = [
        {
            "rule_id": r.rule_id,
            "priority": r.priority,
            "name": r.name,
            "rule_type": r.rule_type,
            "enabled": r.enabled,
            "effective": bool(r.enabled),  # 是否参与当前判定
            "params": r.params,
            "description": r.description,
        }
        for r in rules
    ]
    return jsonify(items)


@app.route("/api/rules_meta")
def api_rules_meta():
    """当前生效规则汇总：条数、启用/停用、规则集版本与最近更新时间。"""
    rules = _get_agent().engine.list_rules()
    try:
        meta = json.loads(_rule_config_path().read_text(encoding="utf-8")).get("meta", {})
    except (OSError, json.JSONDecodeError):
        meta = {}
    by_priority: dict[str, int] = {}
    for r in rules:
        by_priority[r.priority] = by_priority.get(r.priority, 0) + 1
    enabled = sum(1 for r in rules if r.enabled)
    return jsonify(
        {
            "total": len(rules),
            "enabled": enabled,
            "disabled": len(rules) - enabled,
            "by_priority": by_priority,
            "version": meta.get("rule_set_version", "1.0"),
            "updated_at": meta.get("updated_at", ""),
            "config_path": str(_rule_config_path()),
            "app_version": APP_VERSION,
        }
    )


@app.route("/api/health")
def api_health():
    """服务健康检查：版本号 + 当前模型，便于确认浏览器连的是不是最新进程。"""
    active = get_active_model()
    return jsonify(
        {
            "ok": True,
            "app_version": APP_VERSION,
            "active_model": active,
            "engine_mode": is_engine_model(active),
            "model_count": len(list_llm_models()),
        }
    )


@app.route("/api/rules/update", methods=["POST"])
def api_rule_update():
    """更新规则：参数、名称、启停状态（判断过程中可调用，后续判定立即生效）。

    请求体: {"rule_id": "P2_NIGHT", "params": {"night_30d": 15}, "name": "...", "enabled": true}
    """
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "请求体必须为JSON对象"}), 400
    changes = body.get("changes", [body])
    if not isinstance(changes, list):
        return jsonify({"error": "changes 必须为数组"}), 400
    agent = _get_agent()
    try:
        proposed = validate_rule_changes(agent.engine, changes)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    config_path = _sv.rules_config_path if _sv is not None else DEFAULT_CONFIG
    config = json.loads(config_path.read_text(encoding="utf-8"))
    from agent.self_verify import _bump_version
    before = str(config.get("meta", {}).get("rule_set_version", "1.0"))
    version = _bump_version(before)
    config.setdefault("meta", {}).update({"rule_set_version": version,
        "updated_at": datetime.now().isoformat(timespec="seconds"), "last_manual_update": datetime.now().isoformat(timespec="seconds")})
    config["rules"] = proposed.to_config_dict()["rules"]
    try:
        persist_config(config_path, config)
    except OSError:
        return jsonify({"error": "规则保存失败，原规则保持生效，请重试"}), 500
    for rule in proposed.list_rules():
        rule.version = version
    agent.engine = proposed
    if _sv is not None:
        _sv.log.append_update({"trigger": "手动保存规则", "rule_id": ",".join(c["rule_id"] for c in changes),
            "param": "规则配置", "old_value": before, "new_value": version, "direction": "手动更新",
            "reason": "通过参数校验并原子保存，旧版本已归档", "changes": changes})
    return jsonify({"ok": True, "version": version, "message": f"已保存 {len(changes)} 条规则，版本 v{version}，重启后保留"})


# ---------------- 模型评估 ----------------
def _evaluation_reference(fields: dict[str, Any], key: str) -> str | int | None:
    value = fields.get(key)
    if value is None or isinstance(value, bool):
        return None
    if key == "规则命中数":
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return int(number) if math.isfinite(number) and number >= 0 and number.is_integer() else None
    text = str(value).strip()
    if not text or (key == "模拟风险等级" and text not in {"高", "中", "低"}):
        return None
    return text


def _evaluation_metrics(
    pairs: list[tuple[AssessmentResult, dict[str, Any]]], scope: str
) -> list[dict[str, Any]]:
    metrics = []
    for name, attr, key in (
        ("风险等级", "risk_level", "模拟风险等级"),
        ("处置建议", "disposal_suggestion", "模拟处置建议"),
        ("输出标签", "simulated_label", "模拟标签"),
        ("命中规则数", "hit_rule_count", "规则命中数"),
    ):
        actual, expected = [], []
        for result, fields in pairs:
            reference = _evaluation_reference(fields, key)
            if reference is not None:
                actual.append(getattr(result, attr))
                expected.append(reference)
        metric = _acc_dict(actual, expected, f"{name}({scope})")
        metric["待补参考值"] = len(pairs) - len(actual)
        # 没有可对照值时不能显示为0%准确/一致。
        if not actual:
            metric["一致率"] = None
        metrics.append(metric)
    return metrics


def _evaluation_distribution(results: list[AssessmentResult]) -> dict[str, int]:
    levels = {level: 0 for level in ("低", "中", "高", "数据不完整")}
    levels.update(Counter(result.risk_level for result in results))
    return levels


@app.route("/api/evaluate")
def api_evaluate():
    """只读本地评估：原始基准回测和上传文件参考标签对照分别计算。"""
    agent = _get_agent()
    results = agent.assess_batch(_records)
    baseline_pairs = [
        (result, record.fields) for result, record in zip(results, _records, strict=True)
        if _evaluation_reference(record.fields, "模拟风险等级") is not None
    ]
    baseline_metrics = _evaluation_metrics(baseline_pairs, "已知样本") if baseline_pairs else []
    unselected = [r for r in results if r.source_label == "未选择类别(标红)"]
    uploaded_fields = _get_import_store().load_fields()
    uploaded_results = agent.assess_batch([_build_record(fields) for fields in uploaded_fields.values()])
    uploaded_pairs = [
        (result, fields) for result, fields in zip(uploaded_results, uploaded_fields.values(), strict=True)
        if _evaluation_reference(fields, "模拟风险等级") is not None
    ]
    unlabeled = [
        result for result, fields in zip(uploaded_results, uploaded_fields.values(), strict=True)
        if _evaluation_reference(fields, "模拟风险等级") is None
    ]
    total = len({r.txn_id for r in _records} | uploaded_fields.keys())
    return jsonify({
        "评估依据": "当前本地规则和相似样本参考评分，与原文件参考值对照",
        "评估方式": "local_rules_reference",
        "计算时间": datetime.now(timezone.utc).isoformat(),
        "样本构成": {
            "监测交易总数": total,
            "基准评估样本数": len(baseline_pairs),
            "上传交易数": len(uploaded_results),
            "上传有参考标签": len(uploaded_pairs),
            "上传未标注": len(unlabeled),
            # 兼容原报告调用方：以下字段始终保持原始基准口径。
            "总样本": len(results),
            "手动输入": len(baseline_pairs),
            "已知样本": len(baseline_pairs),
            "标红未选择类别": len(unselected),
        },
        "指标": baseline_metrics,
        "基准评估": {
            "样本数": len(baseline_pairs),
            "指标": baseline_metrics,
            "未标注数": len(unselected),
            "未标注风险等级分布": _evaluation_distribution(unselected),
        },
        "上传评估": {
            "交易数": len(uploaded_results),
            "有参考标签": len(uploaded_pairs),
            "未标注": len(unlabeled),
            "标签来源": "上传文件原始参考列，未经人工核验；模型预测不自动作为参考标签",
            "指标": _evaluation_metrics(uploaded_pairs, "上传文件参考") if uploaded_pairs else [],
            "风险等级分布": _evaluation_distribution(uploaded_results),
            "未标注风险等级分布": _evaluation_distribution(unlabeled),
        },
    })


def main() -> int:
    parser = argparse.ArgumentParser(description="信用卡欺诈监测 Agent 本地 Web 应用")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    parser.add_argument("--data", default=str(DEFAULT_DATA), help="样本 Excel 路径")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="规则配置 JSON 路径")
    args = parser.parse_args()

    init_agent(args.data, args.config)
    summary = summarize(_records)
    print("=" * 60)
    print(f"信用卡欺诈监测 Agent - 本地 Web 应用（版本 {APP_VERSION}）")
    print("=" * 60)
    print(f"样本: {args.data}")
    print(f"规则: {args.config}")
    print(f"模型配置: {BASE_DIR / CONFIG_REL}")
    print(
        f"样本构成: 共 {summary['total']} 笔 | "
        f"标红未选择类别 {summary['unselected']} 笔 | 手动输入 {summary['manual']} 笔"
    )
    print(f"访问地址: http://{args.host}:{args.port}")
    print("按 Ctrl+C 停止服务")
    app.config["ISOLATE_RUNTIME"] = True
    app.run(host=args.host, port=args.port, debug=False, threaded=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
