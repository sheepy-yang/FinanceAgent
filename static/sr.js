/* Render the evidence computed by the local SR service. */

const SRView = (() => {
  const number = value => Number.isFinite(value) ? value.toFixed(3) : "—";
  const delta = value => Number.isFinite(value) && value > 0 ? "+" + number(value) : number(value);
  const title = item => item.kind === "组合" ? item.fields.join("、") : item.name;
  const parameter = value => String(Number(value.toPrecision(8))).replace(/^-/, "−");

  function formulaTerm(term) {
    const sign = term.center < 0 ? "+" : "−";
    return `<code>${parameter(term.coefficient)} × (${esc(term.name)} ${sign} ${parameter(Math.abs(term.center))}) ÷ ${parameter(term.scale)}</code>`;
  }

  function impactFormula(part, formulaTerms) {
    const terms = (part.term_indices || []).map(index => formulaTerms[index]).filter(Boolean);
    if (!terms.length) return "";
    return `<p>在公式中的写法</p><ul class="sr-formula-terms">
      ${terms.map(term => `<li>系数 <strong>${parameter(term.coefficient)}</strong>${formulaTerm(term)}</li>`).join("")}
    </ul>`;
  }

  function evidence(item) {
    const test = item.evidence || item.test;
    if (!test || test.delta_rmse == null) return "测试集样本不足";
    const strength = test.interval?.[0] > 0 ? "观察到额外解释力"
      : test.interval?.[1] < 0 ? "移除后拟合误差下降" : "额外解释力证据有限";
    return `<span>${strength} · ${test.full.n} 笔</span><br>
      <small>完整 → 移除 · RMSE ${number(test.full.rmse)} → ${number(test.removed.rmse)} · R² ${number(test.full.r2)} → ${number(test.removed.r2)}</small>`;
  }

  function explanationPanel(token) {
    return token ? `<div class="sr-explain-answer" data-sr-explanation="${esc(token)}" role="status" hidden></div>` : "";
  }

  function transaction(item, {showExplanation = true, formulaTerms = item?.formula_terms || []} = {}) {
    if (!item) return "";
    const result = item.status === "ready"
      ? `<p>解释分 <strong>${number(item.score)}</strong> · 估计${esc(item.estimated_grade)}风险</p>
         ${showExplanation ? explanationPanel(item.explanation_token) : ""}
         ${item.impacts.map(part => `<details>
           <summary>${esc(title(part))} · ${part.kind === "组合" ? "组合" : "字段"} · <strong>${delta(part.delta)}</strong></summary>
           <p>${Object.entries(part.inputs).map(([key, value]) => `${esc(key)} ${esc(value)}`).join(" · ")}</p>
           <p>本笔公式分数为 ${number(item.score)}，移除对应公式项后为 ${number(part.without)}。</p>
           ${impactFormula(part, formulaTerms)}
         </details>`).join("")}`
      : `<p>${esc(item.reason)}</p>`;
    const form = item.review_token ? `<form class="sr-review">
      <input type="hidden" name="token" value="${esc(item.review_token)}">
      <label>复核等级
        <select name="grade" required><option value="">请选择</option>
          <option value="低">低风险</option><option value="中">中风险</option><option value="高">高风险</option>
        </select>
      </label>
      <button type="submit" class="btn secondary">记录复核并检查候选</button>
      <p role="status" class="sr-review-status"></p>
    </form>` : "";
    return `<section class="sr-block"><h4>SR 字段影响</h4>${result}
      ${item.review_suggestion ? `<p><b>建议人工复核</b> · ${esc(item.review_suggestion)}</p>` : ""}${form}</section>`;
  }

  function ranking(items) {
    return `<div class="sr-scroll"><table>
      <thead><tr><th>字段或组合</th><th>本批平均分差</th><th>本批生效笔数</th><th>测试集移除对照</th></tr></thead>
      <tbody>${items.map(item => `<tr><td><details><summary>${esc(title(item))}</summary>
        <p>${esc(item.name)}</p><p>${item.examples.map(([id, diff]) => `${esc(id)} · ${delta(diff)}`).join("<br>")}</p>
      </details></td><td>${number(item.average)}</td><td>${item.up + item.down}<br><small>推高 ${item.up} · 压低 ${item.down}</small></td>
      <td>${evidence(item)}</td></tr>`).join("")}</tbody></table></div>`;
  }

  function batch(summary) {
    const node = document.getElementById("sr-batch");
    node.hidden = !summary;
    if (!summary) return;
    node.innerHTML = `<h3>本批字段与组合排行</h3><p>可计算 ${summary.scored}/${summary.total} 笔 · 按绝对分差平均值排序</p>
      ${explanationPanel(summary.explanation_token)}
      ${summary.items.length ? ranking(summary.items) : "<p>本批没有可汇总的字段影响。</p>"}`;
    explainAutomatically(node);
  }

  async function report() {
    const node = document.getElementById("sr-report");
    try {
      const data = await api("/api/sr/report");
      const replay = data.replay;
      const termNumber = data.formula.terms.length;
      const searched = Object.values(data.search).reduce((n, family) => n + family.generated, 0);
      const metrics = data.metrics;
      const usesAdditive = data.selected_formula === "additive";
      const primaryName = usesAdditive ? "单字段加性" : "含字段组合";
      const comparisonName = usesAdditive ? "含字段组合" : "单字段加性";
      const comparison = data.alternatives[usesAdditive ? "with_combination" : "additive"]?.metrics;
      const split = data.split;
      const replayRows = Object.entries(replay.comparison);
      node.innerHTML = `<p>训练集 ${split.train.n} 笔 · 验证集 ${split.validation.n} 笔 · 测试集 ${split.test.n} 笔</p>
        <p>已搜索 ${searched.toLocaleString()} 个表达式 · 公式保留 ${termNumber} 项</p>
        <p>当前公式（${primaryName}）· 测试集等级一致 ${metrics.correct}/${metrics.n} · RMSE ${number(metrics.rmse)} · R² ${number(metrics.r2)}</p>
        ${comparison ? `<p>${comparisonName}对照 · 测试集等级一致 ${comparison.correct}/${comparison.n} · RMSE ${number(comparison.rmse)} · R² ${number(comparison.r2)}</p>` : ""}
        <h4>${usesAdditive ? "字段重要性" : "字段与组合重要性"}</h4>
        <ol>${data.importance.map(item => `<li><details><summary>${esc(title(item))} · 移除后 RMSE ${delta(item.test.delta_rmse)}</summary>
          ${item.kind === "组合" ? `<p><code>${esc(item.name)}</code></p>` : ""}<p>${evidence(item)}</p></details></li>`).join("")}</ol>
        <details><summary>查看公式和搜索范围</summary>
          <p>解释分 = sigmoid(固定项 + 所有公式项)</p><p>固定项 ${number(data.formula.intercept)} · 等级门槛 ${data.formula.thresholds.map(number).join("、")}</p>
          <ul>${data.formula.terms.map(term => `<li>${formulaTerm(term)}</li>`).join("")}</ul>
          <ul>${Object.entries(data.search).map(([name, family]) => `<li>${esc(name)} · 搜索 ${family.generated} · 有效 ${family.eligible || 0} · 入选 ${family.included || 0}</li>`).join("")}</ul>
          <details><summary>字段筛选清单</summary><ul>${Object.entries(data.inventory).map(([field, status]) => `<li>${esc(field)} · ${esc(status)}</li>`).join("")}</ul></details>
        </details>
        <h4>新规则候选回放</h4>
        <p>规则 v${esc(replay.rules)} · 已匹配 ${replay.matched} 笔模拟交易与历史评分 · 测试集复核预算 ${replay.budget} 笔</p>
        <div class="sr-scroll"><table><thead><tr><th>复核条件</th><th>送审笔数</th><th>参考高风险</th><th>参考中风险</th><th>参考低风险</th></tr></thead>
          <tbody>${replayRows.map(([kind, row]) => `<tr><td>${({baseline:"原 Agent", single:"单字段", sr:"字段组合"})[kind]}
            ${row.policy ? `<details><summary>查看条件</summary><code>${esc(row.policy.name)} ${row.policy.direction > 0 ? "≥" : "≤"} ${number(row.policy.threshold * row.policy.direction)}</code></details>` : ""}</td>
            <td>${row.reviews}</td><td>${row.high}</td><td>${row.medium}</td><td>${row.low}</td></tr>`).join("")}</tbody></table></div>
        ${replay.matched_budget?.single && replay.matched_budget?.sr ? `<p>按相同复核名额排序时，单字段找到 ${replay.matched_budget.single.high + replay.matched_budget.single.medium} 笔参考中高风险，组合找到 ${replay.matched_budget.sr.high + replay.matched_budget.sr.medium} 笔。</p>` : ""}
        <p><b>${replay.passed ? "候选通过" : "候选继续观察"}</b> ${esc(replay.reasons.join(" · "))}</p>`;
    } catch (error) {
      node.textContent = error.message;
    }
  }

  async function requestExplanation(answer) {
    if (answer.hasAttribute("data-sr-requested")) return;
    answer.setAttribute("data-sr-requested", "");
    answer.hidden = false;
    answer.textContent = "正在生成解释…";
    try {
      const data = await api("/api/sr/explain", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({token: answer.dataset.srExplanation})
      });
      const source = document.createElement("small");
      source.textContent = "大模型解读 · " + data.model;
      answer.replaceChildren(document.createTextNode(data.explanation), source);
    } catch (error) {
      answer.textContent = error.message;
      answer.removeAttribute("data-sr-requested");
    }
  }

  function explainAutomatically(root) {
    const answer = root.querySelector(".sr-explain-answer");
    if (answer) requestExplanation(answer);
  }

  document.addEventListener("submit", async event => {
    const form = event.target.closest(".sr-review");
    if (!form) return;
    event.preventDefault();
    const status = form.querySelector(".sr-review-status");
    const button = form.querySelector("button");
    button.disabled = true;
    try {
      const data = await api("/api/sr/review", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify(Object.fromEntries(new FormData(form)))
      });
      const validation = data.validation;
      status.textContent = `已记录${data.different ? "。复核与原判有分歧" : ""}。本笔${validation.triggered ? "满足" : "未满足"}候选条件。测试集回放状态为${validation.status}。`;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  return {transaction, batch, report, explainAutomatically};
})();
