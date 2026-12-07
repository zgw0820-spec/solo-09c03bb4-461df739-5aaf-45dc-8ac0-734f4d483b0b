/* 充电桩心跳月分区拆分工作台 —— 原生 JS，无构建依赖 */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  overview: null,
  currentJobId: null,
  currentJob: null,
  timer: null,
  pilesLoaded: false,
};

const STATUS_TEXT = {
  created: "已创建",
  copying: "复制中",
  copy_done: "复制完成",
  switching: "切换中",
  switched: "已拆分",
  copy_failed: "复制失败",
  switch_failed: "切换失败（可重试）",
};

const STEP_ORDER = ["created", "copying", "copy_done", "switching", "switched"];

// ---------------------------------------------------------------------------
// 通用工具
// ---------------------------------------------------------------------------

function esc(v) {
  if (v === null || v === undefined) return "";
  return String(v).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function api(path, options = {}) {
  const opts = { headers: { "Content-Type": "application/json" }, ...options };
  if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
  const resp = await fetch(path, opts);
  let data = null;
  try { data = await resp.json(); } catch { /* 非 JSON */ }
  if (!resp.ok) {
    let msg = data?.detail ?? `HTTP ${resp.status}`;
    if (Array.isArray(msg)) msg = msg.map((m) => `${m.loc?.join(".")}: ${m.msg}`).join("；");
    const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

function fmtUtc(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return esc(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ` +
         `${p(d.getUTCHours())}:${p(d.getUTCMinutes())}:${p(d.getUTCSeconds())} UTC`;
}

function dateOnly(iso) { return iso ? String(iso).slice(0, 10) : ""; }

function shiftDate(dateStr, days) {
  const d = new Date(dateStr + "T00:00:00Z");
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function normalizeUtcInput(s) {
  s = (s || "").trim();
  if (!s) return null;
  if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$/.test(s) && !/[Z+-]\d{2}:?\d{2}$/.test(s)) {
    return s.replace(" ", "T") + "Z";
  }
  return s;
}

function activity(text, kind = "") {
  const ul = $("activity");
  const li = document.createElement("li");
  if (kind) li.className = kind;
  const t = new Date();
  const p = (n) => String(n).padStart(2, "0");
  li.innerHTML = `<span class="t">${p(t.getHours())}:${p(t.getMinutes())}:${p(t.getSeconds())}</span><span>${esc(text)}</span>`;
  ul.prepend(li);
  while (ul.children.length > 40) ul.lastChild.remove();
}

function setMsg(el, text, kind = "") {
  el.textContent = text || "";
  el.className = "msg" + (kind ? " " + kind : "");
}

function rolePill(p) {
  const map = {
    monthly: ["monthly", "月分区"],
    split_front: ["split_front", "拆分·前段"],
    split_back: ["split_back", "拆分·后段"],
    other: ["other", "其他"],
  };
  const [cls, label] = map[p.role] || map.other;
  return `<span class="pill ${cls}">${label}</span>`;
}

// ---------------------------------------------------------------------------
// 总览渲染
// ---------------------------------------------------------------------------

async function loadHealth() {
  try {
    const h = await api("/api/health");
    $("healthDot").className = "dot " + (h.database ? "dot-ok" : "dot-bad");
    $("healthText").textContent = h.database ? "数据库已连接" : "数据库异常";
  } catch {
    $("healthDot").className = "dot dot-bad";
    $("healthText").textContent = "后端不可达";
  }
}

function renderPartitions(ov) {
  const body = $("partBody");
  if (!ov.partitions.length) {
    body.innerHTML = `<tr><td colspan="5" class="empty">父表当前没有子分区</td></tr>`;
  } else {
    body.innerHTML = ov.partitions.map((p) => `
      <tr title="${esc(p.bound_expr || "")}">
        <td class="mono">${esc(p.name)}${p.job_id ? `<div class="muted">job #${p.job_id}</div>` : ""}</td>
        <td>${rolePill(p)}</td>
        <td class="mono">${dateOnly(p.from_utc)}<br><span class="muted">${fmtUtc(p.from_utc).slice(11)}</span></td>
        <td class="mono">${dateOnly(p.to_utc)}<br><span class="muted">${fmtUtc(p.to_utc).slice(11)}</span></td>
        <td style="text-align:right;font-variant-numeric:tabular-nums">${p.rows.toLocaleString()}</td>
      </tr>`).join("");
  }

  const orphanBox = $("orphanBox");
  orphanBox.innerHTML = ov.detached_tables.length
    ? ov.detached_tables.map((o) => `
        <div class="orphan-item">
          <span class="mono">${esc(o.name)}<br><span class="muted">job #${o.job_id} · ${esc(o.note)}</span></span>
          <strong>${o.rows.toLocaleString()} 行</strong>
        </div>`).join("")
    : `<span class="muted">暂无（切换成功后，原月分区会脱钩保留在这里）</span>`;

  const stagingBox = $("stagingBox");
  stagingBox.innerHTML = ov.staging_tables.length
    ? ov.staging_tables.map((s) => `
        <div class="orphan-item">
          <span class="mono">${esc(s.name)}<br><span class="muted">job #${s.job_id} · ${s.segment === "front" ? "前段" : "后段"} · ${STATUS_TEXT[s.status] || s.status}</span></span>
          <strong>${s.rows.toLocaleString()} 行</strong>
        </div>`).join("")
    : `<span class="muted">暂无</span>`;

  renderJobs(ov.jobs);
}

function renderJobs(jobs) {
  const body = $("jobsBody");
  if (!jobs.length) {
    body.innerHTML = `<tr><td colspan="5" class="empty">还没有拆分任务</td></tr>`;
    return;
  }
  body.innerHTML = jobs.map((j) => `
    <tr class="row-clickable ${state.currentJobId === j.id ? "row-selected" : ""}" data-job="${j.id}">
      <td>#${j.id}</td>
      <td class="mono">${esc(j.old_partition)}<br><span class="muted">切点 ${j.cut_date}</span></td>
      <td><span class="badge st-${j.status}">${STATUS_TEXT[j.status] || j.status}</span></td>
      <td class="mono">${j.copied_front ?? 0} / ${j.copied_back ?? 0}</td>
      <td class="mono">${j.catch_front ?? 0} / ${j.catch_back ?? 0}</td>
    </tr>`).join("");
  body.querySelectorAll("tr[data-job]").forEach((tr) => {
    tr.addEventListener("click", () => selectJob(Number(tr.dataset.job)));
  });
}

function populatePiles(piles) {
  if (state.pilesLoaded) return;
  for (const selId of ["appendPile", "queryPile"]) {
    const sel = $(selId);
    if (selId === "queryPile") {
      sel.innerHTML = `<option value="">全部桩</option>` +
        piles.map((p) => `<option value="${p.id}">${esc(p.pile_code)} · ${esc(p.name)}</option>`).join("");
    } else {
      sel.innerHTML = piles.map((p) =>
        `<option value="${p.id}">${esc(p.pile_code)} · ${esc(p.name)}（${esc(p.region)}）</option>`).join("");
    }
  }
  state.pilesLoaded = true;
}

function populatePartSelect(ov) {
  const sel = $("partSelect");
  const sig = ov.partitions.map((p) => p.name).join("|");
  if (sel.dataset.sig === sig) return;
  const prev = sel.value;
  sel.innerHTML = ov.partitions.map((p) =>
    `<option value="${esc(p.name)}">${esc(p.name)} ［${dateOnly(p.from_utc)} ~ ${dateOnly(p.to_utc)}）${p.role === "monthly" ? "" : " · " + rolePillText(p.role)}］</option>`
  ).join("");
  if (prev && ov.partitions.some((p) => p.name === prev)) sel.value = prev;
  else if (ov.partitions.some((p) => p.name === "heartbeat_202606")) sel.value = "heartbeat_202606";
  sel.dataset.sig = sig;
  updateCutConstraints();
}

function rolePillText(role) {
  return { split_front: "拆分前段", split_back: "拆分后段", monthly: "月分区", other: "其他" }[role] || role;
}

function selectedPartition() {
  const name = $("partSelect").value;
  return state.overview?.partitions.find((p) => p.name === name) || null;
}

function updateCutConstraints() {
  const p = selectedPartition();
  const dateInput = $("cutDate");
  const hint = $("cutHint");
  const preview = $("boundPreview");
  if (!p || !p.from_utc || !p.to_utc) {
    hint.textContent = "请先选择分区。";
    preview.innerHTML = "";
    return;
  }
  const fromD = dateOnly(p.from_utc);
  const toD = dateOnly(p.to_utc);
  const minD = shiftDate(fromD, 1);   // 月初当天会使前段为空，PG 拒绝空区间
  const maxD = shiftDate(toD, -1);    // 下月初当天属于下一分区
  dateInput.min = minD;
  dateInput.max = maxD;
  if (!dateInput.value || dateInput.value < minD || dateInput.value > maxD) {
    const preferred = "2026-06-15";
    dateInput.value = (preferred >= minD && preferred <= maxD) ? preferred : shiftDate(minD, Math.floor((Date.parse(toD) - Date.parse(fromD)) / 86400000 / 2));
  }
  hint.innerHTML = `实际边界 <code>[${fmtUtc(p.from_utc)}, ${fmtUtc(p.to_utc)})</code>（UTC）；` +
    `可选切点 <b>${minD}</b> ~ <b>${maxD}</b>。切点当天 <code>00:00:00Z</code> 起归入<b>后段</b>。`;
  renderBoundPreview();
}

function renderBoundPreview() {
  const p = selectedPartition();
  const cut = $("cutDate").value;
  const box = $("boundPreview");
  if (!p || !cut) { box.innerHTML = ""; return; }
  box.innerHTML = `
    <div class="bound-seg front">
      <b>前段（单独归档对象）</b>
      <code>[${dateOnly(p.from_utc)} 00:00Z, ${cut} 00:00Z)</code><br>
      含 ${shiftDate(cut, -1)} 及之前
    </div>
    <div class="bound-seg back">
      <b>后段（含切点当天）</b>
      <code>[${cut} 00:00Z, ${dateOnly(p.to_utc)} 00:00Z)</code><br>
      含 ${cut} 全天
    </div>`;
}

async function loadOverview() {
  try {
    const ov = await api("/api/overview");
    state.overview = ov;
    populatePiles(ov.piles);
    populatePartSelect(ov);
    renderPartitions(ov);
  } catch (e) {
    activity("加载总览失败：" + e.message, "err");
  }
}

// ---------------------------------------------------------------------------
// 任务详情渲染
// ---------------------------------------------------------------------------

function showJobCard() { $("jobCard").hidden = false; }

function renderJob(j) {
  state.currentJob = j;
  $("jobTitle").textContent = `#${j.id} · ${j.old_partition} · 切点 ${j.cut_date}`;
  const badge = $("jobStatusBadge");
  badge.textContent = STATUS_TEXT[j.status] || j.status;
  badge.className = "badge st-" + j.status;

  // stepper
  const stepEls = [...document.querySelectorAll("#stepper li")];
  const idx = STEP_ORDER.indexOf(j.status);
  stepEls.forEach((li, i) => {
    li.classList.remove("active", "done", "failed");
    if (j.status === "switched") { li.classList.add("done"); return; }
    if (j.status === "copy_failed") {
      if (i < 1) li.classList.add("done");
      if (i === 1) li.classList.add("failed");
      return;
    }
    if (j.status === "switch_failed") {
      if (i < 3) li.classList.add("done");
      if (i === 3) li.classList.add("failed");
      return;
    }
    if (i < idx) li.classList.add("done");
    if (i === idx) li.classList.add("active");
  });

  $("cntSource").textContent = (j.source_count || 0).toLocaleString();
  $("cntCopiedFront").textContent = (j.copied_front || 0).toLocaleString();
  $("cntCopiedBack").textContent = (j.copied_back || 0).toLocaleString();
  $("cntCatchFront").textContent = (j.catch_front || 0).toLocaleString();
  $("cntCatchBack").textContent = (j.catch_back || 0).toLocaleString();

  // 进度条
  const totalCopied = (j.copied_front || 0) + (j.copied_back || 0);
  const src = j.source_count || 0;
  const wrap = $("progressWrap");
  if (j.status === "copying" || j.status === "created") {
    wrap.hidden = false;
    const pct = src ? Math.min(100, Math.round((totalCopied / src) * 100)) : 0;
    $("progressBar").style.width = pct + "%";
    $("progressText").textContent =
      `已复制 ${totalCopied.toLocaleString()} / 原分区 ${src.toLocaleString()} 行（${pct}%，按两段合计）`;
  } else if (j.status === "copy_done" || j.status === "switching" || j.status === "switch_failed" || j.status === "switched") {
    wrap.hidden = false;
    $("progressBar").style.width = j.status === "switched" ? "100%" : "100%";
    $("progressText").textContent = `初次复制完成：前段 ${j.copied_front} 行、后段 ${j.copied_back} 行`;
  } else {
    wrap.hidden = true;
  }

  $("copyBanner").hidden = j.status !== "copying";

  // 错误 / 成功框
  const copyErr = $("copyError");
  if (j.status === "copy_failed" && j.copy_error) {
    copyErr.hidden = false;
    $("copyErrorText").textContent = j.copy_error;
  } else copyErr.hidden = true;

  const swErr = $("switchError");
  if (j.status === "switch_failed" && j.switch_error) {
    swErr.hidden = false;
    $("switchErrorText").textContent = j.switch_error;
  } else swErr.hidden = true;

  const swOk = $("switchSuccess");
  if (j.status === "switched") {
    swOk.hidden = false;
    $("switchSuccessText").innerHTML =
      `父表现由 <code>${esc(j.front_name)}</code>（前段）与 <code>${esc(j.back_name)}</code>（后段）同时接管；` +
      `切换事务补拷 <b class="pass">前段 ${j.catch_front} 行 / 后段 ${j.catch_back} 行</b>。` +
      `原分区 <code>${esc(j.old_partition)}</code> 已脱钩保留。` +
      `完成时间 ${fmtUtc(j.switched_at)}。可点击“运行一致性核对”。`;
  } else swOk.hidden = true;

  // 切换按钮态
  const faultCheck = $("faultCheck");
  const btnFault = $("btnSwitchFault");
  const btnRetry = $("btnRetry");
  btnRetry.hidden = j.status !== "switch_failed";
  btnFault.hidden = j.status === "switched" || j.status === "copy_failed";
  btnFault.disabled = j.status === "switching" || j.status === "created" || j.status === "copying";
  btnRetry.disabled = j.status === "switching";
  faultCheck.disabled = j.status === "switching";
  if (j.status === "switching") btnFault.textContent = "切换中…";
  else if (j.status === "switch_failed") btnFault.textContent = "再次带故障注入切换";
  else btnFault.textContent = "执行切换（按上方选项）";
}

async function refreshCurrentJob() {
  if (!state.currentJobId) return;
  try {
    const j = await api(`/api/jobs/${state.currentJobId}`);
    renderJob(j);
    if (["switched", "switch_failed", "copy_failed", "copy_done"].includes(j.status)) {
      loadOverview();
    }
  } catch (e) {
    activity("刷新任务失败：" + e.message, "err");
  }
}

async function selectJob(id) {
  state.currentJobId = id;
  showJobCard();
  $("verifyBox").hidden = true;
  await refreshCurrentJob();
  document.querySelector("#jobCard").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---------------------------------------------------------------------------
// 一致性核对
// ---------------------------------------------------------------------------

const CHECK_LABELS = {
  parent_count: "父表 heartbeat 总行数",
  partition_sum: "当前各子分区行数合计",
  parent_equals_partition_sum: "父表行数 = 分区合计（无重复/丢失）",
  duplicate_ids_in_parent: "父表中重复 id 组数（应为 0）",
  old_partition_attached_now: "原月分区此刻仍挂在父表（切换后应为 false）",
  old_table_exists_detached: "原月分区脱钩表仍保留",
  old_table_rows: "脱钩原表行数",
  missing_in_front: "原表前段区间中未迁入前段的行数（应为 0）",
  missing_in_back: "原表后段区间中未迁入后段的行数（应为 0）",
  front_bound_violations: "前段越界行数（应为 0）",
  back_bound_violations: "后段越界行数（应为 0）",
  cut_exact_rows_in_back: "恰好等于切点 00:00Z 且落在后段的行数（应 > 0）",
  cut_exact_rows_in_front: "恰好等于切点却落在前段的行数（应为 0）",
  front_rows_now: "前段当前行数",
  back_rows_now: "后段当前行数",
};

async function runVerify() {
  if (!state.currentJobId) return;
  const box = $("verifyBox");
  box.hidden = false;
  box.innerHTML = `<table><tbody><tr><td>核对中…</td></tr></tbody></table>`;
  try {
    const r = await api(`/api/jobs/${state.currentJobId}/verify`);
    const rows = Object.entries(r.checks).map(([k, v]) => {
      let cell;
      if (typeof v === "boolean") cell = v ? `<span class="pass">是 ✓</span>` : `<span class="fail">否 ✗</span>`;
      else cell = esc(String(v));
      const bad =
        (k === "parent_equals_partition_sum" && v !== true) ||
        (k === "duplicate_ids_in_parent" && v !== 0) ||
        (k === "missing_in_front" && v !== 0) ||
        (k === "missing_in_back" && v !== 0) ||
        (k === "front_bound_violations" && v !== 0) ||
        (k === "back_bound_violations" && v !== 0) ||
        (k === "cut_exact_rows_in_front" && v !== 0) ||
        (k === "old_partition_attached_now" && r.job.status === "switched" && v !== false);
      return `<tr><td>${esc(CHECK_LABELS[k] || k)}</td><td style="text-align:right">${cell}${bad ? ' <span class="fail">✗</span>' : ""}</td></tr>`;
    }).join("");
    box.innerHTML = `<table><thead><tr><th>核对项</th><th style="text-align:right">结果</th></tr></thead><tbody>${rows}</tbody></table>
      <div style="padding:8px 12px;font-weight:700" class="${r.ok ? "pass" : "fail"}">
      ${r.ok ? "✅ 全部关键不变量通过：每条已提交心跳在父表恰好一条，边界正确，补拷完整。"
              : "⚠️ 存在未通过项，请查看上表。"}</div>`;
    activity(`任务 #${r.job.id} 一致性核对：${r.ok ? "通过" : "有未通过项"}`, r.ok ? "ok" : "err");
  } catch (e) {
    box.innerHTML = `<div style="padding:10px;color:var(--err)">核对失败：${esc(e.message)}</div>`;
  }
}

// ---------------------------------------------------------------------------
// 心跳追加 / 查询
// ---------------------------------------------------------------------------

async function appendHeartbeat(payload) {
  return api("/api/heartbeats", { method: "POST", body: payload });
}

function bindAppendForm() {
  $("appendForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const time = normalizeUtcInput($("appendTime").value);
    if (!time) { setMsg($("appendResult"), "请填写上报时间（UTC）", "err"); return; }
    const voltage = $("appendVoltage").value === "" ? null : Number($("appendVoltage").value);
    const payload = {
      pile_id: Number($("appendPile").value),
      received_at: time,
      status: Number($("appendStatus").value),
      voltage_v: voltage,
      payload: { source: "web-form" },
    };
    setMsg($("appendResult"), "写入中…");
    try {
      const r = await appendHeartbeat(payload);
      setMsg($("appendResult"), `✅ 已写入 id=${r.id}，父表路由到分区 ${r.partition}（时间 ${fmtUtc(r.received_at)}）`, "ok");
      activity(`手动追加 id=${r.id} → ${r.partition} @ ${time}`, "ok");
      loadOverview();
      refreshCurrentJob();
    } catch (e) {
      setMsg($("appendResult"), "❌ " + e.message, "err");
      activity("追加失败：" + e.message, "err");
    }
  });

  $("btnFillCutTime").addEventListener("click", () => {
    if (state.currentJob) $("appendTime").value = state.currentJob.cut_date + "T12:00:00Z";
    else { const c = $("cutDate").value; if (c) $("appendTime").value = c + "T12:00:00Z"; }
  });

  async function burst(side) {
    if (!state.currentJob) { setMsg($("appendResult"), "请先在上方创建并选中拆分任务", "err"); return; }
    const cut = new Date(state.currentJob.cut_at);
    const offsets = side === "front" ? [-10, -5, -1] : [0, 5, 13];
    const btn = side === "front" ? $("btnDemoFront") : $("btnDemoBack");
    btn.disabled = true;
    try {
      for (let i = 0; i < offsets.length; i++) {
        const t = new Date(cut.getTime() + offsets[i] * 60000);
        const iso = t.toISOString();
        const r = await appendHeartbeat({
          pile_id: (i % 12) + 1,
          received_at: iso,
          status: 1,
          voltage_v: Math.round((390 + Math.random() * 8) * 100) / 100,
          payload: { demo: "during-copy-burst", side, offset_min: offsets[i] },
        });
        activity(`复制中追加 ${r.id} → ${r.partition} @ ${iso}`, "ok");
      }
      setMsg($("appendResult"),
        `✅ 已追加 ${offsets.length} 条${side === "front" ? "切点前（前段区间）" : "含切点当天（后段区间）"}心跳；` +
        `若复制已扫过该 id 区间，切换时会作为缺失行补拷。`, "ok");
      loadOverview();
      refreshCurrentJob();
    } catch (e) {
      setMsg($("appendResult"), "❌ 快捷追加失败：" + e.message, "err");
    } finally {
      btn.disabled = false;
    }
  }
  $("btnDemoFront").addEventListener("click", () => burst("front"));
  $("btnDemoBack").addEventListener("click", () => burst("back"));
}

function bindQueryForm() {
  $("queryForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const params = new URLSearchParams();
    if ($("queryPile").value) params.set("pile_id", $("queryPile").value);
    const s = normalizeUtcInput($("queryStart").value);
    const e = normalizeUtcInput($("queryEnd").value);
    if (s) params.set("start", s);
    if (e) params.set("end", e);
    params.set("limit", $("queryLimit").value || "50");
    const body = $("queryBody");
    body.innerHTML = `<tr><td colspan="6" class="empty">查询中…</td></tr>`;
    try {
      const r = await api("/api/heartbeats?" + params.toString());
      if (!r.items.length) {
        body.innerHTML = `<tr><td colspan="6" class="empty">没有符合条件的心跳</td></tr>`;
      } else {
        body.innerHTML = r.items.map((h) => `
          <tr>
            <td class="mono">${h.id}</td>
            <td>${esc(h.pile_code)}<div class="muted">${esc(h.pile_name)}</div></td>
            <td class="mono">${fmtUtc(h.received_at)}</td>
            <td>${h.status === 1 ? '<span class="pill monthly">在线</span>' : '<span class="pill other">离线</span>'}</td>
            <td class="mono">${h.power_kw ?? "—"}</td>
            <td class="mono">${esc(h.partition)}</td>
          </tr>`).join("");
      }
      $("queryMeta").textContent = `返回 ${r.count} 条（经父表查询，分区列显示每行实际落位）`;
    } catch (e) {
      body.innerHTML = `<tr><td colspan="6" class="empty" style="color:var(--err)">查询失败：${esc(e.message)}</td></tr>`;
    }
  });
}

// ---------------------------------------------------------------------------
// 拆分按钮绑定
// ---------------------------------------------------------------------------

function bindSplitActions() {
  $("partSelect").addEventListener("change", updateCutConstraints);
  $("cutDate").addEventListener("change", renderBoundPreview);

  $("btnCreate").addEventListener("click", async () => {
    const partition = $("partSelect").value;
    const cut_date = $("cutDate").value;
    if (!partition || !cut_date) { setMsg($("createMsg"), "请选择分区和切点日期", "err"); return; }
    const btn = $("btnCreate");
    btn.disabled = true;
    setMsg($("createMsg"), "创建任务…");
    try {
      const job = await api("/api/split/jobs", { method: "POST", body: { partition, cut_date } });
      state.currentJobId = job.id;
      showJobCard();
      activity(`创建任务 #${job.id}：${partition}，切点 ${cut_date}（${job.front_name} / ${job.back_name}）`);
      setMsg($("createMsg"), `任务 #${job.id} 已创建，开始复制…`, "ok");
      await api(`/api/split/jobs/${job.id}/copy`, { method: "POST" });
      activity(`任务 #${job.id} 复制线程已启动（批 ${state.overview?.config?.batch_rows ?? 2000} 行/批，停顿 ${state.overview?.config?.batch_sleep_seconds ?? 0.35}s）`);
      await refreshCurrentJob();
      loadOverview();
    } catch (e) {
      setMsg($("createMsg"), "❌ " + e.message, "err");
      activity("创建/启动复制失败：" + e.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  async function doSwitch(fault) {
    if (!state.currentJobId) return;
    const btn = $("btnSwitchFault");
    btn.disabled = true;
    try {
      await api(`/api/split/jobs/${state.currentJobId}/switch`,
        { method: "POST", body: { fault_inject: fault } });
      activity(`任务 #${state.currentJobId} 切换已启动（故障注入=${fault}）`);
      await refreshCurrentJob();
    } catch (e) {
      alert2("切换请求被拒绝：" + e.message);
      activity("切换请求失败：" + e.message, "err");
      btn.disabled = false;
    }
  }

  $("btnSwitchFault").addEventListener("click", () => doSwitch($("faultCheck").checked));
  $("btnRetry").addEventListener("click", async () => {
    $("faultCheck").checked = false;
    await doSwitch(false);
  });
  $("btnRetryCopy").addEventListener("click", async () => {
    if (!state.currentJobId) return;
    try {
      await api(`/api/split/jobs/${state.currentJobId}/copy`, { method: "POST" });
      activity(`任务 #${state.currentJobId} 重试复制（幂等）`);
      await refreshCurrentJob();
    } catch (e) { activity("重试复制失败：" + e.message, "err"); }
  });
  $("btnVerify").addEventListener("click", runVerify);

  const refreshAll = () => { loadHealth(); loadOverview(); refreshCurrentJob(); };
  $("btnRefresh").addEventListener("click", refreshAll);
  $("btnRefresh2").addEventListener("click", refreshAll);
}

function alert2(msg) {
  setMsg($("createMsg"), "❌ " + msg, "err");
}

// ---------------------------------------------------------------------------
// 轮询与启动
// ---------------------------------------------------------------------------

function startPolling() {
  if (state.timer) clearInterval(state.timer);
  state.timer = setInterval(async () => {
    await loadHealth();
    await loadOverview();
    if (state.currentJobId) await refreshCurrentJob();
  }, 1500);
}

async function init() {
  bindSplitActions();
  bindAppendForm();
  bindQueryForm();
  await loadHealth();
  await loadOverview();
  // 默认加载最近心跳，便于打开页面即看到父表查询效果
  $("queryForm").requestSubmit();
  startPolling();
  activity("工作台已就绪：可选择 heartbeat_202606 与切点 2026-06-15 开始演示");
}

document.addEventListener("DOMContentLoaded", init);
