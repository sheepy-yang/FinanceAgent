"""main.py：信用卡欺诈监测 Agent 命令行入口。

对样本 Excel 中的全部模拟用户交易逐笔判定：
- 每个用户输出命中的规则清单、命中数、风险等级、处置建议与输出标签；
- 对标红"未选择类别"样本与手动输入样本分别汇总；
- 结合"模型风险分"至"模拟标签"列输出模型评估验证结果。

用法：
    python main.py [--data data/模拟信用卡用户交易数据.xlsx]
                    [--config config/rules_config.json]
                    [--outdir output]
                    [--demo-update]   # 演示判断过程中动态更新规则阈值
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent.agent import FraudAgent
from agent.data_loader import load_transactions, summarize

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = BASE_DIR / "data" / "模拟信用卡用户交易数据.xlsx"
DEFAULT_CONFIG = BASE_DIR / "config" / "rules_config.json"
DEFAULT_OUTDIR = BASE_DIR / "output"


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def cmd_llm(args: argparse.Namespace) -> int:
    """大模型辅助判定（单笔/批量）+ 判定后规则自适配。

    用法：
        python main.py llm --records '[{"交易ID":"T1","交易金额":15000,...}]'
        python main.py llm --file data/新用户.csv
        未配置大模型 API（LLM_API_KEY/LLM_BASE_URL）时自动降级本地规则引擎。
    """
    from agent.data_loader import TransactionRecord
    from agent.llm import FIVE_COLS, conclusion_of_risk_level, get_llm_config, llm_assess, reference_opinion
    from agent.self_verify import AssessCache, SelfVerifyEngine

    fields_list: list[dict[str, Any]] = []
    if args.records:
        raw = json.loads(args.records)
        fields_list = [dict(r) for r in (raw if isinstance(raw, list) else [raw])]
        fields_list = [
            {k: v for k, v in f.items() if v is not None and v != ""} for f in fields_list
        ]
    if args.file:
        fields_list.extend(_read_input_file(args.file))
    if not fields_list:
        print("未提供任何用户信息。请用 --records '[...]' 或 --file path.xlsx/.csv/.json 输入。")
        return 2
    from agent.input_contract import deduplicate_fields, field_errors
    fields_list = deduplicate_fields(fields_list)
    for fields in fields_list:
        errors = field_errors(fields)
        if errors:
            print("输入字段无效：" + "、".join(errors))
            return 2

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    agent = FraudAgent(rules_config=args.config)
    agent.load_decision_config(args.config)
    sv = SelfVerifyEngine(agent, BASE_DIR, args.config)
    sv.ensure_init()
    cache = AssessCache(BASE_DIR)  # 大模型判定结果缓存（data/fraud_agent.db -> assess_cache）
    model_profile = get_llm_config()

    records = [
        TransactionRecord(
            txn_id=str(f.get("交易ID") or f"手工输入{i+1}"),
            customer_id=str(f.get("客户ID") or ""),
            fields=f,
            is_unselected=False,
        )
        for i, f in enumerate(fields_list)
    ]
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
    # 当前生效规则指纹：规则不变时复用历史大模型判定；规则被调整/自适配后
    # 指纹变化，同一交易键的旧缓存自动失效并重新调用大模型
    rules_fp = AssessCache.rules_fingerprint(rules, model=model_profile.model, reference_version=agent.reference_samples.version,
                                            profile=model_profile.name, base_url=getattr(model_profile, "base_url", ""))

    # 1) 缓存命中直接复用：同一交易ID+客户ID+特征指纹+规则指纹不再重复调用大模型
    hit_rows: dict[int, dict[str, Any]] = {}
    todo_idx: list[int] = []
    fp_by_idx: dict[int, str] = {}
    for i, rec in enumerate(records):
        if agent.features_of_fields(rec.fields).missing_fields:
            continue
        fp = cache.fingerprint(rec.fields)
        fp_by_idx[i] = fp
        cached = cache.get(rec.txn_id, rec.customer_id, fp, rules_fp)
        if cached is not None:
            hit_rows[i] = dict(cached)
        else:
            todo_idx.append(i)

    # 2) 未命中笔调用大模型（输入剔除样本验证列，避免模型照抄预填模拟列）；
    #    先检查配置有效性（未配置/占位 Key 不发起请求，调用次数按真实请求计）
    llm_used = False
    status = ""
    llm_calls = 0
    llm_rows_by_idx: dict[int, dict[str, Any]] = {}
    if todo_idx:
        pending = [records[i].fields for i in todo_idx]
        pending = [
            {k: v for k, v in f.items() if k not in
             ("模型风险分", "规则命中数", "模拟风险等级", "模拟处置建议", "模拟标签", "结论", "依据",
              "参考风险等级", "参考结论", "大模型参考风险等级", "大模型参考结论", "大模型参考风险分")}
            for f in pending
        ]
        if get_llm_config().ready:
            llm_rows, status = llm_assess(
                pending, rules=rules, history=sv.pool.recent(limit=12)
            )
            llm_calls = 1
            if llm_rows is not None:
                llm_used = True
                for j, i in enumerate(todo_idx):
                    if j < len(llm_rows):
                        llm_rows_by_idx[i] = llm_rows[j]
        else:
            status = "未配置大模型 API（LLM_API_KEY / LLM_BASE_URL），降级到本地规则引擎"
    print("=" * 70)
    print(f"大模型辅助判定（{'大模型' if llm_used else status or '本地规则引擎'}）"
          f"| 输入 {len(records)} 笔 | 缓存命中 {len(hit_rows)} 笔 | 本次大模型调用 {llm_calls} 次")
    print("=" * 70)

    details: list[dict[str, Any]] = []
    fresh_feedback = False
    new_samples: list[dict[str, Any]] = []
    for i, rec in enumerate(records):
        row = hit_rows.get(i) or llm_rows_by_idx.get(i)
        engine_res = (agent.assess(rec, score_override=row.get("模型风险分")) if row is not None
                      else agent.assess(rec, generate_score=True))
        if row is not None:
            conclusion = conclusion_of_risk_level(engine_res.risk_level)
            detail = {
                "交易ID": str(row.get("交易ID") or rec.txn_id),
                "客户ID": rec.customer_id,
                "模型风险分": engine_res.model_score,
                "模拟风险等级": engine_res.risk_level,
                "规则命中数": engine_res.hit_rule_count,
                "模拟处置建议": engine_res.disposal_suggestion,
                "模拟标签": engine_res.simulated_label,
                "结论": conclusion,
                "依据": engine_res.summary + "；大模型评分依据：" + str(row.get("依据") or ""),
                "判定来源": "缓存复用(大模型)" if i in hit_rows else "大模型",
                "引擎对照": {
                    "模型风险分": engine_res.model_score,
                    "模拟风险等级": engine_res.risk_level,
                    "规则命中数": engine_res.hit_rule_count,
                },
            }
            if i not in hit_rows:
                cache.put(rec.txn_id, rec.customer_id, fp_by_idx[i], dict(row), rules_fp)
                new_samples.append(sv.submit_feedback(rec, engine_res, llm_row=row, model_name=model_profile.name))
                fresh_feedback = True
        else:
            detail = {
                "交易ID": rec.txn_id,
                "客户ID": rec.customer_id,
                "模型风险分": engine_res.model_score,
                "模拟风险等级": engine_res.risk_level,
                "规则命中数": engine_res.hit_rule_count,
                "模拟处置建议": engine_res.disposal_suggestion,
                "模拟标签": engine_res.simulated_label,
                "结论": conclusion_of_risk_level(engine_res.risk_level),
                "依据": engine_res.summary,
                "判定来源": f"本地引擎（{status or '大模型不可用'}）",
            }
            new_samples.append(sv.submit_feedback(rec, engine_res))
            fresh_feedback = True
        ref_level, ref_conclusion = reference_opinion(row)
        detail["大模型参考风险等级"] = ref_level
        detail["大模型参考结论"] = ref_conclusion
        detail["调整前规则判定"] = {k: detail.get(k) for k in ("模拟风险等级", "规则命中数", "模拟处置建议", "模拟标签", "结论")}
        details.append(detail)
        print(
            f"  {detail['交易ID']} | {detail['判定来源']} | 分{detail['模型风险分']} "
            f"| 等级{detail['模拟风险等级']} | 命中{detail['规则命中数']} | 结论：{detail['结论']}"
        )

    adapt_records: list[dict[str, Any]] = []
    if fresh_feedback:
        adapt_records = sv.adapt(
            trigger="大模型判定后自适配",
            samples=new_samples,
            meta={"model": model_profile.display, "model_key": model_profile.name,
                  "new": len(new_samples), "cached": len(hit_rows), "total": len(records)},
        )
    print("\n--- 规则自适配（白盒） ---")
    if adapt_records and adapt_records[0].get("adjustments"):
        for i, rec in enumerate(records):
            row = hit_rows.get(i) or llm_rows_by_idx.get(i)
            updated = agent.assess(rec, score_override=row.get("模型风险分")) if row is not None else agent.assess(rec)
            details[i].update({"模拟风险等级": updated.risk_level, "规则命中数": updated.hit_rule_count,
                               "模拟处置建议": updated.disposal_suggestion, "模拟标签": updated.simulated_label,
                               "结论": conclusion_of_risk_level(updated.risk_level)})
    if not fresh_feedback:
        print("  （全部命中缓存，无新判定样本，跳过）")
    elif not adapt_records:
        print("  （无反馈样本，跳过）")
    for entry in adapt_records:
        if entry.get("kind") == "batch":
            print(
                f"  {entry['time']} [批次汇总] 分析 {entry['analyzed']} 笔 ｜ "
                f"一致率 {entry['agreement_before']:.1%} -> {entry['agreement_after']:.1%} ｜ "
                f"调整 {len(entry['adjustments'])} 项 ｜ 版本 v{entry['version_before']} -> v{entry['version_after']}"
            )
            print(f"      {entry['reason']}")
        elif entry.get("rule_id"):
            print(
                f"  {entry['time']} [{entry['direction']}] {entry['rule_id']}.{entry['param']}: "
                f"{entry['old_value']} -> {entry['new_value']} | 依据: {entry['evidence']} | {entry['reason']}"
            )
        else:
            print(f"  {entry['time']} [检查通过] {entry['reason']}")
    print(f"\n规则白盒记录: {BASE_DIR / 'rules.md'}")

    cfg_meta = json.loads(Path(args.config).read_text(encoding="utf-8")).get("meta", {})
    payload = {
        "meta": {
            "llm_used": llm_used,
            "status": "大模型判定成功" if llm_used else (status or "全部命中缓存复用"),
            "缓存命中数": len(hit_rows),
            "大模型调用次数": llm_calls,
            "rule_set_version": cfg_meta.get("rule_set_version", "1.0"),
        },
        "self_adapt": adapt_records,
        "results": details,
    }
    json_path = outdir / "llm_assessment.json"
    write_json(json_path, payload)
    print(f"\n判定明细已写入: {json_path}")
    return 0


def _read_input_file(path_str: str) -> list[dict[str, Any]]:
    """从文件读取用户信息列表：支持 .json / .csv / .xlsx。"""
    from pathlib import Path as _P

    path = _P(path_str)
    if not path.exists():
        raise FileNotFoundError(f"输入文件不存在: {path}")
    if path.suffix.lower() == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else [raw]
        return [{k: v for k, v in dict(it).items() if v is not None and v != ""} for it in items]
    if path.suffix.lower() in (".csv", ".txt"):
        import csv

        text = None
        for enc in ("utf-8-sig", "utf-8", "gbk"):
            try:
                text = path.read_text(encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError("CSV 编码无法识别（支持 UTF-8 / GBK）")
        rows = [row for row in csv.reader(text.splitlines()) if row and any(c.strip() for c in row)]
        header = [str(h).strip() for h in rows[0]]
        data = [
            {header[i]: row[i] for i in range(len(row)) if i < len(header) and header[i]}
            for row in rows[1:]
        ]
        return [d for d in data if d]
    if path.suffix.lower() == ".xlsx":
        import openpyxl

        ws = openpyxl.load_workbook(path, data_only=True).active
        rows = [list(r) for r in ws.iter_rows(values_only=True) if any(v is not None for v in r)]
        header = [str(h).strip() if h is not None else "" for h in rows[0]]
        data = []
        for row in rows[1:]:
            item = {
                header[i]: row[i]
                for i in range(len(row))
                if i < len(header) and header[i] and row[i] is not None
            }
            if item:
                data.append(item)
        return data
    raise ValueError(f"不支持的输入文件类型: {path.suffix}（支持 .json/.csv/.xlsx/.txt）")


def main() -> int:
    parser = argparse.ArgumentParser(description="信用卡欺诈监测 Agent")
    sub = parser.add_subparsers(dest="command", help="子命令: assess（默认，样本批量判定）/ llm（大模型辅助判定）")
    p_llm = sub.add_parser("llm", help="大模型辅助判定（单笔/批量）+ 规则自适配")
    p_llm.add_argument("--records", default="", help="内联 JSON：单个用户字典或用户字典数组（交易/用户字段）")
    p_llm.add_argument("--file", default="", help="输入文件路径：.json/.csv/.xlsx/.txt，每行/每行数据为一个用户")
    p_llm.add_argument("--config", default=str(DEFAULT_CONFIG), help="规则配置 JSON 路径")
    p_llm.add_argument("--outdir", default=str(DEFAULT_OUTDIR), help="输出目录")
    p_llm.set_defaults(func=cmd_llm)
    parser.add_argument("--data", default=str(DEFAULT_DATA), help="样本 Excel 路径")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="规则配置 JSON 路径")
    parser.add_argument("--outdir", default=str(DEFAULT_OUTDIR), help="输出目录")
    parser.add_argument("--demo-update", action="store_true", help="演示判断过程中动态更新规则")
    args = parser.parse_args()

    if getattr(args, "command", None) == "llm":
        return args.func(args)

    return cmd_assess(args)


def cmd_assess(args: argparse.Namespace) -> int:
    """默认入口：对样本 Excel 中的全部模拟用户交易逐笔判定。"""

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print("信用卡欺诈监测 Agent")
    print("=" * 70)

    records = load_transactions(args.data)
    summary = summarize(records)
    print(
        f"加载样本 {summary['total']} 笔 | "
        f"标红未选择类别 {summary['unselected']} 笔 | 手动输入 {summary['manual']} 笔"
    )
    print(f"按模拟风险等级分布: {summary['levels']}")

    agent = FraudAgent(rules_config=args.config)
    agent.load_decision_config(args.config)

    if args.demo_update:
        print("\n[演示] 判断前动态更新规则：将 P2 夜间异常 30 日阈值从 12 调整为 15，"
              "P1 高风险资金流入出账比阈值从 2.0 调整为 2.5")
        agent.update_rule_param("P2_NIGHT", "night_30d", 15)
        agent.update_rule_param("P1_FUND_FLOW", "in_out_ratio_min", 2.5)
        agent.rename_rule("P2_NIGHT", "夜间异常-夜间高频交易(更新后阈值)")
        print("[演示] 规则更新完成，以下判定基于更新后的规则集执行。\n")

    results = agent.assess_batch(records)

    # 汇总
    unselected = [r for r in results if r.source_label == "未选择类别(标红)"]
    manual = [r for r in results if r.source_label == "手动输入"]

    print("\n--- 判定结果概览 ---")
    print(f"标红未选择类别样本 {len(unselected)} 笔：仅输出规则命中与风险分，不参与类别验证")
    print(f"手动输入样本 {len(manual)} 笔：参与模拟标签类别验证")
    for r in results[:8]:
        print(
            f"  {r.txn_id} | 模型分{r.model_score} | 命中{r.hit_rule_count}条 "
            f"[{','.join(h['rule_id'] for h in r.hit_rules) or '无'}] "
            f"| {r.risk_level} | 模拟{r.simulated_risk_level}"
        )
    if len(results) > 8:
        print(f"  …… 共 {len(results)} 笔，详见输出文件")

    # 输出 JSON（完整明细）
    cfg_meta = json.loads(Path(args.config).read_text(encoding="utf-8")).get("meta", {})
    payload = {
        "meta": {
            "sample_summary": summary,
            "rule_set_version": cfg_meta.get("rule_set_version", "1.0"),
            "demo_update": args.demo_update,
        },
        "assessments": [r.as_dict() for r in results],
    }
    json_path = outdir / "assessment_results.json"
    write_json(json_path, payload)
    print(f"\n判定明细已写入: {json_path}")

    # 输出 CSV（关键字段）
    try:
        import csv

        csv_path = outdir / "assessment_results.csv"
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(results[0].as_dict().keys()))
            writer.writeheader()
            for r in results:
                row = r.as_dict()
                row["命中规则清单"] = "; ".join(
                    f"{h['rule_id']}({h['name']})" for h in row["命中规则清单"]
                )
                writer.writerow(row)
        print(f"判定明细已写入: {csv_path}")
    except Exception as exc:  # pragma: no cover
        print(f"CSV 输出失败: {exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
