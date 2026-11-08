/* 单笔表单校验。字段契约由后端实际规则依赖生成；判定前后端再次校验。 */
function singleRequired(fields) {
  const required = new Set(SINGLE_SCHEMA?.base_required || []);
  if (!SINGLE_SCHEMA) return required;
  if ($("#history-status").value === "已提供历史数据") {
    SINGLE_SCHEMA.history_required.forEach((k) => required.add(k));
  }
  if (SINGLE_SCHEMA.card_status_after_days !== null && Number(fields["发卡距今天数"]) > SINGLE_SCHEMA.card_status_after_days) required.add("卡片状态");
  return required;
}

function refreshSingleRequirements() {
  const required = singleRequired(collectFields());
  document.querySelectorAll("#assess-form [data-field]").forEach((el) => {
    const yes = required.has(el.dataset.field);
    const label = el.closest(".param-item").querySelector("label");
    label.textContent = label.dataset.label;
    if (yes) {
      const star = document.createElement("span");
      star.className = "required-star"; star.textContent = "*";
      label.appendChild(star);
    }
    el.required = yes;
    el.setAttribute("aria-required", String(yes));
  });
  const status = $("#history-status").value;
  $("#history-hint").textContent = status === "已提供历史数据"
    ? "请填写完整的必要历史统计；已核实为0的笔数可填0。近7日线上笔数未被当前规则或评分使用，可留空。"
    : status === "无历史记录"
      ? "仅在已确认没有历史交易时选择。历史笔数可确认为0，但入出账比无法计算；将返回数据不完整并建议人工核验，不会据此判为零风险。"
      : "未提供不等于没有历史交易。可填写已有统计；历史信息不足时仅进行数据质量检查，返回数据不完整，不生成风险分。";
}

function clearSingleErrors() {
  $("#assess-validation").textContent = "";
  document.querySelectorAll("#panel-assess .field-invalid").forEach((el) => {
    el.classList.remove("field-invalid"); el.removeAttribute("aria-invalid");
  });
  document.querySelectorAll("#assess-form .field-error").forEach((el) => { el.textContent = ""; });
}

function showSingleErrors(errors) {
  clearSingleErrors();
  $("#assess-validation").textContent = "请先完善必填字段：" + Object.keys(errors).join("、");
  let first = null;
  document.querySelectorAll("#assess-form [data-field]").forEach((el) => {
    const error = errors[el.dataset.field];
    if (!error) return;
    el.classList.add("field-invalid"); el.setAttribute("aria-invalid", "true");
    el.parentElement.querySelector(".field-error").textContent = error;
    first ||= el;
  });
  document.querySelectorAll("#custom-fields .custom-row").forEach((row) => {
    if (!errors[row.querySelector(".c-key").value.trim()]) return;
    const input = row.querySelector(".c-val");
    input.classList.add("field-invalid"); input.setAttribute("aria-invalid", "true");
  });
  if (errors["历史数据状态"]) {
    $("#history-status").classList.add("field-invalid"); first ||= $("#history-status");
  }
  first?.focus();
  $("#assess-result").innerHTML = "";
  toast("请先完善必填字段");
}

function validSingleTime(value) {
  const match = String(value).match(/^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,6})?)?(?:[Zz]|[+-]\d{2}:\d{2})?$/);
  if (!match) return false;
  const [year, month, day, hour, minute, second] = match.slice(1).map((v) => Number(v || 0));
  const date = new Date(0); date.setUTCFullYear(year, month - 1, day);
  return year >= 1 && date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 &&
    date.getUTCDate() === day && hour < 24 && minute < 60 && second < 60 && Number.isFinite(Date.parse(value));
}

function validateSingleFields(fields) {
  const errors = {};
  const empty = (v) => v === undefined || v === null || String(v).trim() === "";
  singleRequired(fields).forEach((k) => { if (empty(fields[k])) errors[k] = "此字段为当前场景必填项"; });
  for (const [key, spec] of Object.entries(SINGLE_SCHEMA.fields)) {
    const value = fields[key];
    if (empty(value)) continue;
    if (["integer", "number"].includes(spec.type)) {
      const n = Number(value);
      if (!Number.isFinite(n) || (spec.type === "integer" && !Number.isInteger(n)) || (spec.min !== undefined && n < spec.min)) {
        errors[key] = spec.type === "integer" ? "请输入非负整数" : "请输入合法数值";
      }
    } else if (spec.type === "boolean" && !spec.values.map((v) => v.toLowerCase()).includes(String(value).toLowerCase())) {
      errors[key] = "请填写是/否或0/1";
    } else if (spec.type === "datetime" && !validSingleTime(value)) {
      errors[key] = "请输入有效交易时间，如2026-11-05 14:30:00";
    }
  }
  document.querySelectorAll("#assess-form input[type=number]").forEach((el) => {
    if (el.validity.badInput) errors[el.dataset.field] = "请输入合法数值";
  });
  if ($("#history-status").value === "无历史记录") {
    SINGLE_SCHEMA.history_counts.forEach((k) => {
      if (!empty(fields[k]) && Number(fields[k]) !== 0) errors[k] = "无历史记录时笔数应为0；如有历史请切换状态";
    });
    if (!empty(fields["近7日入出账比"])) errors["近7日入出账比"] = "无历史记录时入出账比不可计算，请留空";
  }
  SINGLE_SCHEMA.window_pairs.forEach(([short, long]) => {
    if (!empty(fields[short]) && !empty(fields[long]) && Number(fields[short]) > Number(fields[long])) {
      errors[short] = "近7日笔数不能大于近30日笔数";
    }
  });
  return errors;
}

function initSingleValidation() {
  document.querySelectorAll("#assess-form [data-field]").forEach((el, i) => {
    el.id = "assess-field-" + i;
    const label = el.closest(".param-item").querySelector("label");
    label.htmlFor = el.id;
    const hint = document.createElement("div");
    hint.className = "field-error";
    hint.id = el.id + "-error";
    el.setAttribute("aria-describedby", hint.id);
    el.parentElement.appendChild(hint);
    const update = () => { clearSingleErrors(); refreshSingleRequirements(); };
    el.addEventListener("input", update);
    el.addEventListener("change", update);
  });
  $("#history-status").addEventListener("change", () => {
    clearSingleErrors(); refreshSingleRequirements();
  });
  // 自定义字段可覆盖同名业务字段，动态校验同样基于最终提交值。
  $("#custom-fields").addEventListener("input", () => { clearSingleErrors(); refreshSingleRequirements(); });
  refreshSingleRequirements();
}
