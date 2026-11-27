/* Observe only requests initiated on this page; never switch to another user's run. */
(() => {
  'use strict';
  const el = id => document.getElementById(id);
  const fetchOriginal = window.fetch.bind(window);
  const endpoints = new Set(['/api/assess', '/api/assess_batch', '/api/assess_import', '/api/llm_assess']);
  const runs = new Map();
  const stages = {context_loaded:'已装入参考', compacting:'正在整理', context_edited:'已编辑', context_ready:'准备评分', scoring:'等待模型评分', model_response:'模型已返回', model_failed:'模型失败', edit_rejected:'编辑被拒绝', edit_skipped:'跳过编辑', budget_exceeded:'超出预算'};
  let selected = '', batchId = '';
  const stamp = value => new Date(value * 1000).toLocaleTimeString('zh-CN', {hour12:false});
  function option(value, label) { const node = document.createElement('option'); node.value = value; node.textContent = label; return node; }
  function plain(text) { const node = document.createElement('pre'); node.textContent = text; return node; }
  function format(value) { return typeof value === 'string' ? value : JSON.stringify(value, null, 2); }
  function paint() {
    const state = runs.get(selected)?.data;
    const ruleUpdate = state?.batches.runtime?.rule_update;
    const ruleNotice = el('lc-rule-update');
    const noticeRun = ruleUpdate ? selected : '';
    if ((ruleNotice.dataset.runId || '') !== noticeRun) {
      ruleNotice.innerHTML = ruleUpdate ? renderAdaptBatchHtml(ruleUpdate, {showPath:false}) : '';
      ruleNotice.dataset.runId = noticeRun;
    }
    if (!state) return;
    el('lc-status').textContent = ({running:'运行中 · 实时更新', completed:'本次判定已完成', failed:'本次判定失败'})[state.status] || state.status;
    el('lc-dot').className = 'lc-dot ' + state.status;
    const batches = Object.values(state.batches).filter(item => item.kind !== 'runtime');
    const selector = el('lc-batch');
    selector.replaceChildren(...batches.map((item, index) => option(item.id, `批次 ${index + 1} · ${stages[item.stage] || item.stage}`)));
    if (!batches.length) selector.append(option('', '无模型批次 · 查看规则执行'));
    if (!batches.some(item => item.id === batchId)) batchId = batches[0]?.id || '';
    selector.value = batchId;
    const batch = state.batches[batchId];
    const metrics = el('lc-metrics'); metrics.replaceChildren();
    const totals = [
      ['模型调用', state.model_calls + ' 次'], ['上下文管理调用', state.context_model_calls + ' 次'],
      ['本批估算 Token', batch ? `${batch.tokens.toLocaleString()} / ${batch.limit.toLocaleString()}` : '未调用模型'],
      ['本批减少', batch ? `${Math.max(0, batch.initial_tokens - batch.tokens).toLocaleString()} tokens` : '—'],
    ];
    for (const [label, value] of totals) { const span = document.createElement('span'); span.append(label + ' '); const b = document.createElement('b'); b.textContent = value; span.append(b); metrics.append(span); }
    const timeline = el('lc-events');
    const wasAtBottom = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 35;
    timeline.replaceChildren(...state.events.map(event => {
      const item = document.createElement('li'), time = document.createElement('time');
      time.textContent = stamp(event.time) + (event.batch ? ' · ' + event.batch.slice(-6) : '');
      item.append(time, document.createTextNode(event.message)); return item;
    }));
    if (wasAtBottom) timeline.scrollTop = timeline.scrollHeight;
    renderDocument(state, batch);
  }
  function renderDocument(state, batch) {
    const content = el('lc-content');
    const scrollTop = content.scrollTop;
    content.replaceChildren();
    const view = el('lc-view').value;
    const caption = el('lc-caption');
    const runtime = state.batches.runtime;
    if (view === 'runtime' || !batch) {
      caption.textContent = runtime?.engine_mode ? '本次使用本地规则引擎，没有发送模型上下文。' : runtime?.cached && !runtime.pending ? '本次全部复用缓存，没有重新发送模型上下文。' : '当前请求的交易输入、规则与决策结果。';
      content.append(plain(runtime ? format(runtime) : '正在校验输入，尚未建立上下文。'));
    } else if (view === 'messages' || view === 'management') {
      const messages = view === 'management' ? batch.management_messages : batch.sent_messages || batch.messages;
      caption.textContent = view === 'management' ? '实际用于选择参考案例的管理请求；没有触发整理时为空。' : batch.sent_messages ? '这是此批最近一次评分调用实际发送的完整 messages。前两条为固定内容。' : '这是准备中的评分上下文，尚未发送给评分模型。';
      if (!messages) content.append(plain('本批没有触发上下文管理调用。'));
      for (const [index, message] of (messages || []).entries()) {
        const section = document.createElement('section'); section.className = 'lc-message';
        const heading = document.createElement('h4'); heading.textContent = message.role;
        if (view === 'messages' && index < batch.protected_count) { const tag = document.createElement('span'); tag.className = 'lc-pin'; tag.textContent = index === 0 ? '固定 · 系统约束' : '固定 · 任务 / 规则 / 交易'; heading.append(tag); }
        section.append(heading, plain(message.content)); content.append(section);
      }
    } else {
      const fields = {file:'editable_context', before:'previous_context', response:'response'};
      caption.textContent = view === 'file' ? batch.mirror_file + ' · 文件只包含可编辑参考材料' : view === 'before' ? '最近一次有效编辑前的参考材料，可与当前文件对照。' : '模型返回的参考评分结果，最终等级仍由规则引擎计算。';
      content.append(plain(format(batch[fields[view]] ?? (view === 'before' ? '本批尚未采纳上下文编辑。' : '等待模型返回…'))));
    }
    content.scrollTop = scrollTop;
  }
  async function poll(id, attempt = 0) {
    const entry = runs.get(id); if (!entry) return;
    try {
      const response = await fetchOriginal(`/api/context/${encodeURIComponent(id)}?after=${entry.data?.revision || 0}`, {cache:'no-store'});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (!data.unchanged) entry.data = data;
      entry.failures = 0;
      if (selected === id && !data.unchanged) paint();
      if (entry.data?.status === 'running') entry.timer = setTimeout(() => poll(id), 600);
    } catch (error) {
      entry.failures = (entry.failures || 0) + 1;
      if (entry.failures < (entry.finished ? 3 : 30)) entry.timer = setTimeout(() => poll(id, attempt + 1), 600);
      else if (selected === id) { el('lc-status').textContent = '上下文连接中断或记录已过期，请重新发起判定'; el('lc-dot').className = 'lc-dot failed'; }
    }
  }
  window.fetch = async function(input, init = {}) {
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, location.href);
    const method = (init.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
    if (url.origin !== location.origin || method !== 'POST' || !endpoints.has(url.pathname)) return fetchOriginal(input, init);
    const id = crypto.randomUUID();
    const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
    headers.set('X-Context-Run-ID', id); headers.set('X-Context-Mode', el('lc-mode').value);
    runs.set(id, {data:null, timer:null}); selected = id; batchId = '';
    if (runs.size > 24) {
      const stale = [...runs].find(([key, entry]) => key !== id && (entry.finished || entry.data?.status !== 'running'));
      if (stale) { clearTimeout(stale[1].timer); runs.delete(stale[0]); el('lc-run').querySelector(`option[value="${stale[0]}"]`)?.remove(); }
    }
    const select = el('lc-run'); select.querySelector('option[value=""]')?.remove();
    select.prepend(option(id, new Date().toLocaleTimeString('zh-CN', {hour12:false}) + ' · ' + ({'/api/assess':'单笔判定','/api/assess_batch':'批量判定','/api/assess_import':'导入判定','/api/llm_assess':'模型判定'})[url.pathname]));
    select.value = id;
    el('lc-status').textContent = '正在建立上下文…'; el('lc-dot').className = 'lc-dot running';
    el('lc-content').replaceChildren(plain('正在等待本次判定的上下文…'));
    el('lc-events').replaceChildren(); el('lc-metrics').textContent = '正在校验输入…';
    const ruleNotice = el('lc-rule-update');
    ruleNotice.replaceChildren();
    ruleNotice.dataset.runId = '';
    // Begin the POST first; poll independently while that request waits for the model.
    const pending = fetchOriginal(input, {...init, headers});
    poll(id);
    try { return await pending; }
    finally { const entry = runs.get(id); if (entry) { entry.finished = true; clearTimeout(entry.timer); poll(id); } }
  };
  el('lc-run').addEventListener('change', () => { selected = el('lc-run').value; batchId = ''; paint(); });
  el('lc-batch').addEventListener('change', () => { batchId = el('lc-batch').value; paint(); });
  el('lc-view').addEventListener('change', paint);
  window.addEventListener('beforeunload', () => { for (const entry of runs.values()) clearTimeout(entry.timer); });
})();
