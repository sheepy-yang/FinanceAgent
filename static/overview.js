/* Dashboard presentation only. All assessment results come from the existing Python Agent. */
(() => {
  "use strict";
  const paths = {
    shield:"M12 3 3.5 6.5v5.8c0 4.3 3.6 7.1 8.5 9.2 4.9-2.1 8.5-4.9 8.5-9.2V6.5L12 3Z|m8 12 2.7 2.7L16.5 9",
    grid:"M3 3h7v7H3z|M14 3h7v7h-7z|M3 14h7v7H3z|M14 14h7v7h-7z",
    search:"M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
    list:"M8 5h13M8 12h13M8 19h13|M3 5h.01M3 12h.01M3 19h.01",
    sparkles:"m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5L12 3Z|M20 3v4M18 5h4",
    sliders:"M4 4v7M4 15v5M12 4v3M12 11v9M20 4v11M20 19v1|M1 11h6M9 7h6M17 15h6",
    chart:"M4 3v17h17M8 15l4-5 4 2 5-7",
    settings:"M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z|m9 3-1 3-3 1-2 3 2 2-1 3 2 3h3l2 3 3-1 1-3 3-1 1-3-2-2 1-3-2-3h-3l-1-2Z",
    building:"M4 21V5l8-2v18M12 8h8v13M2 21h20M7 7h2M7 11h2M7 15h2M16 12h1M16 16h1",
    calendar:"M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM7 3v4M17 3v4M3 11h18",
    refresh:"M21 5v5h-5M3 19v-5h5M20 10a8 8 0 0 0-13-6L3 8M4 14a8 8 0 0 0 13 6l4-4",
    download:"M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
    transactions:"M4 6h16M16 2l4 4-4 4M20 18H4m4-4-4 4 4 4",
    alert:"m12 3 10 18H2L12 3Z|M12 9v5M12 17h.01",
    checkCircle:"M21 11v1a9 9 0 1 1-5.3-8.2|m8 11 4 4 9-9",
    database:"M20 6c0 2.2-3.6 4-8 4S4 8.2 4 6s3.6-4 8-4 8 1.8 8 4ZM4 6v12c0 2.2 3.6 4 8 4s8-1.8 8-4V6M4 12c0 2.2 3.6 4 8 4s8-1.8 8-4",
    file:"M14 2H5v20h14V7l-5-5ZM14 2v6h5M8 12h8M8 16h6",
    info:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 11v6M12 7h.01",
    arrow:"M4 12h16m-5-5 5 5-5 5",
    chevron:"m9 5 7 7-7 7",
    close:"m6 6 12 12M6 18 18 6",
  };
  const $ = s => document.querySelector(s);
  const e = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const icon = name => `<svg class="ov-icon" viewBox="0 0 24 24" aria-hidden="true">${(paths[name] || paths.file).split("|").map(d => `<path d="${d}"/>`).join("")}</svg>`;
  const levels = ["低", "中", "高", "数据不完整"];
  const colors = {"低":"#799482", "中":"#c19a54", "高":"#c7000b", "数据不完整":"#9da4ad"};
  const rank = {"高":3, "数据不完整":2, "中":1, "低":0};
  const label = level => level === "数据不完整" ? level : `${level}风险`;
  const riskClass = level => ({"高":"high", "中":"mid", "低":"low"}[level] || "unknown");
  const tag = level => `<span class="ov-risk-tag ov-risk-${riskClass(level)}">${e(label(level))}</span>`;
  const numeric = value => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value)) ? Number(value) : null;
  const score = value => numeric(value) === null ? "暂不可用" : Number(value).toFixed(4);
  const percent = (v, n) => n ? `${(v / n * 100).toFixed(1)}%` : "0.0%";
  const amount = tx => {
    const value = numeric(tx.amount);
    if (value === null) return "未提供";
    const currency = tx.currency || "CNY";
    const symbol = {CNY:"¥", RMB:"¥", "人民币":"¥", USD:"$", EUR:"€", HKD:"HK$", JPY:"JP¥"}[currency] || `${currency} `;
    return symbol + value.toLocaleString("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2});
  };
  const state = {data:null, page:1, pageSize:8, all:false, busy:false};
  function hydrate(root = document) {
    root.querySelectorAll("[data-ov-icon]").forEach(el => { el.outerHTML = icon(el.dataset.ovIcon); });
  }
  function switchTab(tab) { document.querySelector(`.tab-btn[data-tab="${tab}"]`)?.click(); }
  function setValue(id, value, unit) { $(id).innerHTML = `${e(value)}<small>${e(unit)}</small>`; }
  function render() {
    const d = state.data;
    setValue("#ov-total", d.total, "笔");
    $("#ov-total-note").textContent = `内置 ${d.sample_count ?? d.total} 笔 · 上传 ${d.imported_count ?? 0} 笔 · 已去重`;
    setValue("#ov-high", d.levels["高"] || 0, "笔");
    setValue("#ov-attention", (d.levels["中"] || 0) + (d.levels["数据不完整"] || 0), "笔");
    setValue("#ov-enabled", d.rules.enabled, "条");
    $("#ov-high-note").textContent = `占全部交易 ${percent(d.levels["高"] || 0, d.total)}`;
    $("#ov-attention-note").textContent = `中风险 ${d.levels["中"] || 0} · 数据不完整 ${d.levels["数据不完整"] || 0}`;
    $("#ov-rule-note").textContent = `规则总数 ${d.rules.total} · 停用 ${d.rules.total - d.rules.enabled}`;
    $("#ov-nav-count").textContent = d.total;
    $("#ov-high-badge").textContent = `${d.levels["高"] || 0} 笔高风险`;
    $("#ov-donut-total").textContent = d.total;
    $("#ov-snapshot").innerHTML = `${icon("calendar")}数据快照 ${e(d.snapshot_date || "暂无样本")}`;
    const generated = new Date(d.generated_at);
    $("#ov-computed-at").textContent = `计算于 ${generated.toLocaleString("zh-CN", {timeZone:"Asia/Shanghai", hour12:false})}`;
    const max = Math.max(1, ...levels.map(l => d.levels[l] || 0));
    $("#ov-bars").innerHTML = levels.map(l => `<button class="ov-bar-row" data-ov-filter="${e(l)}" aria-label="筛选${e(label(l))}，${d.levels[l] || 0}笔"><span>${e(label(l))}</span><span class="ov-bar-track"><span style="width:${(d.levels[l] || 0) / max * 100}%;background:${colors[l]}"></span></span><b>${d.levels[l] || 0}</b></button>`).join("");
    let cursor = 0;
    const stops = levels.map(l => { const start = cursor; cursor += d.total ? (d.levels[l] || 0) / d.total * 100 : 0; return `${colors[l]} ${start}% ${cursor}%`; });
    $("#ov-donut").style.background = d.total ? `conic-gradient(${stops.join(",")})` : "#f1f5f5";
    $("#ov-donut").setAttribute("aria-label", levels.map(l => `${label(l)}${d.levels[l] || 0}笔`).join("，"));
    renderTable();
  }
  function filteredRows() {
    if (!state.data) return [];
    const query = $("#ov-search").value.trim().toLowerCase();
    const level = $("#ov-level-filter").value;
    return state.data.transactions.filter(tx => {
      const matchesLevel = level === "all" || (level === "attention" ? ["中", "数据不完整"].includes(tx.level) : tx.level === level);
      return matchesLevel && [tx.id, tx.customer_id, tx.city, tx.channel, tx.label].join(" ").toLowerCase().includes(query);
    }).sort((a, b) => (rank[b.level] ?? -1) - (rank[a.level] ?? -1) || (numeric(b.score) ?? -1) - (numeric(a.score) ?? -1) || a.id.localeCompare(b.id));
  }
  function renderTable() {
    const rows = filteredRows();
    const size = state.all ? state.pageSize : 5;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.page = Math.min(state.page, pages);
    const offset = state.all ? (state.page - 1) * size : 0;
    const shown = rows.slice(offset, offset + size);
    $("#ov-table-body").innerHTML = shown.length ? shown.map(tx => `<tr>
      <td><div class="ov-customer"><span class="ov-customer-icon">${icon("transactions")}</span><div><b>${e(tx.customer_id || "未提供客户编号")}</b><span class="ov-secondary">${e(tx.id)}</span></div></div></td>
      <td><span class="ov-amount">${e(amount(tx))}</span><span class="ov-secondary">${e(tx.channel || "未提供渠道")}</span></td>
      <td>${e(tx.city || "未提供")}<span class="ov-secondary">${e(tx.label || tx.disposal)}</span></td>
      <td>${tag(tx.level)}</td><td><span class="ov-score">${score(tx.score)}<i aria-hidden="true"><span style="width:${Math.max(0, Math.min(1, numeric(tx.score) || 0)) * 100}%;background:${colors[tx.level] || colors["数据不完整"]}"></span></i></span></td>
      <td><span class="ov-hits">${e(tx.hit_count)} 条</span></td><td><button class="ov-text-btn" data-ov-transaction="${e(tx.id)}" aria-label="查看交易 ${e(tx.id)}">查看${icon("chevron")}</button></td></tr>`).join("") : '<tr><td colspan="7" class="ov-empty">没有符合条件的交易，请调整关键词或风险等级。</td></tr>';
    $("#ov-filter-count").textContent = `${rows.length} 笔交易`;
    $("#ov-table-note").textContent = `监测交易共 ${state.data.total} 笔 · ${rows.length ? `显示 ${offset + 1}–${offset + shown.length} / ${rows.length} 笔` : "无匹配结果"}`;
    $("#ov-pagination").innerHTML = state.all && rows.length > size ? `<button data-ov-page="${state.page - 1}" ${state.page === 1 ? "disabled" : ""} aria-label="上一页">‹</button><span>${state.page} / ${pages}</span><button data-ov-page="${state.page + 1}" ${state.page === pages ? "disabled" : ""} aria-label="下一页">›</button>` : "";
    $("#ov-show-all").innerHTML = `${state.all ? "收起列表" : "查看全部"}${icon("arrow")}`;
  }
  async function load() {
    if (state.busy) return;
    state.busy = true;
    $("#ov-refresh").disabled = true;
    $("#ov-export").disabled = true;
    $("#ov-stats").setAttribute("aria-busy", "true");
    const status = $("#ov-status");
    status.hidden = false;
    status.classList.remove("ov-error");
    status.textContent = state.data ? "正在按当前规则刷新数据…" : "正在读取监测交易并按当前规则计算风险…";
    try {
      const response = await fetch("/api/dashboard", {cache:"no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      state.data = await response.json();
      render();
      status.hidden = true;
    } catch (err) {
      status.classList.add("ov-error");
      status.textContent = `总览加载失败：${err.message}。${state.data ? "当前保留上次快照；" : ""}请点击“刷新数据”重试。`;
      if (!state.data) $("#ov-table-body").innerHTML = '<tr><td colspan="7" class="ov-empty">暂时无法加载交易，请刷新重试。</td></tr>';
    } finally {
      state.busy = false;
      $("#ov-refresh").disabled = false;
      $("#ov-export").disabled = !state.data;
      $("#ov-stats").setAttribute("aria-busy", "false");
    }
  }
  function openTransaction(id) {
    const tx = state.data?.transactions.find(t => t.id === id);
    if (!tx) return;
    const dialog = $("#ov-dialog");
    dialog.innerHTML = `<div class="ov-dialog-head"><div><h2 id="ov-dialog-title">交易风险研判</h2><span class="ov-secondary">${e(tx.id)} · ${e(tx.customer_id)}</span></div><button class="ov-close" data-ov-close aria-label="关闭详情">${icon("close")}</button></div>
      <div class="ov-dialog-body"><dl class="ov-detail-meta"><div><dt>风险等级</dt><dd>${tag(tx.level)}</dd></div><div><dt>模型风险分</dt><dd>${score(tx.score)}</dd></div><div><dt>交易金额</dt><dd>${e(amount(tx))}</dd></div><div><dt>交易时间</dt><dd>${e(tx.time || "未提供")}</dd></div><div><dt>交易地区 / 渠道</dt><dd>${e(tx.city || "未提供")} / ${e(tx.channel || "未提供")}</dd></div><div><dt>样本来源</dt><dd>${e(tx.source)}</dd></div></dl>
      <h3>处置建议</h3><div class="ov-detail-note">${e(tx.disposal || "暂无建议")}<br>${e(tx.summary)}</div>
      <h3>命中规则与依据 <span class="ov-count-badge">风险命中 ${e(tx.hit_count)} 条</span></h3>
      ${tx.rules.length ? tx.rules.map(rule => `<div class="ov-detail-rule"><strong>[${e(rule.priority)}] ${e(rule.name)}</strong><p>${e(rule.rule_id)} · ${e(rule.reason)}</p></div>`).join("") : '<p class="ov-detail-note">未命中业务规则。</p>'}
      <p class="ov-secondary">本地规则结果，不代表已完成人工审核。低风险恢复规则如有命中，会展示依据，但不计入风险命中数。</p></div>
      <div class="ov-dialog-foot"><button class="ov-btn" data-ov-close>关闭</button><button class="ov-btn ov-primary" data-ov-load="${e(tx.id)}">载入单笔判定${icon("arrow")}</button></div>`;
    dialog.showModal();
  }
  async function loadTransaction(id, button) {
    button.disabled = true;
    try {
      const response = await fetch(`/api/sample/${encodeURIComponent(id)}`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const sample = await response.json();
      // Loading fields lets the user explicitly choose when to run the configured model.
      fillFields(sample["字段"]);
      const select = $("#assess-select");
      if ([...select.options].some(option => option.value === id)) select.value = id;
      $("#assess-result").innerHTML = "";
      $("#ov-dialog").close();
      switchTab("assess");
      toast(`已载入 ${id}，点击“判定”开始研判`);
    } catch (err) { toast(`载入失败：${err.message}`); }
    finally { button.disabled = false; }
  }
  function csvCell(value) {
    let text = String(value ?? "");
    if (/^[\s]*[=+@-]/.test(text)) text = "'" + text;
    return '"' + text.replace(/"/g, '""') + '"';
  }
  function exportCsv() {
    if (!state.data) return;
    const header = ["交易ID", "客户ID", "交易时间", "交易金额", "币种", "交易城市", "交易渠道", "风险等级", "模型风险分", "命中规则数", "处置建议", "输出标签", "命中规则与原因"];
    const rows = state.data.transactions.map(t => [t.id,t.customer_id,t.time,t.amount,t.currency,t.city,t.channel,t.level,t.score,t.hit_count,t.disposal,t.label,t.rules.map(r => `${r.rule_id} ${r.name}: ${r.reason}`).join("；")]);
    const csv = "\uFEFF" + [header, ...rows].map(row => row.map(csvCell).join(",")).join("\r\n");
    const url = URL.createObjectURL(new Blob([csv], {type:"text/csv;charset=utf-8"}));
    const link = document.createElement("a");
    link.href = url; link.download = `风险总览-${state.data.snapshot_date || "全部样本"}.csv`;
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(`已导出全部 ${state.data.total} 笔交易的本地规则分析`);
  }
  document.addEventListener("click", event => {
    const tab = event.target.closest("[data-ov-tab]");
    if (tab) { event.preventDefault(); switchTab(tab.dataset.ovTab); }
    const filter = event.target.closest("[data-ov-filter]");
    if (filter && state.data) {
      $("#ov-level-filter").value = filter.dataset.ovFilter;
      state.page = 1; state.all = true; renderTable();
      $("#ov-transactions").scrollIntoView({behavior:"smooth", block:"start"});
    }
    const tx = event.target.closest("[data-ov-transaction]");
    if (tx) openTransaction(tx.dataset.ovTransaction);
    const page = event.target.closest("[data-ov-page]");
    if (page && !page.disabled) { state.page = Number(page.dataset.ovPage); renderTable(); }
    if (event.target.closest("[data-ov-close]")) $("#ov-dialog").close();
    const loadButton = event.target.closest("[data-ov-load]");
    if (loadButton) loadTransaction(loadButton.dataset.ovLoad, loadButton);
  });
  $("#ov-refresh").addEventListener("click", load);
  $("#ov-export").addEventListener("click", exportCsv);
  $("#ov-show-all").addEventListener("click", () => { state.all = !state.all; state.page = 1; if (state.data) renderTable(); });
  $("#ov-search").addEventListener("input", () => { state.all = true; state.page = 1; if (state.data) renderTable(); });
  $("#ov-level-filter").addEventListener("change", () => { state.all = true; state.page = 1; if (state.data) renderTable(); });
  $("#ov-dialog").addEventListener("click", event => { if (event.target === event.currentTarget) { const rect = event.currentTarget.getBoundingClientRect(); if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) event.currentTarget.close(); } });
  hydrate();
  window.RiskOverview = {load};
})();
