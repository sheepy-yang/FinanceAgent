"""隔离回归演示：把P2副本阈值偏移一档，验证真实校准引擎能否恢复。

模拟参考标签来自未偏移的配置，不是独立人工标签；只证明恢复链路可用，
不证明新的业务阈值正确。线上配置、反馈库和原72条参考库均不写入。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agent.agent import FraudAgent
from agent.data_loader import TransactionRecord
from agent.known_samples import DEFAULT_SOURCE, default_library
from agent.self_verify import SelfVerifyEngine


def main():
    folder=ROOT/'.runtime-tmp/update-200'
    payload=json.loads((folder/'data.json').read_text(encoding='utf-8'))
    production=ROOT/'config/rules_config.json'
    original_bytes=production.read_bytes()
    original_library=DEFAULT_SOURCE.read_bytes()
    assert hashlib.sha256(original_bytes).hexdigest()==payload['production_config_sha256']
    workspace=folder/'demo-workspace'
    workspace.mkdir(parents=True,exist_ok=True)
    cfg=json.loads(original_bytes)
    for rule in cfg['rules']:
        if rule['rule_id']==payload['target_rule']:
            rule['params'][payload['target_param']]=payload['drifted_threshold']
    # 仅隔离副本清除历史冷却，确保可重复演示一步候选搜索。
    cfg['meta']['param_changes']={}
    cfg['meta']['adapt_seq']=0
    cfg_path=workspace/'rules_config.json'
    cfg_path.write_text(json.dumps(cfg,ensure_ascii=False,indent=2),encoding='utf-8')
    (workspace/'rules_before.json').write_bytes(cfg_path.read_bytes())
    columns=payload['headers']
    records=[TransactionRecord(txn_id=r[0],customer_id=r[1],fields=dict(zip(columns,r))) for r in payload['rows']]
    labels={r[0]:dict(zip(columns,r))['模拟风险等级'] for r in payload['reference_rows']}
    conclusion={'高':'电诈风险','中':'人工复核','低':'正常'}

    class IsolatedCalibrationReference:
        """评分仍参考原72条；只有本次隔离校准的模拟参照集是200条。"""
        def __init__(self):
            self.original=default_library()
            self.version=self.original.version+'-isolated-regression-200'
        def estimate(self,features):
            return self.original.estimate(features)
        def labeled_feedback(self):
            return [{'交易ID':r.txn_id,'fields':dict(r.fields),'结论':conclusion[labels[r.txn_id]],
                     '判定来源':'未偏移配置生成的模拟回归参考'} for r in records]

    agent=FraudAgent(rules_config=cfg_path)
    agent.load_decision_config(cfg_path)
    agent.reference_samples=IsolatedCalibrationReference()
    def compare():
        results=agent.assess_batch(records)
        rows=[{'交易ID':r.txn_id,'参考等级':labels[r.txn_id],'判定等级':p.risk_level,'参考风险分':p.model_score}
              for r,p in zip(records,results)]
        agree=sum(r['参考等级']==r['判定等级'] for r in rows)
        return {'一致数':agree,'一致率':agree/len(rows),'逐笔':rows}
    before=compare()
    verifier=SelfVerifyEngine(agent,workspace,cfg_path)
    append=verifier.log.append_batch
    def append_demo(entry):
        entry['reference_source']='隔离模拟参考标签（由未偏移配置生成）'
        entry['demo_only']=True
        entry['reason']=entry.get('reason','').replace('Excel中','隔离模拟集中').replace('已知样本标签','模拟回归标签')
        for change in entry.get('adjustments',[]):
            change['reason']=change.get('reason','').replace('Excel已知样本标签','隔离模拟回归标签')
        append(entry)
    verifier.log.append_batch=append_demo
    records_log=verifier.adapt(trigger='隔离演示：人为偏移P2阈值后恢复',
                              meta={'reference_mode':'known','model':'原72条样本离线参考估分；无真实大模型调用',
                                    'new':len(records),'cached':0,'total':len(records)})
    after=compare()
    restored=agent.engine.get_rule(payload['target_rule']).params[payload['target_param']]
    assert restored==payload['baseline_threshold'],records_log
    assert after['一致数']==200 and after['一致数']>before['一致数']
    assert production.read_bytes()==original_bytes
    assert DEFAULT_SOURCE.read_bytes()==original_library
    report={'演示性质':'人为偏移配置副本后恢复原阈值的模拟回归测试；非独立业务标签验证',
            '规则ID':payload['target_rule'],'参数':payload['target_param'],
            '未偏移原阈值':payload['baseline_threshold'],'副本校准前阈值':payload['drifted_threshold'],
            '副本校准后阈值':restored,'记录数':len(records),'校准前':before,'校准后':after,
            '调整记录':records_log[0], '线上配置未变':True,'原72条参考库未变':True,'真实大模型调用数':0}
    (folder/'demo_report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    print(json.dumps({k:report[k] for k in ['规则ID','参数','未偏移原阈值','副本校准前阈值','副本校准后阈值','记录数','线上配置未变','原72条参考库未变']},ensure_ascii=False))
    print(json.dumps({'一致率变化':[before['一致率'],after['一致率']],'一致数变化':[before['一致数'],after['一致数']]},ensure_ascii=False))


if __name__=='__main__':
    main()
