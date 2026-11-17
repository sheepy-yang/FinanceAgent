"""CLM adapter: protected task + model-editable reference context file.

Uses upstream's render_editable/parse_back and fit gate. In this risk application,
the edit action selects existing reference cases rather than rewriting their
scores/labels. Only that selection is model controlled; immutable source data is
rendered back into LIVE_CTX_MAIN.txt before the next inference call.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import tempfile
from pathlib import Path
from typing import Any, Callable

from .live_context import CURRENT_RUN, RUNTIME_DIR
from .vendor.clm.context_string import parse_back, render_editable
from .vendor.clm.edit_gate import may_grow

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "context_config.json"
DEFAULTS = {"enabled": True, "budget_tokens": 24000, "reserve_tokens": 2048, "compact_ratio": .75}


def load_config():
    config = {**DEFAULTS, **json.loads(CONFIG_PATH.read_text(encoding="utf-8"))}
    if not isinstance(config["enabled"], bool):
        raise ValueError("context enabled必须为布尔值")
    for key in ("budget_tokens", "reserve_tokens"):
        value = config[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"context {key}必须为非负整数")
    if not 0 < config["reserve_tokens"] < config["budget_tokens"]:
        raise ValueError("context reserve_tokens必须小于budget_tokens且大于0")
    ratio = config["compact_ratio"]
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not .1 <= ratio <= 1:
        raise ValueError("context compact_ratio必须在0.1至1之间")
    return config


def estimate_tokens(messages):
    # Approximation, not model-provider token usage. UI explicitly labels it.
    total = 0
    for message in messages:
        text = message.get("content", "")
        cjk = sum(ord(ch) > 127 for ch in text)
        total += cjk + math.ceil((len(text) - cjk) / 3) + 8
    return total + 3


def policy_fingerprint(rules_fp: str, mode: str = "auto"):
    try:
        config = load_config()
    except (ValueError, TypeError, OSError):
        config = {"invalid": True}
    policy = {"adapter": "clm-selection-v1", "config": config, "mode": mode}
    return hashlib.sha256((rules_fp + json.dumps(policy, sort_keys=True)).encode()).hexdigest()


def _reference_messages(protected, references):
    text = "## Live Context · 已知样本参考材料\n" + json.dumps(references, ensure_ascii=False, indent=2)
    return [*copy.deepcopy(protected), {"role": "user", "content": text}]


def select_references(references: dict[str, Any], edits: Any):
    """Validate one selection per query, preserving every selected source verbatim."""
    if not isinstance(edits, list):
        raise ValueError("上下文编辑必须包含逐笔选择列表")
    examples = references.get("逐笔参考", [])
    if len(edits) != len(examples):
        raise ValueError("上下文编辑遗漏了待判定交易")
    selections = {}
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("keep_case_ids"), list):
            raise ValueError("上下文编辑格式错误")
        query = edit.get("query_id")
        if not isinstance(query, str) or query in selections:
            raise ValueError("上下文编辑含重复或无效交易ID")
        ids = edit["keep_case_ids"]
        if not all(isinstance(value, str) for value in ids) or len(ids) != len(set(ids)):
            raise ValueError("上下文编辑含重复或无效参考ID")
        selections[query] = ids
    result = copy.deepcopy(references)
    for example in result.get("逐笔参考", []):
        query = str(example["待判定交易ID"])
        allowed = {str(case["参考交易ID"]) for case in example["相似已知案例"]}
        ids = selections.pop(query, None)
        if ids is None or not set(ids) <= allowed or (allowed and not ids):
            raise ValueError("上下文编辑引用未知案例或清空了交易参考依据")
        example["相似已知案例"] = [case for case in example["相似已知案例"]
                                     if str(case["参考交易ID"]) in ids]
    if selections:
        raise ValueError("上下文编辑引用未知交易")
    return result


def prepare_context(protected: list[dict[str, str]], references: dict[str, Any],
                    call_model: Callable, *, config: dict | None = None):
    """Return (actual inference messages | None, management call count, batch ID).

    If an edit fails while the original fits, keep the original. If no valid
    context fits, return None so the caller can fall back to the local engine.
    """
    config = config or load_config()
    run = CURRENT_RUN.get()
    mode = run.mode if run else "auto"
    messages = _reference_messages(protected, references)
    batch = "batch-" + hashlib.sha256(json.dumps(protected, ensure_ascii=False).encode()).hexdigest()[:12]
    tokens = estimate_tokens(messages)
    limit = config["budget_tokens"] - config["reserve_tokens"]
    root = run.path if run else RUNTIME_DIR
    root.mkdir(parents=True, exist_ok=True)
    # A separate file per batch; concurrent batches never overwrite each other.
    temporary = None
    if run:
        path = root / batch / "LIVE_CTX_MAIN.txt"
    else:
        temporary = tempfile.TemporaryDirectory(dir=root)
        path = Path(temporary.name) / "LIVE_CTX_MAIN.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_editable(messages, protect=2), encoding="utf-8")

    def publish(stage, message, **extra):
        if run:
            run.snapshot_batch(batch, stage=stage, messages=messages,
                               editable_context=path.read_text(encoding="utf-8"),
                               mirror_file=f"{batch}/LIVE_CTX_MAIN.txt", tokens=estimate_tokens(messages),
                               initial_tokens=tokens, budget=config["budget_tokens"], limit=limit,
                               token_method="estimated", protected_count=2, **extra)
            run.publish(stage, message, batch=batch)

    calls = 0
    try:
        publish("context_loaded", "已建立上下文文件，固定任务与规则，装入已知样本参考")
        needs_edit = config["enabled"] and mode != "observe" and (
            mode == "always" or tokens >= limit * config["compact_ratio"])
        if needs_edit and references.get("逐笔参考"):
            instruction = (
                "你在管理LIVE_CTX_MAIN.txt。只保留与各笔待判定交易最相关且足够支撑评分的已知案例，"
                "优先删除重复案例。不能改写输入、规则、案例分数或标签。每笔至少保留一个现有案例。"
                "只输出JSON对象：{\"selections\":[{\"query_id\":\"待判定交易ID\","
                "\"keep_case_ids\":[\"参考交易ID\"]}]}。所有ID必须来自当前参考材料。"
                f"当前估算{tokens} tokens，编辑后的评分上下文应低于{int(limit * config['compact_ratio'])} tokens。"
            )
            management_messages = [
                {"role": "system", "content": instruction},
                {"role": "user", "content": json.dumps({"task": protected[1]["content"],
                                                            "live_context": render_editable(messages)}, ensure_ascii=False)},
            ]
            if estimate_tokens(management_messages) > limit:
                publish("edit_skipped", "编辑请求本身超过预算，保留原始上下文并检查是否可评分")
            else:
                publish("compacting", "模型正在选择应保留的参考案例", management_messages=management_messages)
                calls += 1
                if run:
                    run.count_call(management=True)
                reply = call_model(management_messages)
                try:
                    if reply is None:
                        raise ValueError("上下文管理模型未返回结果")
                    selected = select_references(references, json.loads(reply)["selections"])
                    proposed = _reference_messages(protected, selected)
                    edited = render_editable(proposed, protect=2)
                    candidate = parse_back(edited, protected=protected)
                    after = estimate_tokens(candidate)
                    if not may_grow(allow_growth=True, limit=limit, after=after) or after > tokens:
                        raise ValueError("编辑未通过预算检查，或导致上下文增长")
                    before = path.read_text(encoding="utf-8")
                    path.write_text(edited, encoding="utf-8")
                    # Read back the actual mirror using upstream's role-safe parser.
                    messages = parse_back(path.read_text(encoding="utf-8"), protected=protected)
                    publish("context_edited", "已采纳模型的参考案例选择并读回上下文文件",
                            previous_context=before, edit_applied=True, saved_tokens=tokens-after)
                except (ValueError, TypeError, KeyError) as exc:
                    publish("edit_rejected", "上下文编辑失败，保留原始参考材料", edit_error=str(exc))
        if estimate_tokens(messages) > limit:
            publish("budget_exceeded", "上下文超过预算，本批改用本地规则引擎，完整交易输入未被截断")
            return None, calls, batch
        publish("context_ready", "评分上下文已就绪；下一次模型调用使用此处展示的完整消息")
        return messages, calls, batch
    finally:
        if temporary:
            temporary.cleanup()
