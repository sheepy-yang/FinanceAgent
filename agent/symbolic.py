"""Evaluate local symbolic-regression artifacts and versioned review conditions."""
from __future__ import annotations

import hashlib
import json
import math
import operator
from datetime import datetime
from functools import lru_cache

from .input_contract import blank, boolean_value, normalize_fields

LEVELS = ("低", "中", "高")
LABELS = dict(zip(LEVELS, (0.0, 0.5, 1.0)))
BINARY = {"add": operator.add, "sub": operator.sub, "mul": operator.mul, "div": operator.truediv,
          "min": min, "max": max, "gt": operator.gt, "and": min, "or": max}
UNARY = {"abs": abs, "square": lambda x: x * x, "sqrt": math.sqrt,
         "log": math.log1p, "sin": math.sin, "cos": math.cos}
SYMBOLS = {"add": "+", "sub": "−", "mul": "×", "div": "÷", "gt": ">", "and": "且", "or": "或"}


def sigmoid(value):
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    positive = math.exp(value)
    return positive / (1 + positive)


def operands(tree):
    if tree[0] == "field":
        return {tree[1]}
    return set().union(*(operands(child) for child in tree[1:] if isinstance(child, (list, tuple))))


def expression(tree):
    kind, *args = tree
    if kind == "const":
        return f"{args[0]:.6g}"
    if kind == "field":
        field, mode, *params = args
        if mode == "category":
            return f"[{field}={params[0]}]"
        if mode in {"hour", "weekday"}:
            return {"hour": "交易小时", "weekday": "星期（周一为 0）"}[mode]
        if mode == "scaled":
            center, scale = params
            return f"(({field} − {center:.6g}) ÷ {scale:.6g})"
        return field
    terms = [expression(child) for child in args]
    if kind in SYMBOLS:
        return f"({terms[0]} {SYMBOLS[kind]} {terms[1]})"
    name = {"square": "平方", "log": "log1p"}.get(kind, kind)
    return f"{name}({', '.join(terms)})"


def input_value(tree, fields):
    _, field, mode, *params = tree
    value = fields.get(field)
    try:
        if blank(value):
            raise ValueError
        if mode == "boolean":
            flag = boolean_value(value)
            if flag is None:
                raise ValueError
            return float(flag)
        if mode == "category":
            return float(str(value) == params[0])
        if mode == "hour":
            stamp = datetime.fromisoformat(str(value))
            return stamp.hour + stamp.minute / 60 + stamp.second / 3600
        if mode == "weekday":
            return float(datetime.fromisoformat(str(value)).weekday())
        if isinstance(value, bool):
            raise ValueError
        result = float(value)
        if not math.isfinite(result):
            raise ValueError
        if mode == "scaled":
            center, scale = params
            return (result - center) / scale
        return result
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{field}缺失或无效") from exc


def operate(op, *values):
    if op == "div" and abs(values[1]) <= 1e-12:
        raise ValueError("比值的分母为零")
    if op == "log" and values[0] <= -1 or op == "sqrt" and values[0] < 0:
        raise ValueError("输入超出表达式定义域")
    result = (BINARY if len(values) == 2 else UNARY)[op](*values)
    if not math.isfinite(result):
        raise ValueError("表达式结果超出有效范围")
    return float(result)


def evaluate(tree, fields):
    kind, *args = tree
    if kind == "const":
        return args[0]
    if kind == "field":
        return input_value(tree, fields)
    return operate(kind, *(evaluate(child, fields) for child in args))


def check_tree(tree, depth=0):
    if not isinstance(tree, list) or not tree or depth > 6:
        raise ValueError("表达式结构无效")
    kind, *args = tree
    if kind == "const" and len(args) == 1 and finite(args[0]):
        return
    if kind == "field" and len(args) >= 2 and isinstance(args[0], str):
        mode, *params = args[1:]
        if mode in {"number", "boolean", "hour", "weekday"} and not params:
            return
        if mode == "category" and len(params) == 1 and isinstance(params[0], str):
            return
        if mode == "scaled" and len(params) == 2 and all(map(finite, params)) and params[1] > 0:
            return
    if kind in BINARY and len(args) == 2 or kind in UNARY and len(args) == 1:
        for child in args:
            check_tree(child, depth + 1)
        return
    raise ValueError("表达式包含不支持的运算")


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def digest(value):
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_report(root, pointer="current"):
    directory = root / "output" / "sr"
    try:
        version = json.loads((directory / f"{pointer}.json").read_text(encoding="utf-8"))["version"]
        if not isinstance(version, str) or not version.isascii() or not version.replace("-", "").isalnum():
            return None
        path = directory / version / "report.json"
        return _read_report(path, path.stat().st_mtime_ns)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


@lru_cache(maxsize=8)
def _read_report(path, modified):
    report = json.loads(path.read_text(encoding="utf-8"))
    formula = report["formula"]
    low, high = formula["thresholds"]
    if report["version"] != path.parent.name or not (0 <= low < high <= 1) or not finite(formula["intercept"]):
        raise ValueError("公式版本或参数无效")
    for term in formula["terms"]:
        check_tree(term["tree"])
        if not all(finite(term[key]) for key in ("coefficient", "center", "scale")) or term["scale"] <= 0:
            raise ValueError("公式项参数无效")
    return report


def term_value(term, fields):
    return (evaluate(term["tree"], fields) - term["center"]) / term["scale"]


def explain(report, raw_fields, grade, *, unavailable=None):
    if unavailable:
        return {"status": "unavailable", "reason": unavailable}
    if not report:
        return {"status": "unavailable", "reason": "暂无可用的 SR 公式"}
    formula = report["formula"]
    fields = normalize_fields(raw_fields)
    try:
        contributions = [term["coefficient"] * term_value(term, fields) for term in formula["terms"]]
        z = math.fsum([formula["intercept"], *contributions])
        if not math.isfinite(z):
            raise ValueError("公式结果超出有效范围")
    except (ValueError, ArithmeticError) as error:
        return {"status": "unavailable", "reason": str(error)}
    score = sigmoid(z)
    impacts = []
    for item in report["importance"]:
        removed = math.fsum(contributions[index] for index in item["removed"])
        reduced = sigmoid(z - removed)
        impacts.append({"id": item["id"], "kind": item["kind"], "name": item["name"], "fields": item["fields"],
                        "inputs": {name: fields.get(name) for name in item["fields"]},
                        "term_indices": item["removed"],
                        "without": reduced, "delta": score - reduced,
                        "evidence": item["test"]})
    low, high = formula["thresholds"]
    cohort = report["cohort"]
    return {"status": "ready", "version": report["version"], "target": cohort.get("target", "agent_grade"),
            "source": cohort.get("source"), "label": cohort.get("label"),
            "model": cohort.get("model"), "rules": cohort.get("rules"), "agent_grade": grade, "score": score,
            "estimated_grade": LEVELS[int(score >= low) + int(score >= high)],
            "impacts": sorted(impacts, key=lambda item: -abs(item["delta"]))}


def summarize(rows, report):
    ready = [row for row in rows if row["sr_analysis"]["status"] == "ready"]
    items = []
    for index, spec in enumerate(report["importance"] if report else ()):
        pairs = [(row["交易ID"], impact["delta"]) for row in ready
                 for impact in row["sr_analysis"]["impacts"] if impact["id"] == spec["id"]]
        if not pairs:
            break
        pairs.sort(key=lambda pair: -abs(pair[1]))
        up = sum(delta > 1e-6 for _, delta in pairs)
        down = sum(delta < -1e-6 for _, delta in pairs)
        items.append({"id": spec["id"], "kind": spec["kind"], "name": spec["name"], "fields": spec["fields"], "rank": index,
                      "average": sum(abs(delta) for _, delta in pairs) / len(pairs),
                      "up": up, "down": down, "examples": pairs[:3], "evidence": spec["test"]})
    return {"total": len(rows), "scored": len(ready),
            "items": sorted(items, key=lambda item: (-item["average"], item["rank"]))}


def review_condition(policy, fields, grade):
    if not policy or grade != "低":
        return False
    try:
        value = evaluate(policy["tree"], fields)
    except (ValueError, ArithmeticError):
        return False
    return policy["direction"] * value >= policy["threshold"]


def active_review(root, rules_path, model):
    report = load_report(root, "active")
    if not report or model != report["cohort"].get("model") or not report["replay"]["passed"]:
        return None
    replay = report["replay"]
    try:
        rules = json.loads(rules_path.read_text(encoding="utf-8"))
        if digest(rules) != replay["rules_digest"]:
            return None
        policy = replay["comparison"]["sr"]["policy"]
        check_tree(policy["tree"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return {"version": report["version"], "rules": replay["rules"], "policy": policy}
