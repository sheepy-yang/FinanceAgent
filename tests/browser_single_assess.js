/* 在独立本地测试服务和隔离浏览器中验证真实DOM交互。 */
(async () => {
  const checks = [];
  const wait = async (predicate, description) => {
    for (let i = 0; i < 250; i++) {
      if (predicate()) return;
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    throw new Error("等待超时：" + description);
  };
  const assert = (value, message) => { if (!value) throw new Error(message); };
  const field = (name) => Array.from(document.querySelectorAll("#assess-form [data-field]")).find((el) => el.dataset.field === name);
  const set = (name, value) => {
    const el = field(name); el.value = String(value); el.dispatchEvent(new Event("input", { bubbles: true }));
  };
  const history = (value) => { $("#history-status").value = value; $("#history-status").dispatchEvent(new Event("change")); };
  let posts = [];
  const explanations = [];
  const fetchOriginal = window.fetch;
  window.fetch = async (url, options) => {
    if (url === "/api/assess") posts.push(JSON.parse(options.body));
    if (url === "/api/sr/explain") explanations.push(JSON.parse(options.body));
    return fetchOriginal(url, options);
  };
  const submit = async () => {
    $("#btn-assess").click();
    await wait(() => !$("#btn-assess").disabled, "判定结束");
  };
  const reset = () => $("#btn-reset-form").click();
  try {
    await wait(() => field("交易ID") && SINGLE_SCHEMA && window._samples?.length === 72, "初始化");
    assert(!$("#llm-records") && !$("#btn-llm-assess"), "冗余JSON输入区或提交逻辑仍在页面中");
    document.querySelector('[data-tab="llm"]').click();
    assert($("#llm-model-select") && $("#btn-llm-save-model") && $("#llm-adapt-records"), "模型设置或白盒记录被误删");
    document.querySelector('#panel-llm [data-ov-tab="assess"]').click();
    assert($("#panel-assess").classList.contains("active"), "模型页面不能跳转到单笔判定");
    document.querySelector('[data-tab="llm"]').click();
    document.querySelector('#panel-llm [data-ov-tab="batch"]').click();
    assert($("#panel-batch").classList.contains("active"), "模型页面不能跳转到批量上传");
    document.querySelector('[data-tab="overview"]').click();
    checks.push("移除JSON输入，保留模型配置及白盒记录，单笔和批量快捷入口正常");
    await wait(() => document.querySelectorAll("#ov-table-body [data-ov-transaction]").length === 5, "风险总览初始化");
    assert($("#ov-total").textContent.includes("72"), "总览没有读取72条真实样本");
    assert(document.querySelectorAll("#ov-bars .ov-bar-row").length === 4, "风险分布没有保留项目四类等级");
    $("#ov-search").value = "NO-MATCH-TRANSACTION";
    $("#ov-search").dispatchEvent(new Event("input"));
    assert($("#ov-table-body").textContent.includes("没有符合条件"), "搜索无结果未正确处理");
    $("#ov-search").value = "";
    $("#ov-search").dispatchEvent(new Event("input"));
    assert(document.querySelectorAll("#ov-table-body [data-ov-transaction]").length === 8, "查看全部没有分页");
    document.querySelector('[data-ov-page="2"]').click();
    assert($("#ov-table-note").textContent.includes("9–16"), "总览分页错误");
    const overviewTransaction = document.querySelector("[data-ov-transaction]").dataset.ovTransaction;
    document.querySelector("[data-ov-transaction]").click();
    assert($("#ov-dialog").open && $("#ov-dialog").textContent.includes("命中规则与依据"), "交易证据弹窗未打开");
    $("[data-ov-load]").click();
    await wait(() => !$("#ov-dialog").open, "从总览载入单笔判定");
    assert(field("交易ID").value === overviewTransaction && $("#panel-assess").classList.contains("active"), "总览交易没有正确载入原有表单");
    assert(posts.length === 0, "查看总览或载入交易不应自动提交模型判定");
    document.querySelector('[data-tab="overview"]').click();
    document.querySelector('[data-ov-filter="高"]').click();
    assert($("#ov-level-filter").value === "高", "风险卡片筛选未生效");
    assert([...document.querySelectorAll("#ov-table-body .ov-risk-tag")].every(el => el.textContent === "高风险"), "高风险筛选混入其他等级");
    assert(document.documentElement.scrollWidth <= window.innerWidth, "页面存在整体横向溢出");
    await wait(() => !$("#ov-export").disabled, "刷新总览后启用导出");
    const realBlobURL = URL.createObjectURL;
    const realAnchorClick = HTMLAnchorElement.prototype.click;
    let exportedBlob;
    let exportedName;
    try {
      URL.createObjectURL = blob => { exportedBlob = blob; return "blob:overview-test"; };
      HTMLAnchorElement.prototype.click = function () { exportedName = this.download; };
      $("#ov-export").click();
      const csv = await exportedBlob.text();
      assert(exportedName.endsWith(".csv") && csv.split("\r\n").length === 73, "CSV没有导出全部72笔交易");
      assert(csv.includes("命中规则与原因") && csv.includes("处置建议"), "导出缺失解释依据");
    } finally {
      URL.createObjectURL = realBlobURL;
      HTMLAnchorElement.prototype.click = realAnchorClick;
    }
    const dashboardFetch = window.fetch;
    try {
      window.fetch = async (url, options) => {
        if (url === "/api/dashboard") throw new Error("测试断网");
        return dashboardFetch(url, options);
      };
      await RiskOverview.load();
      assert(!$("#ov-status").hidden && $("#ov-status").textContent.includes("保留上次快照"), "刷新失败没有明确保留旧快照");
      assert($("#ov-total").textContent.includes("72"), "刷新失败清除了可用快照");
      window.fetch = async (url, options) => {
        if (url !== "/api/dashboard") return dashboardFetch(url, options);
        return new Response(JSON.stringify({total:0,levels:{"高":0,"中":0,"低":0,"数据不完整":0},rules:{total:0,enabled:0},sources:{},transactions:[],snapshot_date:"",generated_at:new Date().toISOString()}), {headers:{"Content-Type":"application/json"}});
      };
      await RiskOverview.load();
      assert($("#ov-total").textContent === "0笔" && $("#ov-table-body").textContent.includes("没有符合条件"), "空数据没有正确显示");
      assert(!$("#ov-donut").style.background.includes("NaN"), "空数据环形图出现非法数值");
    } finally {
      window.fetch = dashboardFetch;
      await RiskOverview.load();
    }
    checks.push("真实总览数据、四类分布、搜索、分页、证据弹窗、载入原有单笔表单、风险筛选");
    checks.push("导出全部72条及规则依据、刷新失败保留快照、空数据展示与图表");
    document.querySelector('[data-tab="assess"]').click();
    reset();
    assert($("#assess-select").options.length === 73, "72条样本选择未保留");
    await submit();
    assert(posts.length === 0, "空表单不应提交判定");
    assert($("#assess-validation").textContent.includes("请先完善必填字段"), "缺少统一必填提示");
    assert(field("交易ID").classList.contains("field-invalid"), "必填项没有红色标记");
    checks.push("空表单阻止提交、统一提示、字段标红");

    $("#assess-select").value = window._samples[0]["交易ID"];
    $("#btn-load-sample").click();
    await wait(() => field("交易ID").value === window._samples[0]["交易ID"], "载入样本");
    assert($("#history-status").value === "已提供历史数据", "完整样本没有识别历史状态");
    assert(field("近7日入出账比").required, "完整历史场景未标为必填");
    assert(!field("客户年龄").required && !field("近7日线上交易笔数").required, "选填字段误标为必填");
    const contextTab = $('.tab-btn[data-tab="live-context"]');
    const contextPanel = $("#panel-live-context");
    assert(contextPanel.contains($("#lc-mode")) && !contextPanel.getClientRects().length, "业务页仍在展示 Live Context");
    contextTab.click();
    assert(contextPanel.getClientRects().length && contextTab.getAttribute("aria-current") === "page" &&
      $("#workspace-title").textContent === "Live Context" && $("#lc-events").getClientRects().length,
      "Live Context 未作为独立页面显示");
    assert(document.documentElement.scrollWidth <= window.innerWidth, "Live Context 页面横向溢出");
    $("#lc-mode").value = "observe";
    $('[data-tab="assess"]').click();
    await submit();
    assert($("#assess-result").textContent.includes("判定结果"), "样本判定未展示");
    assert($("#assess-result").textContent.includes("本次规则未变更"), "本地单笔判定缺少规则状态");
    assert($("#panel-assess").classList.contains("active") && !contextPanel.getClientRects().length,
      "发起单笔判定时应留在业务页");
    contextTab.click();
    await wait(() => $("#lc-dot").classList.contains("completed"), "Live Context 收到判定完成事件");
    const singleRun = $("#lc-run").value;
    const context = await api(`/api/context/${singleRun}`);
    assert(context.mode === "observe" && $("#lc-events").textContent.includes("判定完成") &&
      $("#lc-content").textContent.includes(window._samples[0]["交易ID"]), "跨页策略或执行记录未联动");
    $("#lc-mode").value = "auto";
    $('[data-tab="assess"]').click();
    checks.push("Live Context 一级导航、业务页隐藏、跨页策略和判定追踪");
    checks.push("样本选择、自动载入、动态星号、完整判定");
    const srReportResponse = await fetch("/api/sr/report");
    if (srReportResponse.ok) {
      const srReport = await srReportResponse.json();
      const checkFormulaDetails = root => {
        for (const kind of ["字段", "组合"]) {
          const expected = srReport.importance.find(part => part.kind === kind);
          if (!expected) continue;
          const name = kind === "组合" ? expected.fields.join("、") : expected.name;
          const detail = [...root.querySelectorAll(".sr-block details")].find(node =>
            node.querySelector("summary").textContent.startsWith(`${name} · ${kind} · `) &&
            node.querySelector("code")?.textContent.includes(srReport.formula.terms[expected.removed[0]].name));
          assert(detail, `缺少 ${kind} ${name} 的公式项`);
          detail.querySelector("summary").click();
          const entries = [...detail.querySelectorAll(".sr-formula-terms > li")];
          assert(detail.open && detail.textContent.includes("移除对应公式项后为") &&
            !/历史交易测试|RMSE|R²/.test(detail.textContent), "详情应显示本笔分数变化和对应公式项");
          assert(entries.length === expected.removed.length, `公式项数量不匹配 ${name}`);
          expected.removed.forEach((index, offset) => {
            const term = srReport.formula.terms[index];
            const entry = entries[offset];
            const coefficient = Number(entry.querySelector("strong").textContent.replace("−", "-"));
            assert(coefficient === Number(term.coefficient.toPrecision(8)) &&
              entry.querySelector("code").textContent.includes(term.name), `公式项或系数不匹配 ${term.name}`);
          });
        }
      };
      assert($("#assess-result .sr-block")?.textContent.includes("解释分"), "单笔没有 SR 解释分");
      assert(!$("#assess-result .sr-block").textContent.includes("拟合目标为"), "单笔判定仍显示拟合目标说明");
      await wait(() => $("#assess-result .sr-block > .sr-explain-answer")?.textContent.includes("测试解释模型"),
        "单笔判定自动解读");
      assert(document.querySelectorAll("#assess-result .sr-explain-answer").length === 1,
        "单笔解读应合为一段");
      const singleRequests = explanations.length;
      checkFormulaDetails($("#assess-result"));
      const review = $("#assess-result .sr-review");
      review.querySelector("select").value = "低";
      review.querySelector("button").click();
      await wait(() => review.querySelector("[role=status]").textContent.includes("已记录"), "SR 复核提交");
      assert(explanations.length === singleRequests, "展开字段重复调用大模型");
      document.querySelector('[data-tab="sr"]').click();
      await wait(() => $("#sr-report").textContent.includes("新规则候选回放"), "SR 报告与回放");
      assert(!$("#sr-report").textContent.includes("拟合目标为"), "SR 报告仍显示拟合目标说明");
      assert($("#sr-report").textContent.includes(`测试集 ${srReport.split.test.n} 笔`), "报告未标明测试集笔数");
      document.querySelector('[data-tab="batch"]').click();
      const precedingRequests = explanations.length;
      $("#btn-batch").click();
      await wait(() => !$("#btn-batch").disabled, "SR 内置样本批量评测");
      assert($("#panel-batch").classList.contains("active") && !contextPanel.getClientRects().length,
        "发起批量判定时应留在业务页");
      contextTab.click();
      await wait(() => $("#lc-dot").classList.contains("completed"), "Live Context 收到批量判定完成事件");
      assert($("#lc-run").selectedOptions[0].textContent.includes("批量判定"), "Live Context 未选中最新批量记录");
      $("#lc-run").value = singleRun;
      $("#lc-run").dispatchEvent(new Event("change"));
      assert($("#lc-content").textContent.includes(window._samples[0]["交易ID"]), "无法重新查看单笔记录");
      $('[data-tab="batch"]').click();
      assert(!$("#sr-batch").hidden && $("#sr-batch").textContent.includes("测试集移除对照"), "批量没有 SR 排行");
      assert(!$("#sr-batch").textContent.includes("拟合目标为"), "批量排行仍显示拟合目标说明");
      await wait(() => $("#sr-batch > .sr-explain-answer")?.textContent.includes("这批 72 笔"),
        "批量判定自动解读");
      assert(explanations.length === precedingRequests + 1, "批量结果中折叠的交易提前请求了解读");
      $("#batch-tbody tr:first-child td:last-child").click();
      const batchDetail = $("#batch-tbody tr:nth-child(2) td");
      assert(!batchDetail.hidden && batchDetail.querySelector(".sr-block"), "批量没有逐笔 SR 详情");
      assert(!batchDetail.querySelector(".sr-block").textContent.includes("拟合目标为"), "批量逐笔详情仍显示拟合目标说明");
      checkFormulaDetails(batchDetail);
      assert(!batchDetail.querySelector(".sr-explain-answer") && explanations.length === precedingRequests + 1,
        "展开批量交易重复生成解读");
      document.querySelector('[data-tab="assess"]').click();
      checks.push("SR 单笔和批量各一段总览、字段及逐笔计算详情、复核提交、测试集对照和候选回放");
    }

    reset();
    const fresh = {"交易ID":"BROWSER-NEW-TXN","客户ID":"BROWSER-NEW-CUSTOMER",
      "交易金额":100,"交易时间":"2026-11-05 14:30:00","发卡距今天数":180,
      "卡片状态":"正常","交易渠道":"线下POS","是否高风险MCC":"否",
      "是否跨区域":"否","是否夜间交易":"否","手机号可用标识":1,
      "近7日夜间交易笔数":0,"近30日夜间交易笔数":0,"近30日线上交易笔数":0,
      "近7日跨区域笔数":0,"近30日跨区域笔数":0,"近7日高风险MCC笔数":0,"近7日入出账比":0};
    Object.entries(fresh).forEach(([name, value]) => set(name, value));
    history("已提供历史数据");
    assert(field("卡片状态").required, "老卡应要求填写卡片状态");
    set("发卡距今天数", 1);
    assert(!field("卡片状态").required, "新开卡的卡片状态应动态选填");
    set("发卡距今天数", 180);
    $("#btn-add-custom").click();
    const row = document.querySelector("#custom-fields .custom-row");
    row.querySelector(".c-key").value = "设备指纹"; row.querySelector(".c-val").value = "BROWSER-DEVICE";
    await submit();
    assert($("#assess-select").value === "", "手动输入应无需选择样本");
    assert($("#assess-result").textContent.includes("BROWSER-NEW-TXN"), "新ID无法判定");
    assert($("#assess-result").textContent.includes("72条已知样本"), "结果没有展示实际使用的已知样本参考库");
    assert(!$("#assess-result").textContent.includes("数据不完整"), "选填为空导致不完整");
    assert(posts.at(-1).fields["设备指纹"] === "BROWSER-DEVICE", "自定义字段未传递");
    assert(!posts.at(-1).fields["模拟标签"], "不应带入预设标签");
    checks.push("全新ID、选填全空、分类输入、自定义字段和正常风险判定");

    const beforeInvalid = posts.length;
    set("交易时间", "2026-02-30 10:00:00");
    await submit();
    assert(posts.length === beforeInvalid && field("交易时间").classList.contains("field-invalid"), "非法日期未被前端阻止");
    set("交易时间", fresh["交易时间"]); set("近7日夜间交易笔数", 0.5);
    await submit();
    assert(posts.length === beforeInvalid && field("近7日夜间交易笔数").classList.contains("field-invalid"), "小数笔数未被阻止");
    set("近7日夜间交易笔数", 0); set("近7日入出账比", "");
    await submit();
    assert(posts.length === beforeInvalid && field("近7日入出账比").classList.contains("field-invalid"), "场景必填缺失未被阻止");
    checks.push("非法日期、非法笔数、场景必填缺失均阻止提交");

    history("未提供历史数据");
    assert(!field("近7日入出账比").required, "未提供历史场景不应强制虚填比值");
    await submit();
    assert($("#assess-result").textContent.includes("数据不完整"), "缺失历史被错误评分");
    assert($("#assess-result").textContent.includes("尚未评估"), "缺少未评估规则说明");
    checks.push("历史未提供返回数据不完整及未评估规则");

    history("无历史记录");
    await submit();
    assert($("#assess-result").textContent.includes("无历史记录"), "没有区分无历史记录");
    assert($("#assess-result").textContent.includes("无法计算"), "无历史时不应虚构入出账比");
    checks.push("无历史记录与零风险明确区分");
    set("近7日入出账比", 0);
    const beforeConflict = posts.length;
    await submit();
    assert(posts.length === beforeConflict, "无历史却提供比值的矛盾输入未被阻止");
    checks.push("矛盾历史状态校验");

    reset();
    assert(!$("#assess-result").textContent && !field("交易ID").value && !$("#assess-select").value,
      "清空表单未同步清除样本选择和旧结果");
    checks.push("清空表单、样本选择和旧结果");
    await api("/_test_batch_reference", {method:"POST"});
    document.querySelector('[data-tab="batch"]').click();
    $("#btn-batch").click();
    await wait(() => !$("#btn-batch").disabled, "200笔判定及规则自适配");
    const firstBatchRow = $("#batch-tbody").firstElementChild;
    assert(firstBatchRow.children.length === 13, "批量表头与列数不一致");
    assert(firstBatchRow.children[3].textContent === "高", "没有独立显示模型参考等级");
    assert(firstBatchRow.children[5].textContent === "中", "没有保留更新前规则等级");
    assert(firstBatchRow.children[6].textContent === "高", "最终结果未按更新后规则重算");
    const checkRuleNotice = root => {
      const notice = root.textContent;
      for (const expected of ["规则已更新", "P2_NIGHT", "8 → 7", "分析样本 200 笔", "本批参考一致率",
        "已知样本回归：72 笔", "BATCH-NEW-0000 · 近7日夜间交易笔数 7", "规则等级 中 → 高 · 参考结论 电诈风险",
        "依据样本总数", "依据样本共 200 笔，当前展示 5 笔"]) {
        assert(notice.includes(expected), `规则变更说明缺少 ${expected}`);
      }
      assert(root.querySelectorAll(".adapt-summary-table .hit-list li").length === 5, "主表展示的依据样本超过 5 笔");
      const details = root.querySelector(".adapt-evidence");
      details.querySelector("summary").click();
      const evidence = details.querySelectorAll("tbody tr");
      assert(details.open && evidence.length === 200, "全部依据样本未完整展开");
      assert(evidence[199].cells[0].textContent === "BATCH-NEW-0199" && evidence[199].cells[2].textContent === "7",
        "未完整展示末笔依据样本和字段值");
    };
    checkRuleNotice($("#batch-status"));
    contextTab.click();
    await wait(() => $("#lc-dot").classList.contains("completed"), "Live Context 收到规则更新");
    checkRuleNotice($("#lc-rule-update"));
    $("#lc-view").dispatchEvent(new Event("change"));
    assert($("#lc-rule-update .adapt-evidence").open, "切换上下文视图时依据样本清单被收起");
    const changedRun = await api(`/api/context/${$("#lc-run").value}`);
    const olderBatch = changedRun.batches.runtime.rule_update;
    delete olderBatch.adjustments[0].all_evidence_details;
    const olderNotice = document.createElement("div");
    olderNotice.innerHTML = renderAdaptBatchHtml(olderBatch);
    assert(olderNotice.textContent.includes("依据样本共 200 笔，当前展示 5 笔") &&
      olderNotice.textContent.includes("历史记录仅保存了 5 笔样本明细") && !olderNotice.querySelector(".adapt-evidence"),
      "历史批次没有正确说明已保存的依据样本范围");
    assert($("#lc-events").textContent.includes("规则集已更新"), "执行过程未标注规则已更新");
    $("#lc-run").value = singleRun;
    $("#lc-run").dispatchEvent(new Event("change"));
    assert(!$("#lc-rule-update").textContent, "切换到未变更的判定时仍显示其他判定的变更内容");
    $('[data-tab="batch"]').click();
    checks.push("200笔触发规则更新，批量结果及 Live Context 展示字段样本与72笔回归保护");
    const uploadRows = async rows => {
      const columns = Object.keys(rows[0]);
      const cell = value => '"' + String(value ?? "").replace(/"/g, '""') + '"';
      const csv = [columns, ...rows.map(row => columns.map(key => row[key]))].map(row => row.map(cell).join(",")).join("\r\n");
      const transfer = new DataTransfer();
      transfer.items.add(new File([csv], "overview-upload.csv", {type:"text/csv"}));
      $("#import-file").files = transfer.files;
      $("#btn-import").click();
      await wait(() => !$("#btn-import").disabled, "上传并自动刷新总览");
      assert($("#import-status").textContent.includes("已同步风险总览"), "上传成功没有同步提示：" + $("#import-status").textContent);
    };
    const uploadedOne = {...fresh, "交易ID":"BROWSER-UPLOAD/1", "交易金额":100};
    const uploadedTwo = {...fresh, "交易ID":"BROWSER-UPLOAD/2", "交易金额":200};
    await uploadRows([uploadedOne, uploadedTwo]);
    assert($("#import-status").textContent.includes("本次规则未变更"), "导入结果缺少规则状态");
    assert($("#panel-batch").classList.contains("active") && !contextPanel.getClientRects().length,
      "发起导入判定时应留在业务页");
    contextTab.click();
    await wait(() => $("#lc-dot").classList.contains("completed"), "Live Context 收到导入判定完成事件");
    assert($("#lc-run").selectedOptions[0].textContent.includes("导入判定") &&
      $("#lc-content").textContent.includes(uploadedOne["交易ID"]), "导入判定记录未同步到 Live Context");
    $('[data-tab="batch"]').click();
    checks.push("Live Context 导入判定记录联动");
    assert($("#ov-total").textContent === "74笔" && $("#ov-nav-count").textContent === "74", "上传后统计没有自动增加到74");
    assert($("#ov-total-note").textContent.includes("上传 2 笔"), "没有标明上传交易数");
    assert($("#eval-total").textContent === "74" && $("#eval-baseline-count").textContent === "72" && $("#eval-imported-count").textContent === "2", "上传后评估数量没有自动更新");
    assert($("#eval-unlabeled-count").textContent === "2" && $("#eval-labeled-count").textContent === "0", "无标签上传被当作已标注");
    assert($("#evaluate-upload").textContent.includes("暂无可对照标签") && !$("#evaluate-upload .m-rate"), "无标签上传不应显示一致率");
    const fixedBaselineRates = [...document.querySelectorAll("#evaluate-baseline .m-rate")].map(el => el.textContent).join(",");
    await uploadRows([{...uploadedOne, "交易金额":5678}]);
    assert($("#ov-total").textContent === "74笔", "重复上传导致总数增加");
    assert($("#import-status").textContent.includes("新增 0 笔，更新 1 笔"), "重复上传没有报告更新数");
    document.querySelector('[data-tab="overview"]').click();
    await wait(() => !$("#ov-refresh").disabled, "重新进入总览");
    $("#ov-level-filter").value = "all";
    $("#ov-search").value = "BROWSER-UPLOAD/1";
    $("#ov-search").dispatchEvent(new Event("input"));
    assert(document.querySelectorAll("#ov-table-body [data-ov-transaction]").length === 1, "上传交易没有加入搜索或重复计数");
    document.querySelector('[data-ov-transaction="BROWSER-UPLOAD/1"]').click();
    assert($("#ov-dialog").textContent.includes("5,678.00") && $("#ov-dialog").textContent.includes("批量上传"), "交易详情未显示更新后的数据");
    $("[data-ov-load]").click();
    await wait(() => !$("#ov-dialog").open, "上传交易载入单笔判定");
    assert(field("交易ID").value === "BROWSER-UPLOAD/1" && field("交易金额").value === "5678", "上传交易没有载入最新字段");
    await RiskOverview.load();
    try {
      URL.createObjectURL = blob => { exportedBlob = blob; return "blob:upload-export"; };
      HTMLAnchorElement.prototype.click = function () { exportedName = this.download; };
      $("#ov-export").click();
      const csv = await exportedBlob.text();
      assert(csv.split("\r\n").length === 75 && csv.includes("BROWSER-UPLOAD/1") && csv.includes("5678"), "导出没有包含更新后的上传交易");
    } finally {
      URL.createObjectURL = realBlobURL;
      HTMLAnchorElement.prototype.click = realAnchorClick;
    }
    checks.push("上传后总数自动累计、重复ID更新、上传交易搜索和详情、载入单笔及完整导出");
    document.querySelector('[data-tab="batch"]').click();
    await uploadRows([{...uploadedOne, "交易金额":5678, "模拟风险等级":"高"}]);
    document.querySelector('[data-tab="evaluate"]').click();
    await wait(() => !$("#btn-evaluate").disabled, "进入评估页面自动刷新");
    assert($("#eval-total").textContent === "74" && $("#eval-imported-count").textContent === "2", "更新标签后重复计算上传笔数");
    assert($("#eval-labeled-count").textContent === "1" && $("#eval-unlabeled-count").textContent === "1", "带标签上传没有单独参与评估");
    assert(document.querySelectorAll("#evaluate-upload .m-rate").length === 1, "缺失其他参考值却生成了一致率");
    assert($("#evaluate-upload").textContent.includes("缺少该项有效参考值"), "缺失参考值没有说明");
    assert([...document.querySelectorAll("#evaluate-baseline .m-rate")].map(el => el.textContent).join(",") === fixedBaselineRates, "上传修改了固定基准回测");
    assert($("#panel-evaluate").textContent.includes("不代表 DeepSeek 等大模型的实测准确率"), "没有说明本地一致率的含义");
    const evalFetch = window.fetch;
    try {
      window.fetch = async (url, options) => {
        if (url === "/api/evaluate") throw new Error("测试评估断网");
        return evalFetch(url, options);
      };
      await loadEvaluate();
      assert($("#evaluate-result").textContent.includes("评估失败") && !$("#btn-evaluate").disabled, "评估失败没有提示或不能重试");
    } finally {
      window.fetch = evalFetch;
      await loadEvaluate();
    }
    assert($("#eval-total").textContent === "74", "评估重试未恢复最新统计");
    checks.push("评估按总量/固定基准/上传分组、无标签不计算一致率、缺失参考值分母、上传自动刷新、错误重试");
    document.querySelector('[data-tab="rules"]').click();
    const beforeSave = await api("/api/rules_meta");
    const nightThreshold = document.querySelector('[data-rule-id="P2_NIGHT"] [data-pkey="night_7d"]');
    nightThreshold.value = "99";
    $("#btn-save-rules").click();
    await wait(() => !$("#btn-save-rules").disabled, "保存全部规则并刷新");
    const afterSave = await api("/api/rules_meta");
    const savedRules = await api("/api/rules");
    assert(savedRules.find(rule => rule.rule_id === "P2_NIGHT").params.night_7d === 99, "规则修改没有实际生效");
    assert(afterSave.version !== beforeSave.version && $("#rule-badge").textContent.includes(afterSave.version), "规则保存后版本没有同步");
    checks.push("规则管理整体保存、阈值生效和版本同步");
    const out = document.createElement("pre"); out.id = "browser-test-results";
    out.textContent = JSON.stringify({ ok: true, checks }); document.body.prepend(out);
  } catch (error) {
    const out = document.createElement("pre"); out.id = "browser-test-results";
    out.textContent = JSON.stringify({ ok: false, checks, error: error.stack }); document.body.prepend(out);
  }
})();
