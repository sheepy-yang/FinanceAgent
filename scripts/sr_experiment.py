"""Run symbolic regression and paired rule replay on local Fagent data."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from itertools import combinations, product
import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import NamedTuple

import numpy as np
from scipy.optimize import least_squares
from scipy.special import expit
from scipy.stats import binomtest
from sklearn.metrics import average_precision_score, f1_score
from sklearn.model_selection import StratifiedGroupKFold, StratifiedShuffleSplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import symbolic as sr
from agent.agent import FraudAgent
from agent.data_loader import RISK_LEVEL_COL, TransactionRecord, load_transactions
from agent.features import FeatureSnapshot
from agent.input_contract import BOOLEANS, INTEGERS, NUMBERS, normalize_fields
from agent.known_samples import DEFAULT_SOURCE, signature
from agent.rule_config import atomic_json_write
from agent.self_verify import AssessCache
from scripts.generate_synthetic_data import generate

DATABASE = ROOT / "data" / "fraud_agent.db"
EXTENDED = DEFAULT_SOURCE.with_stem(DEFAULT_SOURCE.stem + "_虚拟扩展")
RULES = ROOT / "config" / "rules_config.json"
MAX_FORMULA_TERMS = 16
FORMULA_SPLIT_SIZES = (732, 200, 100)
DATASET_SPLIT_SIZES = (272, 50, 50)
EXCLUDED = {"交易ID", "客户ID", "客户分群", "商户名称", "模型风险分", "规则命中数",
            "模拟风险等级", "模拟处置建议", "模拟标签", "结论", "依据", "判定来源", "参考风险等级",
            "参考结论", "风险等级", "输出标签", "规则集版本"}


class Case(NamedTuple):
    fields: dict
    grade: str
    txn: str
    customer: str


def history(connection, model, rules):
    uploads = dict(connection.execute("SELECT txn_id, fields_json FROM imported_transactions"))
    cases = {}
    for (payload,) in connection.execute("SELECT sample_json FROM feedback ORDER BY id"):
        row = json.loads(payload)
        txn = row.get("交易ID")
        grade = row.get("模拟风险等级")
        if txn not in uploads or row.get("reference_model") != model or row.get("规则集版本") != rules:
            continue
        if grade in sr.LABELS and isinstance(row.get("fields"), dict):
            fields = normalize_fields(row["fields"])
            if AssessCache.fingerprint(fields) == AssessCache.fingerprint(normalize_fields(json.loads(uploads[txn]))):
                cases[txn] = Case(fields, grade, txn, str(fields.get("客户ID") or ""))
    return list(cases.values())


def labeled_cases(book):
    cases = {}
    for record in load_transactions(book):
        if record.simulated_risk_level not in sr.LABELS:
            continue
        case = Case(normalize_fields(record.fields), record.simulated_risk_level,
                    record.txn_id, record.customer_id)
        if case.txn in cases and cases[case.txn] != case:
            raise ValueError(f"交易 {case.txn} 有相互冲突的数据或参考等级")
        cases[case.txn] = case
    if {case.grade for case in cases.values()} != set(sr.LEVELS):
        raise ValueError(f"{book.name} 的「{RISK_LEVEL_COL}」列必须包含低、中、高风险标签")
    return list(cases.values())


def groups_for(cases):
    parents = list(range(len(cases)))
    keys = {}

    def representative(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, case in enumerate(cases):
        tokens = [("features", signature(FeatureSnapshot.from_record_fields(case.fields)))]
        if case.customer:
            tokens.append(("customer", case.customer))
        for token in tokens:
            previous = keys.setdefault(token, index)
            parents[representative(index)] = representative(previous)
    return np.array([representative(index) for index in range(len(cases))])


def split(cases, seed, grades=None, ensure_high=False):
    if grades is None:
        grades = [case.grade for case in cases]
    groups = groups_for(cases)
    if ensure_high and len(np.unique(groups)) == len(groups):
        actual = np.array([case.grade for case in cases])
        rng = np.random.default_rng(seed)
        parts = [[], [], []]
        for grade in sr.LEVELS:
            indices = rng.permutation(np.flatnonzero(actual == grade))
            boundary = max(1, len(indices) // 5) if len(indices) >= 3 else 0
            for part, subset in zip(parts, np.split(indices, [len(indices) - 2 * boundary, len(indices) - boundary])):
                part.extend(subset)
        if all(len(set(np.asarray(grades)[part])) == len(set(grades)) for part in parts):
            return tuple(np.array(sorted(part)) for part in parts)
    fallback = None
    for attempt in range(48 if ensure_high else 1):
        folds = [part for _, part in StratifiedGroupKFold(5, shuffle=True, random_state=seed + attempt).split(
            np.zeros(len(cases)), grades, groups)]
        parts = (np.sort(np.concatenate(folds[:3])), folds[3], folds[4])
        if any(len(set(np.asarray(grades)[part])) != len(set(grades)) for part in parts):
            continue
        if not ensure_high or all(any(cases[i].grade == "高" for i in part) for part in parts):
            return parts
        if fallback is None:
            fallback = parts
    if fallback is not None:
        return fallback
    raise ValueError("历史样本不足以按客户及等级划分")


def split_formula_cases(cases, seed, sources=None):
    if (sources is not None and len(cases) == sum(DATASET_SPLIT_SIZES)
            and len(set(groups_for(cases))) == len(cases)):
        _, validation_size, test_size = DATASET_SPLIT_SIZES
        strata = np.array([f"{source}:{case.grade}" for source, case in zip(sources, cases, strict=True)])
        train, held_out = next(StratifiedShuffleSplit(
            n_splits=1, test_size=validation_size + test_size, random_state=seed
        ).split(np.zeros(len(cases)), strata))
        validation, test = next(StratifiedShuffleSplit(
            n_splits=1, test_size=test_size, random_state=seed
        ).split(np.zeros(len(held_out)), strata[held_out]))
        return tuple(np.sort(part) for part in (train, held_out[validation], held_out[test]))
    grouped_split = split(cases, seed)
    train_size, validation_size, test_size = FORMULA_SPLIT_SIZES
    if len(cases) != sum(FORMULA_SPLIT_SIZES):
        return grouped_split

    train, validation, test = grouped_split
    grades = np.array([case.grade for case in cases])

    def take_stratified(pool, size):
        remainder, selected = next(StratifiedShuffleSplit(
            n_splits=1, test_size=size, random_state=seed
        ).split(np.zeros(len(pool)), grades[pool]))
        return pool[remainder], pool[selected]

    # Keep the same 100 test records used to compare the two training sizes.
    try:
        unused_test, test = take_stratified(test, test_size)
        unused_validation, comparison_validation = take_stratified(validation, test_size)
        unused_validation, extra_validation = take_stratified(unused_validation, validation_size - test_size)
    except ValueError:
        return grouped_split
    train = np.sort(np.concatenate((train, unused_validation, unused_test)))
    validation = np.sort(np.concatenate((comparison_validation, extra_validation)))

    groups = groups_for(cases)
    partition_groups = [set(groups[part]) for part in (train, validation, test)]
    if len(train) != train_size or any(a & b for a, b in combinations(partition_groups, 2)):
        return grouped_split
    return train, validation, test


def scalar(operation, *args):
    try:
        return operation(*args)
    except (ValueError, ArithmeticError):
        return np.nan


def vector_evaluator(rows):
    @lru_cache(maxsize=20000)
    def vector(tree):
        kind, *args = tree
        if kind == "field":
            return np.fromiter((scalar(sr.input_value, tree, fields) for fields in rows), float)
        if kind == "const":
            return np.full(len(rows), args[0])
        with np.errstate(all="ignore"):
            values = [vector(arg) for arg in args]
            if kind == "div":
                return np.divide(values[0], values[1], out=np.full(len(rows), np.nan),
                                 where=np.abs(values[1]) > 1e-12)
            function = {"add": np.add, "sub": np.subtract, "mul": np.multiply, "min": np.minimum,
                        "max": np.maximum, "gt": np.greater, "and": np.minimum, "or": np.maximum,
                        "abs": np.abs, "square": np.square, "sqrt": np.sqrt, "log": np.log1p,
                        "sin": np.sin, "cos": np.cos}[kind]
            result = function(*values).astype(float, copy=False)
            return np.where(np.logical_and.reduce([np.isfinite(value) for value in values]), result, np.nan)

    return vector


def input_inventory(rows, train, vector):
    inventory, leaves, raw = {}, {}, {}
    names = sorted(set().union(*(row.keys() for row in rows)))
    for name in names:
        if name in EXCLUDED or "参考" in name or "模型" in name:
            inventory[name] = "结果列、标识或模拟标签衍生字段"
            continue
        if name == "交易时间":
            leaves[name] = [("field", name, "hour"), ("field", name, "weekday")]
        elif name in BOOLEANS:
            leaves[name] = [("field", name, "boolean")]
        elif name in (*NUMBERS, *INTEGERS) or all(
            type(rows[i].get(name)) in (float, int) for i in train if rows[i].get(name) is not None
        ):
            leaf = ("field", name, "number")
            values = vector(leaf)[train]
            finite = values[np.isfinite(values)]
            if len(finite) and np.ptp(finite) > 0:
                center, scale = float(np.mean(finite)), float(np.std(finite))
                leaves[name] = [("field", name, "scaled", center, scale)]
                raw[name] = leaf
            else:
                leaves[name] = []
        else:
            counts = Counter(str(rows[i][name]) for i in train if rows[i].get(name) not in (None, ""))
            leaves[name] = [("field", name, "category", label) for label, count in counts.most_common()
                            if 0.03 * len(train) <= count <= 0.97 * len(train)][:8]
        leaves[name] = [leaf for leaf in leaves[name]
                        if np.isfinite(vector(leaf)[train]).mean() >= .95
                        and np.unique(vector(leaf)[train][np.isfinite(vector(leaf)[train])]).size > 1]
        inventory[name] = "已参与搜索" if leaves[name] else "训练值覆盖不足或无变化"
    return inventory, {name: values for name, values in leaves.items() if values}, raw


def structures(leaves, raw, vector, train, seed, triples):
    constant = lambda value: ("const", float(value))
    zero = constant(0)
    for name, variants in leaves.items():
        for leaf in variants:
            yield "单字段", leaf
            if leaf[2] in {"hour", "weekday"}:
                period = 24 if leaf[2] == "hour" else 7
                angle = ("mul", constant(math.tau / period), leaf)
                for trig in ("sin", "cos"):
                    yield "周期", (trig, angle)
            if name not in raw:
                continue
            for op, term in (("square", leaf), ("abs", leaf), ("log", raw[name]), ("sqrt", raw[name])):
                yield "非线性", (op, term)
            for threshold in np.unique(np.nanquantile(vector(raw[name])[train], [.25, .5, .75])):
                excess = ("sub", raw[name], constant(threshold))
                yield "分段", ("max", excess, zero)
                yield "分段", ("gt", raw[name], constant(threshold))

    for (name_a, variants_a), (name_b, variants_b) in combinations(leaves.items(), 2):
        for left, right in product(variants_a, variants_b):
            yield "乘积", ("mul", left, right)
            binary = {"boolean", "category"}
            if left[2] in binary and right[2] in binary:
                yield "逻辑", ("and", left, right)
                yield "逻辑", ("or", left, right)
            else:
                for op in ("add", "sub", "max", "min"):
                    yield "算术极值", (op, left, right)
            for process, context in ((left, right), (right, left)):
                if process[2] in {"hour", "weekday"}:
                    period = 24 if process[2] == "hour" else 7
                    for trig in ("sin", "cos"):
                        yield "周期组合", ("mul", context, (trig, ("mul", constant(math.tau / period), process)))
                else:
                    pivot = constant(np.nanmedian(vector(process)[train]))
                    yield "条件", ("mul", ("gt", process, pivot), context)
                    yield "分段组合", ("mul", ("max", ("sub", process, pivot), zero), context)
        if name_a in raw and name_b in raw:
            yield "比值", ("div", raw[name_a], raw[name_b])
            yield "比值", ("div", raw[name_b], raw[name_a])

    groups = list(combinations(leaves, 3))
    rng = np.random.default_rng(seed)
    for index in rng.permutation(len(groups))[:triples]:
        a, b, c = groups[index]
        left, middle, right = (leaves[name][0] for name in (a, b, c))
        yield "直接三字段", ("mul", ("mul", left, middle), right)
        yield "直接三字段", ("mul", left, ("max", middle, right))
        numerators = (raw.get(a, left), raw.get(b, middle))
        if c in raw:
            yield "直接三字段", ("div", ("mul", *numerators), raw[c])


class Candidate(NamedTuple):
    family: str
    tree: tuple
    fields: tuple
    center: float
    scale: float
    values: np.ndarray


def shortlist(cases, train, target, seed, triples):
    rows = [case.fields for case in cases]
    vector = vector_evaluator(rows)
    inventory, leaves, raw = input_inventory(rows, train, vector)
    buckets = defaultdict(list)
    main_effects = {}
    counted = defaultdict(Counter)
    seen = set()
    best_single = {}

    def consider(family, tree):
        counted[family]["generated"] += 1
        values = vector(tree)
        sample = values[train]
        valid = np.isfinite(sample)
        if valid.mean() < .95:
            counted[family]["invalid_coverage"] += 1
            return
        center, scale = np.mean(sample[valid]), np.std(sample[valid])
        if scale < 1e-10 or np.count_nonzero(np.abs(sample[valid] - np.median(sample[valid])) > 1e-8) < 5:
            counted[family]["low_variation"] += 1
            return
        normed = (values - center) / scale
        standardized = np.nan_to_num(normed[train], nan=0.0, posinf=0.0, neginf=0.0)
        fingerprint = np.round(standardized * (1 if standardized[np.argmax(np.abs(standardized))] >= 0 else -1), 8).tobytes()
        fields = tuple(sorted(sr.operands(tree)))
        if (fields, fingerprint) in seen:
            counted[family]["equivalent"] += 1
            return
        seen.add((fields, fingerprint))
        candidate = Candidate(family, tree, fields, float(center), float(scale), normed)
        relevance = abs(np.mean(standardized * (target[train] - np.mean(target[train]))))
        buckets[family].append((relevance, candidate))
        counted[family]["eligible"] += 1
        if len(fields) == 1:
            name = fields[0]
            if name not in best_single or relevance > best_single[name][0]:
                best_single[name] = (relevance, candidate)
            if family == "单字段" and (name not in main_effects or relevance > main_effects[name][0]):
                main_effects[name] = (relevance, candidate)

    for family, tree in structures(leaves, raw, vector, train, seed, triples):
        consider(family, tree)
    for family in ("乘积", "比值", "逻辑", "周期组合", "分段组合", "算术极值"):
        for _, relation in sorted(buckets[family], key=lambda item: -item[0])[:4]:
            for name, leaf in leaves.items():
                if name in relation.fields:
                    continue
                consider("扩展嵌套", ("mul", relation.tree, leaf[0]))
                if leaf[0][2] in {"boolean", "category"}:
                    hinge = ("max", relation.tree, ("const", 0.0))
                    consider("扩展嵌套", ("mul", hinge, leaf[0]))

    selected = {candidate.tree: candidate for _, candidate in best_single.values()}
    for family, bucket in buckets.items():
        for _, candidate in sorted(bucket, key=lambda item: -item[0])[:12]:
            selected[candidate.tree] = candidate
            counted[family]["shortlisted"] += 1
    return list(selected.values()), {name: candidate for name, (_, candidate) in main_effects.items()}, inventory, counted


def interaction(term):
    return len(term.fields) > 1 and term.tree[0] not in {"add", "sub"}


def predict(terms, coefficients):
    if not terms:
        return expit(coefficients[0])
    matrix = np.stack([term.values for term in terms], axis=1)
    return expit(coefficients[0] + matrix @ coefficients[1:])


def fit(terms, target, indices):
    if not terms:
        score = np.clip(np.mean(target[indices]), .001, .999)
        return np.array([math.log(score / (1 - score))])
    matrix = np.stack([term.values[indices] for term in terms], axis=1)
    mask = np.isfinite(matrix).all(axis=1)
    y = target[indices][mask]
    X = np.column_stack((np.ones(mask.sum()), matrix[mask]))
    if len(y) < .9 * len(indices):
        return None
    regularization = .06 * math.sqrt(len(y))

    def residual(params):
        return np.r_[expit(X @ params) - y, regularization * params[1:]]

    def gradient(params):
        values = expit(X @ params)
        penalty = np.c_[np.zeros(len(terms)), regularization * np.eye(len(terms))]
        return np.vstack(((values * (1 - values))[:, None] * X, penalty))

    return least_squares(residual, np.zeros(len(terms) + 1), jac=gradient, max_nfev=40).x


def predictions(terms, coefficients, length):
    return np.broadcast_to(predict(terms, coefficients), (length,))


def validation_error(actual, predicted):
    return np.mean(np.where(np.isfinite(predicted), (predicted - actual) ** 2, 1.0))


def select_formula(candidates, main, target, train, valid):
    terms = []
    params = fit(terms, target, train)
    simplest, grouped = None, None
    value = validation_error(target[valid], predict(terms, params))
    while len(terms) < MAX_FORMULA_TERMS:
        selected_trees = {term.tree for term in terms}
        best = None
        for candidate in candidates:
            if candidate.tree in selected_trees:
                continue
            updated = list(terms)
            if len(candidate.fields) > 1:
                if not interaction(candidate) or any(field not in main for field in candidate.fields):
                    continue
                updated.extend(main[field] for field in candidate.fields
                               if not any(term.fields == (field,) for term in updated))
            updated.append(candidate)
            if len(updated) > MAX_FORMULA_TERMS:
                continue
            fitted = fit(updated, target, train)
            if fitted is None:
                continue
            output = predictions(updated, fitted, len(target))
            visible = np.isfinite(output[valid])
            if visible.mean() < .95:
                continue
            error = validation_error(target[valid], output[valid])
            record = (error, updated, fitted)
            if len(updated) == 1 and (simplest is None or error < simplest[0]):
                simplest = record
            if any(len(term.fields) > 1 for term in updated) and (grouped is None or error < grouped[0]):
                grouped = record
            if best is None or (error, len(updated)) < (best[0], len(best[1])):
                best = record
        if best is None or best[0] >= value:
            break
        value, terms, params = best
    return terms, params, simplest, grouped


def metrics(y, preds, thresholds=None):
    available = np.isfinite(preds)
    if not available.any():
        return {"n": 0, "total": len(y), "rmse": None, "r2": None}
    actual, projected = y[available], preds[available]
    error = np.mean((actual - projected) ** 2)
    variance = np.var(actual)
    result = {"n": int(available.sum()), "total": len(y), "rmse": float(np.sqrt(error)),
              "r2": float(1 - error / variance) if variance else None}
    if thresholds is not None:
        estimates = np.searchsorted(thresholds, projected, side="right")
        grades = (actual * 2).astype(int)
        result.update({"correct": int(np.count_nonzero(estimates == grades)),
                       "macro_f1": float(f1_score(grades, estimates, labels=[0, 1, 2], average="macro", zero_division=0)),
                       "high_recall": float(np.mean(estimates[grades == 2] == 2)) if (grades == 2).any() else None})
    return result


def calibrate(y, values):
    points = np.unique(np.r_[.001, np.linspace(.025, .975, 39), .999])
    visible = np.isfinite(values)
    actual, value = (y[visible] * 2).astype(int), values[visible]
    best, approved = (-1, -1), (.25, .75)
    for low, high in combinations(points, 2):
        grades = (value >= low).astype(int) + (value >= high)
        matrix = np.bincount(3 * actual + grades, minlength=9).reshape(3, 3)
        sums = matrix.sum(0) + matrix.sum(1)
        f1 = np.divide(2 * matrix.diagonal(), sums, out=np.zeros(3), where=sums != 0).mean()
        rank = (f1, matrix[2, 2])
        if rank > best:
            best, approved = rank, (float(low), float(high))
    return approved


def ablations(terms, fitted, cases, target, train, test, seed):
    specs = []
    for field in sorted({field for term in terms for field in term.fields}):
        selected = [index for index, term in enumerate(terms) if field in term.fields]
        specs.append(("字段", field, (field,), selected))
    for index, term in enumerate(terms):
        if len(term.fields) > 1:
            specs.append(("组合", sr.expression(term.tree), term.fields, [index]))
    all_values = predictions(terms, fitted, len(cases))
    result = []
    test_groups = groups_for(cases)[test]
    rng = np.random.default_rng(seed)
    for kind, name, fields, removed in specs:
        remainder = [term for index, term in enumerate(terms) if index not in removed]
        reduced = predictions(remainder, fit(remainder, target, train), len(cases))
        common = np.isfinite(all_values[test]) & np.isfinite(reduced[test])
        rows = test[common]
        complete_metrics = metrics(target[rows], all_values[rows])
        reduced_metrics = metrics(target[rows], reduced[rows])
        delta = reduced_metrics["rmse"] - complete_metrics["rmse"] if len(rows) else None
        r2_before, r2_after = complete_metrics["r2"], reduced_metrics["r2"]
        interval = None
        if len(rows) > 10:
            groups = [np.flatnonzero(test_groups[common] == group) for group in np.unique(test_groups[common])]
            first, second = (target[rows] - all_values[rows]) ** 2, (target[rows] - reduced[rows]) ** 2
            differences = []
            for _ in range(250):
                indices = np.concatenate([groups[i] for i in rng.integers(len(groups), size=len(groups))])
                differences.append(np.sqrt(np.mean(second[indices])) - np.sqrt(np.mean(first[indices])))
            interval = np.quantile(differences, [.025, .975]).tolist()
        result.append({"id": "term-" + sr.digest([kind, name])[:12], "kind": kind, "name": name,
                       "fields": fields, "removed": removed, "test": {"full": complete_metrics,
                           "removed": reduced_metrics, "delta_rmse": delta, "interval": interval,
                           "delta_r2": r2_before - r2_after if r2_before is not None and r2_after is not None else None}})
    return sorted(result, key=lambda item: -(item["test"]["delta_rmse"] or 0))


def book_cases(book, agent, cache=None):
    cases = []
    for record in load_transactions(book):
        if record.simulated_risk_level not in sr.LABELS:
            continue
        fields = normalize_fields(record.fields)
        if cache is None:
            decision = agent.assess(record)
        else:
            scores = cache.get((record.txn_id, record.customer_id), {})
            matched = {scores[key] for key in (AssessCache.fingerprint(fields), AssessCache.fingerprint(record.fields))
                       if key in scores}
            if len(matched) != 1:
                continue
            score, _ = next(iter(matched))
            decision = agent.assess(record, score_override=score)
        cases.append((Case(fields, record.simulated_risk_level, record.txn_id, record.customer_id),
                      decision.risk_level, decision.model_score))
    return cases


def replay(connection, seed, rules_path, triples, discovered_groups, *, books=(EXTENDED,), formula_split=None):
    cache = defaultdict(dict)
    for txn, customer, fingerprint, context, payload in connection.execute(
        "SELECT txn_id, customer_id, fingerprint, rule_fp, result_json FROM assess_cache ORDER BY id"
    ):
        score = json.loads(payload).get("模型风险分")
        if sr.finite(score) and 0 <= score <= 1:
            cache[(txn, customer)][fingerprint] = (score, context)
    agent = FraudAgent(rules_config=rules_path)
    agent.load_decision_config(rules_path)
    cases = [row for book in books for row in book_cases(book, agent, cache)]
    baseline_confusion = Counter(f"{case.grade}→{grade}" for case, grade, _ in cases)
    eligible = [case for case, grade, _ in cases if grade == "低"]
    y = np.array([case.grade != "低" for case in eligible])
    rules_config = json.loads(rules_path.read_text(encoding="utf-8"))
    source_names = "、".join(book.name for book in books)
    replay_data = {"source": f"{source_names} 与已归档模型分数",
                   "development_scope": "同一数据集按训练、验证和测试分组",
                   "rules": str(rules_config.get("meta", {}).get("rule_set_version", "1.0")),
                   "rules_digest": sr.digest(rules_config), "matched": len(cases),
                   "eligible": len(eligible), "baseline_confusion": baseline_confusion}
    if formula_split is None:
        train, valid, test = split(eligible, seed, y, ensure_high=True)
    else:
        by_id = {case.txn: index for index, case in enumerate(eligible)}
        train, valid, test = (np.array([by_id[txn] for txn in ids if txn in by_id], dtype=int)
                              for ids in formula_split.values())
    if any(len(np.unique(y[part])) < 2 for part in (train, valid)) or not len(test):
        return {**replay_data, "budget": 0, "comparison": {}, "passed": False,
                "reasons": ["可匹配模型分数的样本不足以筛选和测试复核候选"]}
    candidates, _, _, _ = shortlist(eligible, train, y, seed, triples)
    vector = vector_evaluator([case.fields for case in eligible])
    for term in discovered_groups:
        if any(candidate.tree == term.tree for candidate in candidates):
            continue
        values = vector(term.tree)
        candidates.append(term._replace(values=values))
    evaluated = {"single": [], "sr": []}
    for candidate in candidates:
        values = candidate.values
        train_values, val_values = values[train], values[valid]
        if not np.isfinite(np.r_[train_values, val_values]).all():
            continue
        direction = max((1, -1), key=lambda sign: average_precision_score(y[train], train_values * sign))
        ranking = average_precision_score(y[valid], val_values * direction)
        if len(candidate.fields) == 1 or interaction(candidate):
            evaluated["single" if len(candidate.fields) == 1 else "sr"].append((ranking, direction, candidate))
    guards = book_cases(DEFAULT_SOURCE, agent)
    if formula_split is not None:
        development_ids = set(formula_split["train"]) | set(formula_split["validation"])
        guards = [row for row in guards if row[0].txn not in development_ids]
    evaluation_cases = [eligible[i] for i in test]
    budget = max(1, math.ceil(.1 * len(test)))

    def tally(policy, samples):
        found = [case for case, grade, _ in samples if sr.review_condition(policy, case.fields, grade)]
        return {"reviews": len(found), "high": sum(case.grade == "高" for case in found),
                "medium": sum(case.grade == "中" for case in found), "low": sum(case.grade == "低" for case in found),
                "transactions": [case.txn for case in found]}

    comparison = {"baseline": tally(None, [])}
    policies = {}
    matched_budget = {}
    development_budget = max(1, math.ceil(.1 * len(valid)))
    for kind, options in evaluated.items():
        if not options:
            continue
        _, direction, candidate = max(options, key=lambda option: option[0])
        raw = vector(candidate.tree)
        ordered = np.sort(raw[valid] * direction)[::-1]
        threshold = float(ordered[development_budget - 1])
        if np.count_nonzero(ordered >= threshold) > development_budget:
            threshold = float(np.nextafter(threshold, np.inf))
        policy = {"tree": candidate.tree, "direction": direction, "threshold": threshold,
                  "name": sr.expression(candidate.tree), "fields": candidate.fields,
                  "origin": "解释公式" if any(term.tree == candidate.tree for term in discovered_groups) else "错判样本搜索"}
        policies[kind] = policy
        comparison[kind] = {**tally(policy, [(case, "低", None) for case in evaluation_cases]),
                            "regression": tally(policy, guards), "policy": policy}
        ranking = sorted((i for i in test if np.isfinite(raw[i])),
                         key=lambda i: (-direction * raw[i], eligible[i].txn))
        matched_cases = [eligible[i] for i in ranking[:budget]]
        matched_budget[kind] = {"reviews": len(matched_cases),
                                "high": sum(case.grade == "高" for case in matched_cases),
                                "medium": sum(case.grade == "中" for case in matched_cases),
                                "low": sum(case.grade == "低" for case in matched_cases),
                                "transactions": [case.txn for case in matched_cases]}
    single = comparison.get("single")
    combined = comparison.get("sr")
    reasons = []
    paired = None
    if single and combined:
        if combined["reviews"] > budget:
            reasons.append("组合在测试集上的复核笔数超过预设预算")
        if single["reviews"] > budget:
            reasons.append("单字段对照在测试集上的复核笔数超过预设预算")
        if combined["high"] < single["high"] or combined["high"] + combined["medium"] <= single["high"] + single["medium"]:
            reasons.append("组合未在同一预算内多找出参考中高风险，或找出的高风险更少")
        if combined["regression"]["low"]:
            reasons.append("可用于回归检查的原始样本出现参考低风险新增复核")
        positive = {case.txn for case in evaluation_cases if case.grade != "低"}
        single_found = set(matched_budget["single"]["transactions"]) & positive
        combined_found = set(matched_budget["sr"]["transactions"]) & positive
        gains, losses = len(combined_found - single_found), len(single_found - combined_found)
        pvalue = float(binomtest(gains, gains + losses, p=.5, alternative="greater").pvalue) if gains + losses else 1.0
        paired = {"gains": gains, "losses": losses, "pvalue": pvalue}
        if pvalue >= .05:
            reasons.append("测试集对组合优于单字段的支持有限")
    else:
        reasons.append("可执行的单字段与组合候选不足")
    if not any(case.grade == "高" for case in evaluation_cases):
        reasons.append("测试集没有可验证的参考高风险漏判")
    fresh_rows = generate(600, seed=20261121, start=datetime(2026, 11, 21),
                          txn_start=20001, cus_start=20001, cus_prefix="SR-CUS")
    source = [case for case, _, _ in cases + guards]
    previous = {signature(FeatureSnapshot.from_record_fields(case.fields)) for case in source}
    fresh = []
    for fields in fresh_rows:
        fields = normalize_fields(fields)
        if signature(FeatureSnapshot.from_record_fields(fields)) in previous:
            continue
        case = Case(fields, fields["模拟风险等级"], fields["交易ID"], fields["客户ID"])
        record = TransactionRecord(case.txn, case.customer, fields)
        result = agent.assess(record)
        fresh.append((case, result.risk_level, result.model_score))
    independent = {"source": "新种子生成的模拟交易，使用固定本地参考评分", "seed": 20261121, "count": len(fresh),
                   "eligible": Counter(case.grade for case, grade, _ in fresh if grade == "低"),
                   "comparison": {name: tally(policy, fresh) for name, policy in policies.items()}}
    return {**replay_data,
            "split": {key: [eligible[i].txn for i in part] for key, part in zip(("train", "validation", "test"), (train, valid, test))},
            "test_grades": Counter(case.grade for case in evaluation_cases), "regression_count": len(guards),
            "budget": budget, "comparison": comparison, "matched_budget": matched_budget,
            "paired": paired, "independent": independent,
            "passed": not reasons, "reasons": reasons}


def run(args):
    database = args.database.resolve().as_uri() + "?mode=ro"
    if args.rules_version:
        with closing(sqlite3.connect(database, uri=True)) as connection:
            cases = history(connection, args.model, args.rules_version)
        cohort = {"target": "agent_grade", "model": args.model, "rules": args.rules_version}
        books, sources = (EXTENDED,), None
    else:
        books = args.label_file or (DEFAULT_SOURCE, EXTENDED)
        book_cases_by_source = [labeled_cases(book) for book in books]
        cases = [case for rows in book_cases_by_source for case in rows]
        if len({case.txn for case in cases}) != len(cases):
            raise ValueError("参考数据表之间存在重复交易 ID")
        sources = [index for index, rows in enumerate(book_cases_by_source) for _ in rows]
        cohort = {"target": "dataset_grade", "source": "、".join(book.name for book in books),
                  "files": [{"name": book.name, "count": len(rows)}
                            for book, rows in zip(books, book_cases_by_source, strict=True)],
                  "label": RISK_LEVEL_COL}
    train, valid, test = split_formula_cases(cases, args.seed, sources)
    partitions = dict(zip(("train", "validation", "test"), (train, valid, test)))
    split_ids = {name: [cases[i].txn for i in part] for name, part in partitions.items()}
    target = np.array([sr.LABELS[case.grade] for case in cases])
    candidates, main, inventory, counted = shortlist(cases, train, target, args.seed, args.triples)
    _, _, single, group = select_formula(candidates, main, target, train, valid)
    additive, additive_coefficients, _, _ = select_formula(
        [candidate for candidate in candidates if len(candidate.fields) == 1], main, target, train, valid)
    alternatives = {"additive": (additive, additive_coefficients)}
    if group:
        alternatives["with_combination"] = (group[1], group[2])
    chosen = min(alternatives, key=lambda name: (
        validation_error(target[valid], predictions(*alternatives[name], len(cases))[valid]),
        len(alternatives[name][0]),
    ))
    selected, coefficients = alternatives[chosen]
    if single:
        alternatives["single"] = (single[1], single[2])
    combination_terms = group[1] if group else ()
    with closing(sqlite3.connect(database, uri=True)) as connection:
        cache_replay = replay(connection, args.seed + 11, args.rules_config, args.triples,
                              [term for term in combination_terms if interaction(term)],
                              books=books,
                              formula_split=None if args.rules_version else split_ids)
        uploaded = [normalize_fields(json.loads(payload)) for (payload,) in connection.execute(
            "SELECT fields_json FROM imported_transactions")]
    output = predictions(selected, coefficients, len(cases))
    thresholds = calibrate(target[valid], output[valid])
    tested_alternatives = {}
    for name, (terms, params) in alternatives.items():
        values = predictions(terms, params, len(cases))
        bounds = calibrate(target[valid], values[valid])
        common = np.isfinite(output[test]) & np.isfinite(values[test])
        rows = test[common]
        tested_alternatives[name] = {"terms": [sr.expression(term.tree) for term in terms],
                                     "validation": metrics(target[valid], values[valid], bounds),
                                     "metrics": metrics(target[test], values[test], bounds),
                                     "paired_formula": metrics(target[rows], output[rows], thresholds),
                                     "paired_alternative": metrics(target[rows], values[rows], bounds)}
    version = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    formula = {"intercept": float(coefficients[0]), "thresholds": thresholds, "max_terms": MAX_FORMULA_TERMS, "terms": [
        {"name": sr.expression(term.tree), "tree": term.tree, "family": term.family, "fields": term.fields,
         "center": term.center, "scale": term.scale, "coefficient": float(coefficient)}
        for term, coefficient in zip(selected, coefficients[1:])]}
    for term in selected:
        counted[term.family]["included"] += 1
    report = {"version": version, "seed": args.seed, "formula": formula,
              "cohort": {**cohort, "count": len(cases),
                         "hash": sr.digest([(case.txn, case.grade, case.fields) for case in cases])},
              "split": {name: {"n": len(part), "grades": Counter(cases[i].grade for i in part)}
                        for name, part in partitions.items()},
              "search": counted, "inventory": inventory, "metrics": metrics(target[test], output[test], thresholds),
              "selected_formula": chosen,
              "alternatives": tested_alternatives,
              "importance": ablations(selected, coefficients, cases, target, train, test, args.seed),
              "replay": cache_replay}
    coverage = Counter(sr.explain(report, fields, None)["status"] for fields in uploaded)
    report["uploads"] = {"n": len(uploaded), "scored": coverage["ready"]}
    directory = args.output / version
    atomic_json_write(directory / "split.json", split_ids)
    atomic_json_write(directory / "report.json", report)
    atomic_json_write(args.output / "current.json", {"version": version})
    if args.activate:
        current_rules = sr.digest(json.loads(args.rules_config.read_text(encoding="utf-8")))
        if cache_replay["passed"] and current_rules == cache_replay["rules_digest"]:
            active_path = args.output / "active.json"
            previous = json.loads(active_path.read_text(encoding="utf-8"))["version"] if active_path.exists() else None
            atomic_json_write(active_path, {"version": version, "previous": previous})
        else:
            print("复核候选未达到发布条件，已保存实验报告", flush=True)
    print(json.dumps({"version": version, "cases": len(cases), "terms": [term["name"] for term in formula["terms"]],
                      "metrics": report["metrics"], "replay": cache_replay["reasons"]}, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DATABASE)
    parser.add_argument("--label-file", type=Path, action="append",
                        help="workbook with reference risk grades (repeat for multiple files)")
    parser.add_argument("--model", default="deepseek-chat", help="model for a historical Agent-grade fit")
    parser.add_argument("--rules-version", help="fit historical Agent grades from this rule version")
    parser.add_argument("--rules-config", type=Path, default=RULES)
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "sr")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--triples", type=int, default=256, help="number of randomly ranked three-field sets")
    parser.add_argument("--activate", action="store_true", help="activate the review condition if replay passes")
    parser.add_argument("--rollback", action="store_true", help="restore the previous review condition")
    args = parser.parse_args()
    if args.triples < 0:
        parser.error("--triples must be non-negative")
    if args.activate and not args.rules_version:
        parser.error("--activate requires a historical Agent model and rule version")
    if args.rollback:
        path = args.output / "active.json"
        if path.exists():
            current = json.loads(path.read_text(encoding="utf-8"))
            atomic_json_write(path, {"version": current.get("previous"), "previous": current["version"]})
        sys.exit(0)
    run(args)
