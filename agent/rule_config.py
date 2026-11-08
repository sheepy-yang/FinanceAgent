"""规则更新的类型约束、原子写入和可恢复版本快照。"""
from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def atomic_json_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".rules-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def persist_config(path: Path, config: dict[str, Any]) -> None:
    """先保留旧版本；目标替换失败时原配置仍完整。"""
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
        version = str(previous.get("meta", {}).get("rule_set_version", "unknown"))
        version = "".join(c for c in version if c.isalnum() or c in ".-_")
        backup = path.parent / ".history" / f"rules-{version}-{time.time_ns()}.json"
        atomic_json_write(backup, previous)
    atomic_json_write(path, config)


def validate_rule_changes(engine, changes: list[dict[str, Any]]):
    proposed = copy.deepcopy(engine)
    if not changes:
        raise ValueError("没有需要保存的规则修改")
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("每条规则修改必须为对象")
        rule = proposed.get_rule(str(change.get("rule_id", "")))
        if rule is None:
            raise ValueError("规则不存在")
        if "enabled" in change:
            if not isinstance(change["enabled"], bool):
                raise ValueError("enabled 必须为布尔值")
            rule.enabled = change["enabled"]
        if "name" in change:
            if not isinstance(change["name"], str) or not change["name"].strip():
                raise ValueError("规则名称不能为空")
            rule.name = change["name"].strip()
        params = change.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("params 必须为对象")
        for key, value in params.items():
            if key not in rule.params:
                raise ValueError(f"未知参数：{key}")
            original = rule.params[key]
            if isinstance(original, bool):
                valid = isinstance(value, bool)
            elif isinstance(original, (int, float)):
                valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
                if isinstance(original, int) and not isinstance(original, bool):
                    valid = valid and float(value).is_integer()
                if key.startswith("score_"):
                    valid = valid and value <= 1
                if key == "min_abnormal_count":
                    valid = valid and 1 <= value <= 3
            elif isinstance(original, list):
                valid = isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
            else:
                valid = isinstance(value, str) and bool(value.strip())
            if not valid:
                raise ValueError(f"{rule.rule_id}.{key} 的类型或取值范围无效")
            rule.params[key] = value
        for low, high in (("in_out_ratio_min", "in_out_ratio_max"), ("score_low", "score_high")):
            if low in rule.params and high in rule.params and rule.params[low] >= rule.params[high]:
                raise ValueError(f"{rule.rule_id} 的下限必须小于上限")
    return proposed
