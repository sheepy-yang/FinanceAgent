/* 前后端分离：命中明细（规则编码/名称/阈值原因）只留存后端，前端不展示逐条命中项。
   本文件仅用于把摘要文本中偶尔残留的规则编码替换为笼统表述，
   避免后端内部编码出现在页面上。 */
(() => {
  "use strict";
  const RULE_LABELS = {
    P0_BLACKLIST: "交易主体有既往风险记录，需重点核实",
    P0_DATA_QUALITY: "交易信息不完整",
    P1_FUND_FLOW: "资金进出模式明显偏离平时，需核实资金来源与用途",
    P1_RISK_COMBO: "多种用卡异常同时出现，建议尽快复核",
    P2_CROSS_REGION: "交易地点不在常活动地区，需核实用卡场景",
    P2_FUND_RATIO: "近期资金进出节奏偏快，值得留意",
    P2_HIGH_RISK_MCC: "多在易涉风险的商户类型交易，值得留意",
    P2_NIGHT: "近期深夜时段交易偏多，与平时活动节奏不符",
    P2_ONLINE_REGION: "线上或异地交易明显增多，建议加强认证",
    P3_LOW_RECOVERY: "用卡习惯平稳、整体风险偏低，可按正常流程处理",
    P3_MID_REVIEW: "风险介于高低之间，建议人工再看一眼",
  };

  // 文本中出现的规则编码统一替换为笼统表述（如大模型依据里残留的编码）
  window.maskRuleIds = (text) => {
    let out = String(text ?? "");
    for (const id of Object.keys(RULE_LABELS)) {
      out = out.split(id).join(RULE_LABELS[id]);
    }
    return out;
  };
})();
