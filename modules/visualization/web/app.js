/* =====================================================================
   IdeaFlow 工作台前端
   数据来源（全部同源，经 modules/visualization/server.py 代理）：
     /api/progress   编排器：快照 + edges + 事件增量（成员 3 装配）
     /api/job        需求模块：讨论、快照、草案、评审、规格（成员 2）
     /api/summary    终态总结（成员 3，未上线）
     /api/replay     按 seq 回放（成员 3，未上线）
   规则（文档 2 / 6.10 / 10.4）：
     缺字段显示「未提供」，前端不推断业务状态；不吞异常；写操作一律留痕。
   ===================================================================== */
"use strict";

/* ---------------------------------------------------------------- 0. 常量 */
const STATUS = {
  pending: { label: "pending", text: "待开始", color: "#9AA4B2", icon: "○" },
  running: { label: "running", text: "执行中", color: "#2F6FED", icon: "◐" },
  review: { label: "review", text: "待复核", color: "#7A5AF8", icon: "◑" },
  done: { label: "done", text: "已完成", color: "#1F9D63", icon: "●" },
  failed: { label: "failed", text: "失败", color: "#D64545", icon: "✕" },
  blocked: { label: "blocked", text: "阻塞", color: "#E08A00", icon: "⊘" },
  skipped: { label: "skipped", text: "已跳过", color: "#9AA4B2", icon: "⊘⊘" },
};

/* 九个阶段：key / 名称 / 数据来源（req = 需求模块，orch = 编排器） */
const STAGES = [
  { key: "discussion", name: "讨论", src: "req" },
  { key: "snapshot", name: "需求快照", src: "req" },
  { key: "draft", name: "方案草案", src: "req" },
  { key: "review", name: "评审整合", src: "req" },
  { key: "spec", name: "设计规格", src: "req" },
  { key: "plan", name: "任务计划", src: "orch" },
  { key: "graph", name: "依赖编排", src: "orch" },
  { key: "execution", name: "执行", src: "orch" },
  { key: "delivery", name: "交付确认", src: "orch" },
];
const STAGE_INDEX = Object.fromEntries(STAGES.map((s, i) => [s.key, i]));

/* 事件 → 阶段（表 2 的进入/完成条件） */
const ACTION_STAGE = {
  created: "discussion",
  snapshot_created: "snapshot", snapshot_confirmed: "snapshot",
  draft_created: "draft",
  spec_generated: "review", spec_confirmed: "spec", spec_reaudited: "spec",
  plan_validated: "plan", plan_confirmed: "plan", plan_edited: "plan", plan_returned: "plan",
  graph_built: "graph", graph_validated: "graph",
  task_started: "execution", task_dispatched: "execution", task_finished: "execution",
  task_done: "execution", task_failed: "execution", task_retried: "execution",
  task_paused: "execution", task_resumed: "execution",
  delivery_created: "delivery", delivery_confirmed: "delivery", delivery_rejected: "delivery",
};
const STAGE_DONE_ACTION = {
  discussion: "snapshot_created", snapshot: "snapshot_confirmed", draft: "draft_created",
  review: "spec_generated", spec: "spec_confirmed", plan: "plan_validated",
  graph: "graph_built", execution: "task_finished", delivery: "delivery_confirmed",
};
const GATE_LABEL = {
  plan_approval: "计划审批", spec_approval: "规格审批", delivery_confirm: "交付确认",
  task_execution: "人工任务", task_failed: "任务失败接管", plan_review: "计划评审",
};
const EDGE_STYLE = {
  force: { label: "force 前置", dash: "", color: "#9AA4B2" },
  data: { label: "data 数据", dash: "5 4", color: "#7A5AF8" },
  resource: { label: "resource 不阻塞", dash: "1 5", color: "#E08A00" },
};
/* 图编辑错误码（表 12） */
const GRAPH_ERRORS = {
  GRAPH_CYCLE: "编辑后成环", GRAPH_DANGLING: "引用了不存在的任务",
  GRAPH_SELF_DEP: "自依赖", GRAPH_DUP_ID: "任务编号重复",
  GRAPH_TASK_STARTED: "改动或删除已开始的任务",
};
/* 按钮可用矩阵（表 9）：对象状态 → 允许的操作 */
const OP_MATRIX = {
  pending: ["terminate"],
  running: ["return", "terminate"],
  review: ["approve", "return", "retry", "skip", "terminate"],
  failed: ["return", "retry", "skip", "terminate"],
  blocked: ["return", "retry", "skip", "terminate"],
  done: [], skipped: [],
};
const OP_LABEL = { approve: "批准", return: "退回", retry: "重试", skip: "跳过", terminate: "终止", pause: "暂停", resume: "恢复" };

/* ---------------------------------------------------------------- 1. 工具 */
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));
const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const MISSING = '<span class="badge missing">未提供</span>';
const isBlank = (v) => v == null || v === "" || (Array.isArray(v) && !v.length);
const missingIf = (v) => (isBlank(v) ? MISSING : esc(v));
const listIf = (arr, render) => (Array.isArray(arr) && arr.length
  ? arr.map(render).join("") : MISSING);

function fmtClock(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(11, 19);
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}
function fmtDur(seconds) {
  if (seconds == null || Number.isNaN(seconds)) return "—";
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m${Math.round(seconds % 60)}s`;
  return `${(seconds / 3600).toFixed(1)}h`;
}
function fmtAgo(ts) {
  if (!ts) return "—";
  const s = Math.max(0, (Date.now() - ts) / 1000);
  if (s < 1) return "刚刚";
  if (s < 60) return `${s.toFixed(1)}s 前`;
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  return `${Math.floor(s / 3600)} 小时前`;
}
function textOf(row) {
  if (row == null) return "";
  if (typeof row === "string") return row;
  return row.text || row.claim || row.message || row.summary || row.detail
    || row.question || row.name || JSON.stringify(row);
}
function badge(status) {
  const meta = STATUS[status] || { text: status || "未知", color: "#9AA4B2" };
  return `<span class="badge ${esc(status || "")}">${esc(meta.text)}</span>`;
}
function kpi(title, value, sub, tone) {
  return `<div class="kpi"><h4>${esc(title)}</h4>
    <div class="value">${value}</div>
    ${sub ? `<div class="sub ${tone || ""}">${sub}</div>` : ""}</div>`;
}

/* ---------------------------------------------------------------- 2. 状态 */
const S = {
  progress: null,          // /api/progress 快照
  job: null,               // /api/job 的 job 对象
  jobResult: null,         // job.result
  events: [],              // 累计事件
  cursor: 0,
  summary: null,           // /api/summary（未上线时保持 null）
  replay: null,            // 回放快照 {state, edges, at, seq}
  mode: "live",            // live | replay
  stage: "",               // 当前阶段 key
  view: "graph",           // process | graph | board
  selected: null,          // {type:'task'|'stage'|'delivery'|..., id}
  health: {},              // /api/agg/health
  lastSync: 0,
  staleMs: 0,
  errors: {},              // 各接口错误：{progress: {...}, job: {...}}
  editing: null,           // 图编辑：{mode:'add'|'del', from, type}
  zoom: "fit",             // "fit" 或数字
  onlyCritical: false,
  statusFilter: "",
  planVersion: null,
  busy: false,
  cursorForReplay: 0,
};

/* ---------------------------------------------------------------- 3. 接口层 */
async function api(path, options) {
  const response = await fetch(path, Object.assign({ headers: { Accept: "application/json" } }, options));
  const text = await response.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch { body = { raw: text }; }
  if (!response.ok) {
    const error = new Error((body && (body.message || body.error)) || `HTTP ${response.status}`);
    error.status = response.status;
    error.body = body;
    error.code = body && (body.error || (body.error && body.error.code));
    throw error;
  }
  return body;
}
const postJson = (path, payload) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
});
const patchJson = (path, payload) => api(path, {
  method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
});
const getJson = (path) => api(path);

function setError(channel, error) {
  S.errors[channel] = error ? { at: Date.now(), status: error.status || 0,
    code: error.code || "", message: error.message } : null;
}

async function pollProgress() {
  try {
    const data = await getJson(`/api/progress?since=${S.cursor}&limit=200`);
    S.progress = data;
    S.lastSync = Date.now();
    S.staleMs = 0;
    setError("progress", null);
    if (Array.isArray(data.event_log)) {
      const known = new Set(S.events.map((e) => e.seq));
      data.event_log.forEach((e) => { if (!known.has(e.seq)) S.events.push(e); });
      S.events.sort((a, b) => a.seq - b.seq);
      if (S.events.length > 2000) S.events = S.events.slice(-2000);
      S.cursor = data.next_since != null ? data.next_since
        : (S.events.length ? S.events[S.events.length - 1].seq : S.cursor);
    }
    render();
  } catch (error) {
    setError("progress", error);
    render();
  }
}

async function loadJob() {
  const jobId = jobIdFromUrl();
  if (!jobId) { S.job = null; S.jobResult = null; render(); return; }
  try {
    const data = await getJson(`/api/job?id=${encodeURIComponent(jobId)}`);
    S.job = (data && data.job) || null;
    S.jobResult = (S.job && S.job.result) || null;
    setError("job", null);
  } catch (error) {
    setError("job", error);
  }
  render();
}

async function loadHealth() {
  try {
    S.health = await getJson("/api/agg/health");
  } catch (error) {
    S.health = { ok: false };
  }
  render();
}

async function loadSummary() {
  if (S.summary) return;
  try {
    S.summary = await getJson("/api/summary");
  } catch (error) {
    S.summary = null;
    setError("summary", error);
  }
  render();
}

async function enterReplay(seq) {
  try {
    const data = await getJson(`/api/replay?seq=${seq}`);
    S.replay = { ...data, seq };
    S.mode = "replay";
    document.body.dataset.mode = "replay";
    render();
  } catch (error) {
    const code = (error.body && error.body.error) || error.code;
    if (error.status === 404) {
      toast("回放接口未上线（等成员 3 的 T-09）", "error");
    } else if (code === "SEQ_OUT_OF_RANGE") {
      toast("seq 超出范围", "error");
    } else {
      toast(`回放失败：${error.message}`, "error");
    }
  }
}
function exitReplay() {
  S.mode = "live";
  S.replay = null;
  delete document.body.dataset.mode;
  render();
}

/* ---------------------------------------------------------------- 4. 派生数据 */
/* 回放与实时不混用（文档 5.2）：所有展示都从 viewState() 取，同一屏不混两份数据 */
const viewState = () => (S.mode === "replay" && S.replay && S.replay.state)
  ? S.replay.state : (S.progress || {});
const tasks = () => { const s = viewState(); return Array.isArray(s.tasks) ? s.tasks : []; };
const edges = () => {
  if (S.mode === "replay" && S.replay && Array.isArray(S.replay.edges)) return S.replay.edges;
  const s = viewState();
  return Array.isArray(s.edges) ? s.edges : [];
};
const layers = () => { const s = viewState(); return Array.isArray(s.layers) ? s.layers : []; };
const decisions = () => { const s = viewState(); return Array.isArray(s.decisions) ? s.decisions : null; };
const delivery = () => viewState().delivery || null;
const discussion = () => (S.jobResult && S.jobResult.discussion) || null;
const taskById = (id) => tasks().find((t) => t.task_id === id) || null;
const sourceEdges = () => edges();

function totalSeconds() {
  const started = S.progress && S.progress.started_at;
  if (!started) return null;
  const end = (S.progress.finished_at) || (S.summary && S.summary.duration && S.summary.duration.end);
  const t0 = new Date(started).getTime();
  const t1 = end ? new Date(end).getTime() : Date.now();
  if (Number.isNaN(t0) || Number.isNaN(t1)) return null;
  return Math.max(0, (t1 - t0) / 1000);
}

/* 阶段状态：需求侧取 job，编排侧取事件与快照（文档 3.4：由事件驱动，不猜状态） */
function computeStages() {
  const result = S.jobResult || {};
  const jobState = S.job && S.job.state;
  const jobMissing = !S.job;
  const events = S.events;
  const seen = (action) => events.some((e) => e.action === action);
  const firstAt = (action) => { const e = events.find((x) => x.action === action); return e ? e.ts : null; };
  const lastAt = (action) => { const list = events.filter((x) => x.action === action); return list.length ? list[list.length - 1].ts : null; };
  const progress = viewState() || {};
  const waiting = progress.waiting_on || null;
  const counts = (result.snapshot && result.snapshot.counts) || {};
  const items = (result.snapshot && Array.isArray(result.snapshot.items)) ? result.snapshot.items : [];
  const drafts = Array.isArray(result.drafts) ? result.drafts : [];
  const spec = result.spec || null;
  const planReview = progress.plan_review || null;

  const stages = STAGES.map((stage) => ({
    ...stage, state: "pending", meta: "未开始", at: null, blocked: null, count: 0,
  }));
  const by = (key) => stages[STAGE_INDEX[key]];

  /* ---- 前五阶段：需求模块 ---- */
  if (jobMissing) {
    stages.slice(0, 5).forEach((s) => { s.state = "pending"; s.meta = "需求模块未提供"; });
  } else {
    const snapshotDone = !!result.snapshot;
    const snapConfirmed = seeAction("snapshot_confirmed") || (spec && spec.snapshot_confirmed);
    Object.assign(by("discussion"), {
      state: snapshotDone ? "done" : (jobState === "running" ? "running" : "pending"),
      meta: snapshotDone ? "已生成快照" : (jobState === "running" ? "进行中" : "未开始"),
      at: firstAt("snapshot_created"),
    });
    Object.assign(by("snapshot"), {
      state: snapshotDone ? "done" : (jobState === "running" ? "running" : "pending"),
      meta: snapshotDone ? `${items.length} 条目` : (jobState === "running" ? "解析中" : "未开始"),
      count: items.length, at: firstAt("snapshot_created"),
    });
    Object.assign(by("draft"), {
      state: drafts.length >= 2 ? "done" : (snapshotDone ? "running" : "pending"),
      meta: drafts.length ? `${drafts.length} 组 · ${drafts.reduce((n, d) => n + (d.attempts || 0), 0)} 次重试` : "未开始",
      at: null,
    });
    Object.assign(by("review"), {
      state: result.reviews ? "done" : (drafts.length >= 2 ? "running" : "pending"),
      meta: result.reviews ? "已评审" : "未开始",
    });
    Object.assign(by("spec"), {
      state: spec ? (spec.status === "awaiting_human" ? "waiting"
        : (spec.status === "confirmed" ? "done" : "running")) : "pending",
      meta: spec ? `v${spec.version} · ${spec.status === "awaiting_human" ? "待确认" : (spec.status === "confirmed" ? "已确认" : "草稿")}` : "未开始",
      at: firstAt("spec_generated"),
    });
  }

  /* ---- 后四阶段：编排器 ---- */
  const status = progress.status;
  const term = tasks().length > 0 && tasks().every((t) => ["done", "skipped"].includes(t.status));
  const graphBuilt = !!progress.graph_id || seeAction("graph_built");
  const planDone = !!planReview || seeAction("plan_validated") || seeAction("plan_confirmed")
    || !!progress.plan_id;
  const planMeta = planDone
    ? ([progress.plan_version != null ? `v${progress.plan_version}` : null,
        waiting && waiting.gate_type === "plan_approval" ? "待批" : null].filter(Boolean).join(" · ") || "已生成")
    : "未开始";
  Object.assign(by("plan"), {
    state: planDone ? (waiting && waiting.gate_type === "plan_approval" ? "waiting" : "done")
      : (seeAction("spec_confirmed") || (spec && spec.status === "confirmed") ? "running" : "pending"),
    meta: planMeta,
    at: lastAt("plan_validated"),
    blocked: planReview && planReview.issues && planReview.issues.length
      ? `计划评审 ${planReview.issues.length} 项待处理` : null,
  });
  Object.assign(by("graph"), {
    state: graphBuilt ? "done" : (planDone ? "running" : "pending"),
    meta: graphBuilt ? `${edges().length} 边 · ${layers().length} 层` : "未开始",
    at: lastAt("graph_built"),
  });
  const started = tasks().some((t) => ["running", "review", "done", "failed", "blocked"].includes(t.status));
  Object.assign(by("execution"), {
    state: started ? (term ? "done" : (waiting ? "waiting" : "running")) : (graphBuilt ? "running" : "pending"),
    meta: waiting && ["task_execution", "task_failed"].includes(waiting.gate_type)
      ? `${tasks().filter((t) => t.status === "done").length}/${tasks().length} 完成`
      : (started ? `${tasks().filter((t) => t.status === "done").length}/${tasks().length} 完成` : "未开始"),
    at: firstAt("task_dispatched"),
    blocked: waiting && ["task_execution", "task_failed"].includes(waiting.gate_type)
      ? `${GATE_LABEL[waiting.gate_type] || waiting.gate_type}：${waiting.object_id}` : null,
  });
  const dlv = delivery();
  const deliveryStarted = !!dlv || seeAction("delivery_created")
    || ["delivery_pending", "completed"].includes(status);
  Object.assign(by("delivery"), {
    state: dlv && dlv.status === "confirmed" ? "done"
      : (deliveryStarted ? (status === "delivery_pending" ? "waiting" : "running") : "pending"),
    meta: dlv ? `${dlv.delivery_id} · ${dlv.status === "confirmed" ? "已确认" : "待确认"}`
      : (deliveryStarted ? "等待生成交付记录" : "未开始"),
    at: lastAt("delivery_created"),
    blocked: status === "delivery_pending" ? "等待人工确认交付" : null,
  });

  function seeAction(action) { return seen(action); }
  return stages;
}

/* 质量门禁汇总（表 2 / 7.3）：契约、规格自审查、计划评审 */
function gateSummary() {
  const result = S.jobResult || {};
  const audits = Array.isArray(result.audits) ? result.audits : null;
  const planReview = viewState().plan_review || null;
  const rows = [];
  rows.push({
    key: "contract", label: "契约",
    state: S.errors.progress ? "unknown" : "ok",
    detail: S.errors.progress ? "编排器不可用" : "已连接",
  });
  if (!audits) {
    rows.push({ key: "audit", label: "自审查", state: "unknown", detail: "未提供" });
  } else {
    const blocking = audits.reduce((n, a) => n + ((a.counts && a.counts.blocking) || 0), 0);
    const failed = audits.filter((a) => a.passed === false).length;
    rows.push({ key: "audit", label: "自审查", state: failed || blocking ? "warn" : "ok",
      detail: failed ? `${blocking} 阻断` : (audits.length ? "通过" : "无记录") });
  }
  if (!planReview) {
    rows.push({ key: "plan", label: "计划评审", state: "unknown", detail: "未提供" });
  } else {
    const n = (planReview.issues || []).length;
    rows.push({ key: "plan", label: "计划评审", state: n ? "warn" : "ok",
      detail: n ? `${n} 项待处理` : "无问题" });
  }
  return rows;
}

/* 关键路径：按估时求最长路径（resource 边不参与，文档 4.2 / 5.4） */
function criticalPath() {
  const byId = new Map(tasks().map((t) => [t.task_id, t]));
  const weight = (id) => {
    const t = byId.get(id);
    return t && typeof t.estimate_days === "number" ? t.estimate_days : 1;
  };
  const inbound = new Map();
  sourceEdges().filter((e) => e.type !== "resource").forEach((e) => {
    if (!inbound.has(e.to)) inbound.set(e.to, []);
    inbound.get(e.to).push(e.from);
  });
  const memo = new Map();
  const best = (id, guard = new Set()) => {
    if (memo.has(id)) return memo.get(id);
    if (guard.has(id)) return { total: weight(id), path: [id] };
    guard.add(id);
    let bestPre = { total: 0, path: [] };
    (inbound.get(id) || []).forEach((pre) => {
      const cand = best(pre, guard);
      if (cand.total > bestPre.total) bestPre = cand;
    });
    guard.delete(id);
    const out = { total: bestPre.total + weight(id), path: [...bestPre.path, id] };
    memo.set(id, out);
    return out;
  };
  let top = { total: 0, path: [] };
  tasks().forEach((t) => { const cand = best(t.task_id); if (cand.total > top.total) top = cand; });
  return { nodes: new Set(top.path), edges: new Set(top.path.slice(1).map((id, i) => `${top.path[i]}->${id}`)), total: top.total };
}

/* 交付三态（表 14）：任一 exit_code≠0 → failed；有证据且全 0 → passed；无证据 → unverified */
function acceptanceOf(item, task) {
  if (item && item.acceptance) return item.acceptance;
  const evidence = (task && Array.isArray(task.evidence)) ? task.evidence : [];
  if (!evidence.length) return "unverified";
  return evidence.some((e) => Number(e.exit_code) !== 0) ? "failed" : "passed";
}
function acceptanceBadge(state) {
  const map = { passed: ["passed", "passed 通过"], failed: ["failed", "failed 失败"], unverified: ["unverified", "unverified 无证据"] };
  const [cls, label] = map[state] || ["unverified", state || "未提供"];
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}

/* ---------------------------------------------------------------- 5. 渲染：顶栏与左栏 */
function renderTopbar() {
  const p = viewState() || {};
  const mode = p.mode;
  const badgeEl = $("#modeBadge");
  if (mode === "mock" || mode === "live") {
    badgeEl.dataset.mode = mode;
    badgeEl.textContent = `${mode}${p.model ? " · " + p.model : ""}`;
  } else {
    badgeEl.dataset.mode = "missing";
    badgeEl.textContent = "mode 未提供";
  }

  const healthEl = $("#healthChip");
  const orch = (S.health && S.health.orchestrator) || null;
  const req = (S.health && S.health.requirements) || null;
  const stale = S.lastSync ? (Date.now() - S.lastSync) / 1000 : null;
  let state = "unknown";
  let text = "连接中";
  if (S.errors.progress) { state = "down"; text = "编排器不可用"; }
  else if (!orch) { state = "warn"; text = "健康检查中"; }
  else if (orch.ok && (!req || req.ok)) { state = "ok"; text = "服务正常"; }
  else if (orch.ok && req && !req.ok) { state = "warn"; text = "需求模块不可用"; }
  else { state = "down"; text = "编排器不可用"; }
  healthEl.dataset.state = state;
  $("#healthText").textContent = text;
  const age = $("#syncAge");
  age.textContent = stale == null ? "同步 —" : `同步 ${stale.toFixed(1)}s 前`;
  healthEl.dataset.stale = stale == null ? "" : (stale > 15 ? "bad" : (stale > 5 ? "warn" : ""));

  const runSel = $("#runSel");
  const instance = p.instance_id || "";
  if (runSel.dataset.value !== instance) {
    runSel.dataset.value = instance;
    runSel.innerHTML = instance
      ? `<option value="${esc(instance)}">${esc(instance)}${p.plan_id ? " · " + esc(p.plan_id) : ""}</option>`
      : '<option value="">—</option>';
  }
  const jobId = jobIdFromUrl();
  $("#projectSel").title = jobId ? `job ${jobId}` : "未绑定需求模块 job";
}

function renderRail() {
  const stages = computeStages();
  const list = $("#stageList");
  list.innerHTML = stages.map((stage) => `
    <li>
      <button class="stage-item" data-stage="${stage.key}"
              aria-current="${S.stage === stage.key ? "true" : "false"}">
        <span class="dot ${stage.state}"></span>
        <span class="stage-main">
          <span class="stage-name">${esc(stage.name)}</span>
          <span class="stage-meta" title="${esc(stage.meta)}">${esc(stage.meta)}</span>
          ${stage.blocked ? `<span class="stage-blocked">${esc(stage.blocked)}</span>` : ""}
        </span>
      </button>
    </li>`).join("");

  const gates = gateSummary();
  const pending = gates.filter((g) => g.state === "warn").length
    + gates.filter((g) => g.state === "unknown").length;
  $("#gateCount").textContent = pending ? `${pending} 项待处理` : "无";
  const replaySub = $("#replaySub");
  replaySub.textContent = S.mode === "replay" ? `seq ${S.replay ? S.replay.seq : "—"}` : "只读";
}

/* ---------------------------------------------------------------- 6. 渲染：主区 */
function renderMainHead() {
  $("#btnLive").classList.toggle("on", S.mode === "live");
  $("#btnReplayMode").classList.toggle("on", S.mode === "replay");
  const gates = gateSummary();
  $("#gatesMini").innerHTML = `<span>质量门禁：</span>` + gates.map((g) => {
    const cls = g.state === "ok" ? "ok" : (g.state === "warn" ? "warn" : "");
    const mark = g.state === "ok" ? "✓" : (g.state === "warn" ? "△" : "?");
    return `<span class="gate-pill ${cls}" title="${esc(g.detail)}">${esc(g.label)} ${mark}${g.state === "warn" ? " " + esc(g.detail) : ""}</span>`;
  }).join("");
}

function render() {
  renderTopbar();
  renderRail();
  renderMainHead();
  renderStageTabs();
  renderView();
  renderInspector();
  renderStatusbar();
  renderReplayBar();
}

function renderStageTabs() {
  $$("#viewTabs button").forEach((btn) => {
    btn.classList.toggle("on", btn.dataset.view === S.view);
  });
  ["process", "graph", "board"].forEach((key) => {
    $("#view-" + key).hidden = key !== S.view;
  });
}

function renderView() {
  if (S.view === "process") renderProcess();
  else if (S.view === "graph") renderGraph();
  else renderBoard();
  renderOverlay();
}

/* 空 / 加载 / 错误三态（表 6） */
function renderOverlay() {
  const overlay = $("#overlay");
  const hasRun = !!(S.progress && S.progress.total);
  let show = false;
  let title = "";
  let text = "";
  let retry = false;

  if (S.errors.progress && !S.progress) {
    show = true;
    title = "编排器不可用";
    text = `${S.errors.progress.message}。请确认编排器已启动（python modules/orchestrator/python/agent.py serve）。`;
    retry = true;
  } else if (!hasRun && S.mode === "live") {
    show = true;
    title = "从一句话或规格开始";
    text = "还没有运行实例：先启动编排器并 POST /api/start，或打开一个已有的 run_id。";
    retry = true;
  } else if (S.view === "graph" && !edges().length && hasRun) {
    show = true;
    title = "本阶段不产生依赖图";
    text = "依赖图取自编排器的 edges / layers；讨论、快照、草案、评审、规格五个阶段的数据在需求模块，本阶段请用「看板」或「流程」查看。";
  }
  overlay.hidden = !show;
  if (show) {
    $("#overlayTitle").textContent = title;
    $("#overlayText").textContent = text;
    $("#overlayRetry").hidden = !retry;
  }
}

/* ---------- 流程视图：阶段为行，时间为轴 ---------- */
function renderProcess() {
  const stages = computeStages();
  const maxSeconds = Math.max(1, ...stages.map((s) => stageSeconds(s)));
  const rows = stages.map((stage) => {
    const seconds = stageSeconds(stage);
    const pct = Math.max(2, Math.round((seconds / maxSeconds) * 100));
    const barClass = stage.state === "done" ? "done" : stage.state === "waiting" ? "waiting"
      : (stage.state === "failed" || stage.state === "blocked") ? "failed" : (stage.state === "pending" ? "pending" : "");
    return `<div class="flow-row" data-stage="${stage.key}" aria-current="${S.stage === stage.key ? "true" : "false"}">
      <div class="flow-name"><span class="dot ${stage.state}"></span>${esc(stage.name)}</div>
      <div class="flow-track"><div class="flow-bar ${barClass}" style="width:${pct}%"></div></div>
      <div class="flow-meta">${esc(stage.meta)}${stage.blocked ? `<div class="flow-blocked">${esc(stage.blocked)}</div>` : ""}</div>
    </div>`;
  }).join("");
  $("#view-process").innerHTML = `<div class="flow">${rows}</div>`;
}
function stageSeconds(stage) {
  const start = stage.at ? new Date(stage.at).getTime() : null;
  const next = STAGES[STAGE_INDEX[stage.key] + 1];
  if (!start) return stage.state === "pending" ? 0 : 1;
  const endAt = next && next.at ? new Date(next.at).getTime() : Date.now();
  return Math.max(1, (endAt - start) / 1000);
}

/* ---------- 依赖图 ---------- */
const NODE_W = 152, NODE_H = 64, GAP_X = 96, GAP_Y = 22, PAD = 24;

function renderGraph() {
  const host = $("#view-graph");
  if (!edges().length && !tasks().length) { host.innerHTML = ""; return; }
  const L = layers().length ? layers() : fallbackLayers();
  const crit = criticalPath();
  const editing = S.editing;
  const maxRows = Math.max(1, ...L.map((l) => l.length));
  const width = PAD * 2 + L.length * NODE_W + Math.max(0, L.length - 1) * GAP_X + 40;
  const height = PAD * 2 + maxRows * NODE_H + Math.max(0, maxRows - 1) * GAP_Y + 24;

  const pos = new Map();
  L.forEach((layer, li) => {
    const offset = (maxRows - layer.length) / 2;
    layer.forEach((id, ri) => {
      pos.set(id, {
        x: PAD + li * (NODE_W + GAP_X),
        y: PAD + (ri + offset) * (NODE_H + GAP_Y),
      });
    });
  });

  const available = Math.max(420, ($("#view-graph").clientWidth || 900) - 36);
  const zoom = S.zoom === "fit" ? Math.min(1, available / width) : S.zoom;
  const compact = zoom < 0.6;
  const parts = [];
  /* 层头 */
  L.forEach((layer, li) => {
    parts.push(`<text x="${PAD + li * (NODE_W + GAP_X)}" y="${PAD - 8}" font-size="11" fill="#6B7280">第 ${li + 1} 层 · 并行 ${layer.length}</text>`);
    if (li) {
      const x = PAD + li * (NODE_W + GAP_X) - GAP_X / 2;
      parts.push(`<line x1="${x}" y1="${PAD - 4}" x2="${x}" y2="${height - 16}" stroke="#EDF0F4" stroke-dasharray="3 6" />`);
    }
  });

  /* 边 */
  sourceEdges().forEach((edge, index) => {
    const from = pos.get(edge.from);
    const to = pos.get(edge.to);
    if (!from || !to) return;
    const style = EDGE_STYLE[edge.type] || EDGE_STYLE.force;
    const x1 = from.x + NODE_W, y1 = from.y + NODE_H / 2;
    const x2 = to.x, y2 = to.y + NODE_H / 2;
    const mx = (x1 + x2) / 2;
    const onCrit = crit.edges.has(`${edge.from}->${edge.to}`);
    const targetStatus = (taskById(edge.to) || {}).status;
    const bad = targetStatus === "failed" || targetStatus === "blocked";
    const color = bad ? "#D64545" : (onCrit && !compact ? "#2F6FED" : style.color);
    parts.push(`<path class="edge" data-edge="${index}" d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}"
      fill="none" stroke="${color}" stroke-width="${onCrit && !compact ? 2.4 : 1.6}"
      stroke-dasharray="${style.dash}" ${editing && editing.mode === "del" ? 'style="cursor:pointer"' : ""} />`);
    if (!compact) {
      parts.push(`<circle cx="${x2}" cy="${y2}" r="2.5" fill="${color}" />`);
    }
  });

  /* 节点 */
  tasks().forEach((task) => {
    const at = pos.get(task.task_id);
    if (!at) return;
    const meta = STATUS[task.status] || STATUS.pending;
    const selected = S.selected && S.selected.id === task.task_id;
    const isCrit = crit.nodes.has(task.task_id);
    const role = task.suggested_role || "ai";
    const coarse = typeof task.estimate_days === "number" && task.estimate_days > 3;
    const evidenceState = acceptanceOf(null, task);
    parts.push(`<g class="node-card" data-task="${esc(task.task_id)}" data-selected="${selected}"
        transform="translate(${at.x},${at.y})">
      <title>${esc(task.task_id)} ${esc(task.name)}
来源：${esc((task.requirement_refs || []).join(" / ") || "未提供")} · ${esc((task.design_refs || []).join(" / ") || "未提供")}
验收：${esc((task.acceptance_items || []).join("；") || "未提供")}</title>
      <rect class="node-body" width="${NODE_W}" height="${NODE_H}" rx="8" fill="#fff"
            stroke="${isCrit && !compact ? "#2F6FED" : "#E3E6EB"}" stroke-width="${isCrit && !compact ? 2 : 1.4}" />
      <rect width="4" height="${NODE_H}" rx="2" fill="${meta.color}" />
      <text x="12" y="20" font-size="12.5" font-weight="600" fill="#1B1F27">${esc(task.name || task.task_id).slice(0, 14)}</text>
      ${compact ? "" : `<text x="12" y="38" font-size="11.5" fill="#6B7280">${esc((task.design_refs || [])[0] || "M-未提供")} · ${task.estimate_days != null ? esc(task.estimate_days) + " 天" : "估时未提供"}</text>`}
      <g transform="translate(12,${compact ? 30 : 44})">
        <rect width="${NODE_W - 24}" height="14" rx="3" fill="${meta.color}" opacity="0.12" />
        <text x="5" y="11" font-size="10.5" fill="${meta.color}">${esc(meta.text)} · ${esc(role)}${coarse && !compact ? " · 粒度偏粗" : ""}${task.artifact_ids && task.artifact_ids.length ? " · ART" : ""}</text>
      </g>
      ${task.evidence && task.evidence.length ? `<circle cx="${NODE_W - 12}" cy="12" r="4" fill="${evidenceState === "failed" ? "#D64545" : "#1F9D63"}" />` : ""}
    </g>`);
  });

  const svgW = Math.round(width * zoom);
  const svgH = Math.round(height * zoom);
  host.innerHTML = `
    <div class="graph-shell">
      <div class="graph-toolbar">
        <span class="title">依赖图 · 按层并排</span>
        ${S.mode === "replay" ? '<span class="edit-hint">回放只读</span>' : ""}
        ${editing ? `<span class="edit-hint">${editing.mode === "add" ? `加边：先点起点，再点终点（类型 ${editing.type}）` : "删边：点击要删除的连线"}</span>` : ""}
        <span class="grow"></span>
        <button class="tool" id="toolEdit" ${S.mode === "replay" ? "disabled" : ""}>${editing ? "退出编辑" : "编辑"}</button>
        <button class="tool ${S.onlyCritical ? "on" : ""}" id="toolCrit">仅关键路径</button>
        <select class="tool" id="filterStatus" aria-label="按状态过滤">
          <option value="">全部状态</option>
          ${Object.entries(STATUS).map(([k, v]) => `<option value="${k}" ${S.statusFilter === k ? "selected" : ""}>${v.text}</option>`).join("")}
        </select>
        <button class="tool" id="zoomOut">−</button>
        <button class="tool" id="zoomReset">${Math.round(zoom * 100)}%</button>
        <button class="tool" id="zoomIn">+</button>
      </div>
      <div class="graph-canvas" data-editing="${editing ? "true" : "false"}">
        <svg width="${svgW}" height="${svgH}" viewBox="0 0 ${width} ${height}">${parts.join("")}</svg>
      </div>
      <div class="graph-legend">
        ${Object.values(EDGE_STYLE).map((s) => `<span class="legend-item"><span class="legend-swatch" style="border-top-color:${s.color};border-top-style:${s.dash ? "dashed" : "solid"};${s.dash === "1 5" ? "border-top-style:dotted" : ""}"></span>${s.label}</span>`).join("")}
        <span class="legend-item"><span class="legend-dot" style="background:#9AA4B2"></span>pending</span>
        <span class="legend-item"><span class="legend-dot" style="background:#2F6FED"></span>running</span>
        <span class="legend-item"><span class="legend-dot" style="background:#7A5AF8"></span>review</span>
        <span class="legend-item"><span class="legend-dot" style="background:#1F9D63"></span>done</span>
        <span class="legend-item"><span class="legend-dot" style="background:#D64545"></span>failed</span>
        <span class="legend-item"><span class="legend-dot" style="background:#E08A00"></span>blocked</span>
      </div>
    </div>`;

  /* 交互：节点 / 边 / 工具 */
  $$("#view-graph .node-card").forEach((node) => {
    node.addEventListener("click", () => onNodeClick(node.dataset.task));
  });
  $$("#view-graph .edge").forEach((path) => {
    path.addEventListener("click", (ev) => {
      if (!S.editing || S.editing.mode !== "del") return;
      ev.stopPropagation();
      const edge = sourceEdges()[Number(path.dataset.edge)];
      if (edge) askDeleteEdge(edge);
    });
  });
  $("#toolEdit").addEventListener("click", toggleEditMode);
  $("#toolCrit").addEventListener("click", () => { S.onlyCritical = !S.onlyCritical; render(); });
  $("#filterStatus").addEventListener("change", (ev) => { S.statusFilter = ev.target.value; render(); });
  const nudge = (delta) => {
    const base = S.zoom === "fit" ? Math.min(1, available / width) : S.zoom;
    S.zoom = Math.min(1.6, Math.max(0.4, base + delta));
    render();
  };
  $("#zoomIn").addEventListener("click", () => nudge(0.1));
  $("#zoomOut").addEventListener("click", () => nudge(-0.1));
  $("#zoomReset").addEventListener("click", () => { S.zoom = "fit"; render(); });
}

function fallbackLayers() {
  /* 后端没给 layers 时的兜底：按 edges 求最长路径（resource 不参与） */
  const ids = tasks().map((t) => t.task_id);
  const level = new Map(ids.map((id) => [id, 0]));
  const ins = new Map();
  sourceEdges().filter((e) => e.type !== "resource").forEach((e) => {
    if (!ins.has(e.to)) ins.set(e.to, []);
    ins.get(e.to).push(e.from);
  });
  for (let i = 0; i < ids.length; i += 1) {
    ids.forEach((id) => {
      (ins.get(id) || []).forEach((pre) => {
        level.set(id, Math.max(level.get(id), (level.get(pre) || 0) + 1));
      });
    });
  }
  const max = Math.max(0, ...level.values());
  const out = [];
  for (let i = 0; i <= max; i += 1) out.push(ids.filter((id) => level.get(id) === i));
  return out.filter((l) => l.length);
}

/* ---------- 看板 ----------
   前五个阶段（需求侧）承载作业 1 的三块：讨论/主张/异议/共识 + 快照 + 规格；
   后四个阶段（编排侧）承载作业 2/3：计划、证据、交付。 */
function renderBoard() {
  const host = $("#view-board");
  const stage = S.stage || "discussion";
  const idx = STAGE_INDEX[stage];
  const blocks = [boardKpis()];
  if (idx <= STAGE_INDEX.spec) {
    if (idx <= STAGE_INDEX.review) blocks.push(discussionBlock());
    blocks.push(roleClaimsBlock(), stanceMatrixBlock(), objectionBlock(), questionBlock());
    if (idx >= STAGE_INDEX.snapshot) blocks.push(snapshotBlock());
    if (idx >= STAGE_INDEX.draft && idx <= STAGE_INDEX.review) blocks.push(draftsBlock());
    if (idx >= STAGE_INDEX.spec) blocks.push(specBlock());
  } else {
    if (idx >= STAGE_INDEX.delivery) blocks.push(deliveryBlock());
    blocks.push(planBlock());
    if (idx >= STAGE_INDEX.execution) blocks.push(evidenceBlock());
  }
  host.innerHTML = `<div class="board">${blocks.join("")}</div>`;
  bindBoard();
}

function boardKpis() {
  const p = viewState() || {};
  const gates = gateSummary();
  const warn = gates.filter((g) => g.state === "warn").length;
  const unknown = gates.filter((g) => g.state === "unknown").length;
  const total = p.total || 0;
  const done = p.done || 0;
  const waiting = p.waiting_on ? 1 : 0;
  const coverage = S.summary && S.summary.coverage;
  return `<div class="board-cards">
    ${kpi("进度", `${done}/${total}`, total ? `${p.percent != null ? p.percent + "%" : "—"} · 失败 ${p.failed || 0} · 阻塞 ${p.blocked || 0}` : "未提供")}
    ${kpi("人工介入", `${waiting}`, p.waiting_on ? `等待 ${GATE_LABEL[p.waiting_on.gate_type] || p.waiting_on.gate_type}：${esc(p.waiting_on.object_id)}` : "无等待", waiting ? "warn" : "")}
    ${kpi("成本", "未提供", "token / 调用数需要 /api/metrics（P3）", "")}
    ${kpi("质量", `${warn}`, `${gates.map((g) => g.label + (g.state === "ok" ? "✓" : g.state === "warn" ? "△" : "?")).join(" · ")}${unknown ? " · 未提供 " + unknown : ""}${coverage ? ` · 覆盖 ${coverage.with_evidence}/${coverage.requirements}` : ""}`, warn ? "warn" : "")}
  </div>`;
}

/* 作业 1：讨论时间线（/api/job → result.discussion.events，按阶段分组） */
function discussionBlock() {
  const disc = discussion();
  const events = (disc && Array.isArray(disc.events)) ? disc.events : null;
  const logs = (S.job && Array.isArray(S.job.logs)) ? S.job.logs : null;
  const rows = [];
  if (events) {
    events.slice(-40).forEach((e) => rows.push({
      at: e.ts, stage: e.stage || "", round: e.round, actor: e.actor,
      action: e.action, detail: e.detail,
    }));
  } else if (logs) {
    logs.slice(-40).forEach((row) => rows.push({
      at: null, stage: "", round: null, actor: "", action: "", detail: textOf(row),
      atLabel: row.at != null ? row.at + "s" : "",
    }));
  }
  const head = disc
    ? `第 ${esc(disc.round ?? "—")} 轮 · 阶段 ${esc(disc.stage || "未提供")}`
    : (S.job ? `job ${esc(S.job.state)}` : "需求模块未提供");
  return `<section class="section"><header><h3>讨论时间线</h3><span class="grow"></span>
      <span class="muted">${head}</span></header>
    <div class="body">${rows.length
      ? `<ul class="insp-list">${rows.map((r) => `<li>
          <span class="mono">${esc(r.atLabel || (r.at ? fmtClock(r.at) : "—"))}</span>
          ${r.stage ? `<span class="badge kind">${esc(r.stage)}</span>` : ""}
          ${r.round != null ? `<span class="muted mono">R${esc(r.round)}</span>` : ""}
          ${r.actor ? `<span class="muted">${esc(String(r.actor).replace("human:", ""))}</span>` : ""}
          ${r.action ? `<span class="mono">${esc(r.action)}</span>` : ""}
          <div>${esc(r.detail || "").slice(0, 160)}</div></li>`).join("")}</ul>`
      : `<p class="insp-empty">未提供：/api/job 的 result.discussion.events 为空。</p>`}</div></section>`;
}

/* 作业 1：角色主张（角色 × 参与度 + 主张清单） */
function roleClaimsBlock() {
  const disc = discussion();
  if (!disc) {
    return `<section class="section"><header><h3>角色主张</h3></header>
      <div class="body"><p class="insp-empty">未提供：/api/job 未返回 discussion。</p></div></section>`;
  }
  const roles = Array.isArray(disc.roles) ? disc.roles : [];
  const claims = Array.isArray(disc.claims) ? disc.claims : [];
  const assumptions = Array.isArray(disc.assumptions) ? disc.assumptions : [];
  const roleRows = roles.map((r) => `<tr>
      <td>${esc(r.name || r.id)}<div class="muted" style="font-size:11px">${esc(r.focus || "")}</div></td>
      <td class="mono">${esc(r.claims ?? 0)}</td>
      <td class="mono">${esc(r.objections ?? 0)}</td>
      <td class="mono">${esc(r.stances ?? 0)}</td>
      <td>${r.participated ? '<span class="badge passed">已参与</span>' : '<span class="badge unverified">未参与</span>'}</td>
    </tr>`).join("");
  const claimRows = claims.slice(0, 24).map((c) => `<tr>
      <td class="mono">${esc(c.id || "—")}</td>
      <td>${esc(c.role || "")}</td>
      <td>${esc(textOf(c))}</td>
      <td class="muted">${esc(c.reason || c.basis || "")}</td>
    </tr>`).join("");
  return `<section class="section"><header><h3>角色主张</h3><span class="grow"></span>
      <span class="muted">${roles.filter((r) => r.participated).length}/${roles.length} 个角色发言 · ${claims.length} 条主张</span></header>
    <div class="body${roleRows ? " flush" : ""}">
      ${roleRows ? `<table class="grid"><thead><tr><th>角色</th><th>主张</th><th>异议</th><th>立场</th><th>参与</th></tr></thead><tbody>${roleRows}</tbody></table>` : ""}
      ${claimRows ? `<table class="grid" style="margin-top:12px"><thead><tr><th>编号</th><th>提出者</th><th>主张</th><th>依据</th></tr></thead><tbody>${claimRows}</tbody></table>` : `<p class="insp-empty" style="padding:12px 16px">未提供：claims 为空。</p>`}
      ${assumptions.length ? `<div class="body"><span class="muted">假设 ${assumptions.length} 条：</span>${assumptions.slice(0, 6).map((a) => `<span class="badge kind">${esc(textOf(a)).slice(0, 40)}</span>`).join(" ")}</div>` : ""}
    </div></section>`;
}

/* 作业 1：共识矩阵（角色 × 方案，四态：agree / conditional / oppose / unreviewed） */
const STANCE_LABEL = { agree: "赞同", conditional: "有条件", oppose: "反对", disagree: "反对", unreviewed: "未评审" };
const STANCE_CLASS = { agree: "passed", conditional: "blocked", oppose: "failed", disagree: "failed", unreviewed: "unverified" };
const CONSENSUS_CLASS = {
  consensus: "passed", conditional: "blocked", pending_verification: "unverified", no_consensus: "failed",
};

function stanceMatrixBlock() {
  const disc = discussion();
  const stances = disc && disc.stances;
  const options = (disc && Array.isArray(disc.options)) ? disc.options : null;
  if (!stances || !Object.keys(stances).length) {
    return `<section class="section"><header><h3>共识矩阵</h3></header>
      <div class="body"><p class="insp-empty">未提供：/api/job 的 discussion.stances 为空（无讨论或尚未签署立场）。</p></div></section>`;
  }
  const optionIds = options && options.length
    ? options.map((o) => o.id || o.key || o)
    : Object.keys(Object.values(stances)[0] || {});
  const labelOf = (id) => {
    const row = (options || []).find((o) => (o.id || o.key || o) === id);
    return row ? (row.name || row.text || id) : id;
  };
  /* 真实 board.stances 以角色 id 为键（product / tech …），显示用 roles[].name */
  const roles = Array.isArray(disc.roles) && disc.roles.length
    ? disc.roles.map((r) => ({ id: r.id, name: r.name || r.id }))
    : Object.keys(stances).map((key) => ({ id: key, name: key }));
  const cells = roles.map((role) => {
    const row = stances[role.id] || stances[role.name] || {};
    return `<tr><td>${esc(role.name)}</td>${optionIds.map((id) => {
      const value = row[id] || "unreviewed";
      return `<td><span class="badge ${STANCE_CLASS[value] || "unverified"}">${esc(STANCE_LABEL[value] || value)}</span></td>`;
    }).join("")}</tr>`;
  }).join("");
  const consensus = disc.consensus || null;
  return `<section class="section"><header><h3>共识矩阵</h3><span class="grow"></span>
      ${consensus ? `<span class="badge ${CONSENSUS_CLASS[consensus.state] || "unverified"}"
        title="${esc(consensus.reason || "")}">${esc(consensus.label || consensus.state)}</span>` : '<span class="muted">共识状态未提供</span>'}
      <span class="muted">角色 × 方案 · 四态</span></header>
    <div class="body flush"><table class="grid">
      <thead><tr><th>角色</th>${optionIds.map((id) => `<th>${esc(labelOf(id))}</th>`).join("")}</tr></thead>
      <tbody>${cells}</tbody></table>
      ${consensus && consensus.reason ? `<div class="body"><span class="muted">判定依据：</span>${esc(consensus.reason)}</div>` : ""}
    </div></section>`;
}

/* 作业 1：异议与未决 */
function objectionBlock() {
  const disc = discussion();
  const result = S.jobResult || {};
  const rows = (disc && Array.isArray(disc.objections)) ? disc.objections : [];
  const assumptions = (disc && Array.isArray(disc.assumptions)) ? disc.assumptions : [];
  const openQuestions = (disc && Array.isArray(disc.open_questions)) ? disc.open_questions : [];
  const specOpen = (result.spec && result.spec.open_items) || [];
  const notAdopted = (result.spec && result.spec.not_adopted) || [];
  const total = rows.length + specOpen.length + notAdopted.length + openQuestions.length;
  const body = total
    ? `<table class="grid"><thead><tr><th>编号</th><th>来源</th><th>对象</th><th>内容</th></tr></thead><tbody>
        ${rows.map((d) => `<tr><td class="mono">${esc(d.id || "—")}</td><td>异议</td>
          <td class="mono">${esc((d.requirement_ids || []).join(" / ") || d.against || d.claim_id || "—")}</td>
          <td>${esc(textOf(d))}</td></tr>`).join("")}
        ${openQuestions.map((o) => `<tr><td class="mono">${esc(o.id || "—")}</td><td>讨论未决</td>
          <td>—</td><td>${esc(textOf(o))}</td></tr>`).join("")}
        ${specOpen.map((o) => `<tr><td class="mono">${esc(o.id || "—")}</td><td>规格未决</td>
          <td>${o.blocking ? "blocking" : "非阻断"}</td><td>${esc(textOf(o))}</td></tr>`).join("")}
        ${notAdopted.map((o) => `<tr><td class="mono">${esc(o.id || "—")}</td><td>未采纳</td>
          <td>—</td><td>${esc(textOf(o))}</td></tr>`).join("")}
       </tbody></table>`
    : `<p class="insp-empty">未提供：discussion.objections / open_questions / spec.open_items 均为空。</p>`;
  return `<section class="section"><header><h3>异议与未决</h3><span class="grow"></span>
      <span class="muted">${rows.length} 条异议 · ${openQuestions.length} 个讨论未决 · ${specOpen.length} 项规格未决${assumptions.length ? ` · ${assumptions.length} 条假设` : ""}</span></header>
    <div class="body${total ? " flush" : ""}">${body}</div></section>`;
}

/* 作业 1：人工问答（A/B/C + 理由，POST /api/spec/answer） */
function questionBlock() {
  const question = (S.jobResult && S.jobResult.question) || null;
  if (!question) {
    return `<section class="section"><header><h3>人工问答</h3></header>
      <div class="body"><p class="insp-empty">当前没有待回答的人工问题（result.question 为空）。</p></div></section>`;
  }
  const options = Array.isArray(question.options) ? question.options : [];
  const opened = question.status === "open";
  return `<section class="section"><header><h3>人工问答 · ${esc(question.id || "")}</h3><span class="grow"></span>
      <span class="badge ${opened ? "blocked" : "passed"}">${esc(question.status || "未提供")}</span>
      ${question.recommended ? `<span class="muted">建议 ${esc(question.recommended)}</span>` : ""}</header>
    <div class="body">
      <p style="margin:0 0 8px;font-weight:600">${esc(question.question || "")}</p>
      ${(question.background || []).map((line) => `<p class="muted" style="margin:0 0 4px">· ${esc(line)}</p>`).join("")}
      <div id="qOptions" style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
        ${options.map((o) => `<label class="field" style="flex-direction:row;align-items:flex-start;gap:8px">
          <input type="radio" name="qopt" value="${esc(o.key)}" ${o.key === question.recommended ? "checked" : ""} ${opened ? "" : "disabled"} style="width:auto;margin-top:3px" />
          <span><b>${esc(o.key)}</b> ${esc(o.text || "")}
            ${o.cost_days != null ? `<span class="muted">（${esc(o.cost_days)} 天）</span>` : ""}
            ${o.consequence ? `<div class="muted">${esc(o.consequence)}</div>` : ""}</span>
        </label>`).join("")}
      </div>
      ${question.if_undecided ? `<p class="muted" style="margin:8px 0 0">不选的后果：${esc(question.if_undecided)}</p>` : ""}
      ${opened ? `<div class="field" style="margin-top:10px"><span>理由（必填）</span>
        <textarea id="qReason" rows="2" placeholder="写清取舍理由，会记录到规格修订"></textarea></div>
        <div style="margin-top:8px"><button class="btn primary" id="btnAnswer">提交回答</button></div>` : ""}
    </div></section>`;
}

/* 作业 1：A/B 草案对照 */
function draftsBlock() {
  const drafts = (S.jobResult && Array.isArray(S.jobResult.drafts)) ? S.jobResult.drafts : [];
  if (!drafts.length) {
    return `<section class="section"><header><h3>方案草案</h3></header>
      <div class="body"><p class="insp-empty">未提供：/api/job 尚无 drafts。</p></div></section>`;
  }
  const columns = drafts.map((d) => `<div class="kpi" style="text-align:left">
      <h4>${esc(d.group_name || d.group || d.draft_id)}</h4>
      <div class="value" style="font-size:14px;line-height:1.6">${esc(d.objective || "目标未提供")}</div>
      <div class="sub">约束检查：${esc((d.constraints_checked || []).length)} 项 · 估算 ${d.commit_days != null ? esc(d.commit_days) + " 天" : "未提供"} · 尝试 ${esc(d.attempts ?? "—")} 次</div>
      ${(d.claims || []).slice(0, 4).map((c) => `<div class="sub">· ${esc(textOf(c))}</div>`).join("")}
    </div>`).join("");
  return `<section class="section"><header><h3>方案草案</h3><span class="grow"></span>
      <span class="muted">${drafts.length} 份</span></header>
    <div class="body"><div class="board-cards" style="grid-template-columns:repeat(${Math.min(2, drafts.length)},minmax(0,1fr))">${columns}</div></div></section>`;
}

/* 作业 1/2：需求快照（R/C/OQ，可改单条文本） */
function snapshotBlock() {
  const items = (S.jobResult && S.jobResult.snapshot && S.jobResult.snapshot.items) || [];
  const noEdit = S.mode === "replay";
  const body = items.length
    ? `<table class="grid"><thead><tr><th>编号</th><th>类型</th><th>文本</th><th>原文</th><th></th></tr></thead><tbody>
      ${items.slice(0, 60).map((item) => `<tr>
        <td class="mono">${esc(item.id)}</td>
        <td><span class="badge kind">${esc(item.label || item.type)}</span></td>
        <td>${esc(item.text)}</td>
        <td class="muted" style="max-width:280px">${esc((item.source && (item.source.excerpt || item.source.section)) || "未提供")}</td>
        <td><button class="btn ghost small" data-edit-item="${esc(item.id)}"
          ${noEdit || !S.job ? "disabled" : ""} ${noEdit ? 'title="回放只读"' : ""}>改文本</button></td>
      </tr>`).join("")}</tbody></table>`
    : `<p class="insp-empty">未提供：/api/job 尚无 snapshot.items。</p>`;
  const snapshotMeta = (S.jobResult && S.jobResult.snapshot) || null;
  return `<section class="section"><header><h3>需求快照</h3><span class="grow"></span>
      <span class="muted">${snapshotMeta ? `v${esc(snapshotMeta.version)} · ${esc(items.length)} 条` : "未提供"}</span></header>
    <div class="body${items.length ? " flush" : ""}">${body}</div></section>`;
}

/* 作业 1/2：设计规格与审查 */
function specBlock() {
  const spec = (S.jobResult && S.jobResult.spec) || null;
  if (!spec) {
    return `<section class="section"><header><h3>设计规格与审查</h3></header>
      <div class="body"><p class="insp-empty">未提供：/api/job 尚无 spec。</p></div></section>`;
  }
  const modules = Array.isArray(spec.modules) ? spec.modules : [];
  const audits = Array.isArray(S.jobResult.audits) ? S.jobResult.audits : [];
  const auditRows = audits.map((a) => `<span class="gate-pill ${a.passed ? "ok" : "warn"}">${esc(a.kind || a.type || "审查")} ${a.passed ? "通过" : "未通过"}${a.counts ? ` · 阻断 ${esc(a.counts.blocking || 0)}` : ""}</span>`).join(" ");
  const moduleRows = modules.slice(0, 30).map((m) => `<tr>
      <td class="mono">${esc(m.id || m.module_id || "—")}</td>
      <td>${esc(m.name || "—")}</td>
      <td>${esc((m.responsibilities || m.responsibility || "未提供")).toString().slice(0, 120)}</td>
      <td>${esc((m.acceptance || m.acceptance_items || []).length)} 项</td>
    </tr>`).join("");
  const canConfirm = spec.status !== "confirmed" && S.mode === "live";
  return `<section class="section"><header><h3>设计规格与审查</h3><span class="grow"></span>
      <span class="muted">${esc(spec.id)} v${esc(spec.version)} · ${esc(spec.status)}</span>
      ${auditRows}
      ${canConfirm ? `<button class="btn primary small" id="btnSpecConfirm">批准规格</button>` : ""}</header>
    <div class="body${moduleRows ? " flush" : ""}">
      ${moduleRows ? `<table class="grid"><thead><tr><th>模块</th><th>名称</th><th>职责</th><th>验收</th></tr></thead><tbody>${moduleRows}</tbody></table>`
        : `<p class="insp-empty">未提供：spec.modules 为空。</p>`}
    </div></section>`;
}

/* 作业 2：计划与评审 */
function planBlock() {
  const state = viewState() || {};
  const review = state.plan_review || null;
  const issues = (review && Array.isArray(review.issues)) ? review.issues : null;
  const rows = tasks().map((t) => `<tr class="clickable" data-task-row="${esc(t.task_id)}">
      <td class="mono">${esc(t.task_id)}</td>
      <td>${esc(t.name)}</td>
      <td>${badge(t.status)}</td>
      <td>${esc(t.kind || "未提供")}</td>
      <td class="mono">${esc((t.depends_on || []).join(", ") || "—")}</td>
      <td>${t.estimate_days != null ? esc(t.estimate_days) + " 天" : MISSING}</td>
      <td>${esc((t.acceptance_items || []).length)} 项</td>
    </tr>`).join("");
  const issueRows = issues && issues.length
    ? `<table class="grid"><thead><tr><th>code</th><th>severity</th><th>任务</th><th>说明</th></tr></thead><tbody>
        ${issues.map((i) => `<tr><td class="mono">${esc(i.code)}</td><td>${esc(i.severity || "—")}</td>
          <td class="mono">${esc(i.task_id || "—")}</td><td>${esc(i.message || "")}</td></tr>`).join("")}
       </tbody></table>`
    : (issues ? `<p class="insp-empty">计划评审无问题。</p>`
      : `<p class="insp-empty">未提供：Progress.plan_review 尚未返回（成员 4 的 T-12）。</p>`);
  return `<section class="section"><header><h3>任务计划</h3><span class="grow"></span>
      <span class="muted">${state.plan_id ? esc(state.plan_id) : "计划号未提供"}</span></header>
    <div class="body${rows ? " flush" : ""}">${rows ? `<table class="grid"><thead><tr><th>ID</th><th>任务</th><th>状态</th><th>kind</th><th>依赖</th><th>估时</th><th>验收</th></tr></thead><tbody>${rows}</tbody></table>` : `<p class="insp-empty">未提供：Progress.tasks 为空。</p>`}</div></section>
    <section class="section"><header><h3>计划评审问题</h3></header>
    <div class="body${issues && issues.length ? " flush" : ""}">${issueRows}</div></section>`;
}

/* 作业 3：执行证据 */
function evidenceBlock() {
  const withEvidence = tasks().filter((t) => Array.isArray(t.evidence) && t.evidence.length);
  const body = withEvidence.length
    ? `<table class="grid"><thead><tr><th>任务</th><th>结论</th><th>命令</th><th>exit</th><th>耗时</th><th>产物</th></tr></thead><tbody>
      ${withEvidence.map((t) => t.evidence.map((e) => `<tr>
        <td class="mono">${esc(t.task_id)}</td>
        <td>${acceptanceBadge(acceptanceOf(null, t))}</td>
        <td class="mono">${esc(e.command || "manual")}</td>
        <td class="mono">${Number(e.exit_code) === 0 ? `<span style="color:var(--green)">0</span>` : `<span style="color:var(--red)">${esc(e.exit_code)}</span>`}</td>
        <td class="mono">${e.duration_ms != null ? esc(e.duration_ms) + " ms" : "—"}</td>
        <td class="mono">${esc(e.artifact_id || "—")}</td>
      </tr>`).join("")).join("")}
    </tbody></table>`
    : `<p class="insp-empty">未提供：TaskState.evidence 尚未返回（成员 3 的 T-02）。交付结论按 unverified 处理，不按 passed。</p>`;
  return `<section class="section"><header><h3>执行证据</h3><span class="grow"></span>
      <span class="muted">${withEvidence.length} 个任务有证据 · 无证据记 unverified</span></header>
    <div class="body${withEvidence.length ? " flush" : ""}">${body}</div></section>`;
}

/* 作业 2/3：交付看板 */
function deliveryBlock() {
  const dlv = delivery();
  const p = viewState() || {};
  const items = dlv && Array.isArray(dlv.items) ? dlv.items : [];
  const rows = (items.length ? items : tasks().map((t) => ({
    task_id: t.task_id, artifact_ids: t.artifact_ids || [], acceptance: acceptanceOf(null, t),
  }))).map((item) => {
    const task = taskById(item.task_id);
    const state = item.acceptance || acceptanceOf(item, task);
    const evidence = (task && task.evidence) || [];
    return `<tr class="clickable" data-task-row="${esc(item.task_id)}">
      <td class="mono">${esc(item.task_id)}</td>
      <td>${esc(task ? task.name : "任务不在快照中")}</td>
      <td class="mono">${esc((item.artifact_ids || []).join(", ") || "未提供")}</td>
      <td>${acceptanceBadge(state)}</td>
      <td>${evidence.length
        ? `<details class="inline"><summary>${evidence.length} 条证据</summary>${evidence.map((e) => `<div class="evidence"><div class="row1"><span class="badge ${Number(e.exit_code) === 0 ? "passed" : "failed"}">exit ${esc(e.exit_code)}</span><span class="cmd">${esc(e.command || "manual")}</span></div>${e.stdout_tail ? `<pre>${esc(e.stdout_tail)}</pre>` : ""}</div>`).join("")}</details>`
        : '<span class="badge unverified">无证据</span>'}</td>
    </tr>`;
  }).join("");
  const canConfirm = items.length > 0 && items.every((i) => ["passed", "failed", "unverified"].includes(i.acceptance || "unverified"));
  const isPending = p.status === "delivery_pending";
  const dlvStatus = dlv ? dlv.status : (p.status === "completed" ? "confirmed" : "未提供");
  const actions = S.mode === "replay" || !isPending
    ? `<span class="muted">${S.mode === "replay" ? "回放只读" : (isPending ? "" : "未进入交付确认")}</span>`
    : `<button class="btn primary" id="btnDeliveryOk" ${canConfirm ? "" : "disabled title=\"清单未齐\""}>确认交付</button>
       <button class="btn danger" id="btnDeliveryReturn">退回</button>`;
  return `<section class="section"><header><h3>交付看板</h3><span class="grow"></span>
      <span class="muted">${dlv ? esc(dlv.delivery_id) + " · " + esc(dlvStatus) : "交付记录未提供"}${dlv && dlv.decided_by ? " · " + esc(dlv.decided_by) : ""}</span>
      ${actions}</header>
    <div class="body${rows ? " flush" : ""}">
      ${rows ? `<table class="grid"><thead><tr><th>任务</th><th>名称</th><th>产物</th><th>验收结论</th><th>证据</th></tr></thead><tbody>${rows}</tbody></table>`
        : `<p class="insp-empty">未提供：交付清单为空。</p>`}
    </div></section>`;
}

function bindBoard() {
  $$("#view-board [data-task-row]").forEach((row) => {
    row.addEventListener("click", () => selectTask(row.dataset.taskRow));
  });
  $$("#view-board [data-edit-item]").forEach((btn) => {
    btn.addEventListener("click", () => editSpecItem(btn.dataset.editItem));
  });
  const ok = $("#btnDeliveryOk");
  if (ok) ok.addEventListener("click", () => confirmDelivery(true));
  const ret = $("#btnDeliveryReturn");
  if (ret) ret.addEventListener("click", () => confirmDelivery(false));
  const answer = $("#btnAnswer");
  if (answer) answer.addEventListener("click", submitAnswer);
  const confirmSpec = $("#btnSpecConfirm");
  if (confirmSpec) confirmSpec.addEventListener("click", approveSpec);
}

/* 回答人工问题：A/B/C + 理由（POST /api/spec/answer） */
function submitAnswer() {
  const question = (S.jobResult && S.jobResult.question) || null;
  if (!question) return;
  const picked = document.querySelector('input[name="qopt"]:checked');
  if (!picked) { toast("请选择一个选项（A/B/C）", "error"); return; }
  const reason = ($("#qReason") && $("#qReason").value.trim()) || "";
  if (!reason) { toast("理由必填", "error"); return; }
  const runId = (S.jobResult && S.jobResult.run_id) || (S.job && S.job.id);
  postJson("/api/spec/answer", {
    run_id: runId, question_id: question.id, option: picked.value,
    answer: reason, actor: "human:web",
  }).then(async () => {
    toast(`已回答 ${question.id}：${picked.value}`, "ok");
    await loadJob();
  }).catch((error) => {
    const code = (error.body && (error.body.error || (error.body.error || {}).code)) || "";
    const label = { NO_AUTO_FIX: "该问题无法自动修复，需要人工改规格",
      MANUAL_REVISION_REQUIRED: "需要人工修订规格", UNKNOWN_RUN: "找不到该次运行" }[code];
    toast(label ? `${label}（${code}）` : `回答失败：${error.message}`, "error");
  });
}

/* 批准规格（POST /api/spec/confirm）：规格门禁，批准后才允许生成计划 */
function approveSpec() {
  const spec = (S.jobResult && S.jobResult.spec) || null;
  const runId = (S.jobResult && S.jobResult.run_id) || (S.job && S.job.id);
  if (!spec) return toast("没有可批准的规格", "error");
  openModal({
    title: `批准规格 ${spec.id} v${spec.version}`,
    hint: "批准后规格冻结；有阻断项或未决问题时接口会拒绝（AUDIT_BLOCKED / UNRESOLVED_QUESTION）。",
    needReason: false, reasonLabel: "备注（可选）",
    onOk: async (reason) => {
      try {
        await postJson("/api/spec/confirm", { run_id: runId, actor: "human:web", reason });
        toast("规格已批准", "ok");
        await loadJob();
      } catch (error) {
        const code = (error.body && (error.body.error || (error.body.error || {}).code)) || "";
        const label = { AUDIT_BLOCKED: "自审查有阻断，不能批准",
          UNRESOLVED_QUESTION: "还有未回答的人工问题" }[code];
        toast(label ? `${label}（${code}）` : `批准失败：${error.message}`, "error");
      }
    },
  });
}

/* ---------------------------------------------------------------- 7. 渲染：检查器 */
function renderInspector() {
  const host = $("#inspector");
  const sel = S.selected;
  if (!sel) { renderRunOverview(); return; }
  if (sel.type === "stage") { renderStageInspector(sel.id); return; }
  if (sel.type === "task") { renderTaskInspector(sel.id); return; }
}

/* 默认检查器：运行概览（不选对象时也有信息，不显示空框） */
function renderRunOverview() {
  const p = viewState() || {};
  const stages = computeStages();
  const done = stages.filter((s) => s.state === "done").length;
  const gates = gateSummary();
  const recent = S.events.slice(-5).reverse();
  $("#inspector").innerHTML = `
    <div class="insp-title">${esc(p.instance_id || "未绑定运行")}</div>
    <div class="insp-sub">${esc(p.status || "—")} · ${done}/9 阶段完成</div>
    <div class="insp-section"><h4>运行</h4>
      <dl class="insp-kv">
        <dt>计划</dt><dd class="mono">${esc(p.plan_id || "未提供")}${p.plan_version != null ? " v" + esc(p.plan_version) : ""}</dd>
        <dt>规格</dt><dd class="mono">${esc(p.spec_version || "未提供")}</dd>
        <dt>模式</dt><dd>${esc(p.mode || "未提供")}</dd>
        <dt>进度</dt><dd>${esc(p.done ?? 0)}/${esc(p.total ?? 0)} · ${esc(p.percent ?? 0)}%</dd>
        <dt>人工门</dt><dd>${p.waiting_on ? esc(GATE_LABEL[p.waiting_on.gate_type] || p.waiting_on.gate_type) + "：" + esc(p.waiting_on.object_id) : "无"}</dd>
      </dl>
    </div>
    <div class="insp-section"><h4>质量门禁</h4>
      <ul class="insp-list">${gates.map((g) => `<li>${esc(g.label)}：${g.state === "ok" ? "通过" : g.state === "warn" ? "待处理" : "未提供"}
        <span class="muted">${esc(g.detail)}</span></li>`).join("")}</ul>
    </div>
    <div class="insp-section"><h4>最近事件</h4>
      ${recent.length ? `<ul class="insp-list">${recent.map((e) => `<li>
        <span class="mono">#${e.seq} ${fmtClock(e.ts)}</span> ${esc(e.action)}
        <div class="muted">${esc(e.detail || "").slice(0, 100)}</div></li>`).join("")}</ul>`
        : `<p class="insp-empty">未提供：事件流为空。</p>`}
    </div>
    <div class="insp-section"><h4>本页约定</h4>
      <p class="insp-hint">字段来自 /api/progress 与 /api/job；后端没给的显示「未提供」，前端不推断。
      写操作都会写入决策记录。点依赖图节点、计划表或交付清单可看对象详情。</p></div>`;
}

/* 阶段进入/完成条件（文档表 2） */
const STAGE_COND = {
  discussion: { enter: "created", done: "snapshot_created" },
  snapshot: { enter: "snapshot_created", done: "snapshot_confirmed" },
  draft: { enter: "snapshot_confirmed", done: "draft_created × 2" },
  review: { enter: "草案齐", done: "spec_generated" },
  spec: { enter: "spec_generated", done: "spec_confirmed" },
  plan: { enter: "spec_confirmed", done: "plan_validated" },
  graph: { enter: "plan_validated", done: "graph_built" },
  execution: { enter: "task_dispatched", done: "全部任务终态" },
  delivery: { enter: "delivery_created", done: "delivery_confirmed" },
};

function renderStageInspector(stageKey) {
  const stage = computeStages()[STAGE_INDEX[stageKey]];
  const cond = STAGE_COND[stageKey] || {};
  const related = S.events.filter((e) => ACTION_STAGE[e.action] === stageKey).slice(-8).reverse();
  const host = $("#inspector");
  const sourceNote = stage.src === "req"
    ? (S.job ? "数据来自 /api/job（需求模块）" : "需求模块未提供：接口 /api/job 不可用或未绑定 job")
    : "数据来自 /api/progress（编排器）";
  host.innerHTML = `
    <div class="insp-title">${esc(stage.name)}</div>
    <div class="insp-sub">${esc(stage.state)} · ${esc(stage.meta)}</div>

    ${stage.blocked ? `<div class="insp-section"><h4>阻塞原因</h4>
      <p class="insp-hint" style="color:var(--red)">${esc(stage.blocked)}</p></div>` : ""}

    <div class="insp-section"><h4>阶段判据</h4>
      <dl class="insp-kv">
        <dt>进入条件</dt><dd class="mono">${esc(cond.enter || "未提供")}</dd>
        <dt>完成条件</dt><dd class="mono">${esc(cond.done || "未提供")}</dd>
        <dt>取数</dt><dd>${esc(sourceNote)}</dd>
      </dl>
    </div>

    <div class="insp-section"><h4>本阶段可用操作</h4>
      <p class="insp-hint">${stageOps(stageKey)}</p></div>

    <div class="insp-section"><h4>本阶段事件</h4>
      ${related.length
        ? `<ul class="insp-list">${related.map((e) => `<li>
            <span class="mono">#${e.seq} ${fmtClock(e.ts)}</span> ${esc(e.action)}
            <div class="muted">${esc(e.detail || "").slice(0, 120)}</div></li>`).join("")}</ul>`
        : `<p class="insp-empty">未提供：事件流中还没有该阶段的事件。</p>`}
    </div>`;
}
function stageOps(stageKey) {
  const map = {
    discussion: "查看发言、标记问题已回答（需求模块 T-17）。",
    snapshot: "确认、补一条、标待澄清、编辑单条文本（PATCH /api/spec/item）。",
    draft: "重跑某一组、切换基线。",
    review: "人工裁决、转人工问题。",
    spec: "批准、退回、编辑后重审计。",
    plan: "批准、退回、要求拆分（计划评审问题在检查器）。",
    graph: "调整依赖（加边 / 删边 / 改类型），编辑后重新待批。",
    execution: "暂停 / 恢复 / 重试 / 终止。",
    delivery: "确认交付、退回（理由必填）。",
  };
  return map[stageKey] || "—";
}

function renderTaskInspector(taskId) {
  const host = $("#inspector");
  const task = taskById(taskId);
  if (!task) {
    host.innerHTML = `<div class="insp-title">${esc(taskId)}</div>
      <div class="insp-sub">任务不在当前快照中</div>
      <div class="insp-section"><p class="insp-hint">可能已被变更删除，或当前阶段尚未生成任务。</p></div>`;
    return;
  }
  const evidence = Array.isArray(task.evidence) ? task.evidence : null;
  const related = S.events.filter((e) => e.object_id === task.task_id).slice(-6).reverse();
  const relatedDecisions = (decisions() || []).filter((d) => d.target_id === task.task_id);
  const ops = OP_MATRIX[task.status] || [];
  const liveState = viewState() || {};
  const isGateObject = liveState.waiting_on
    && liveState.waiting_on.object_id === task.task_id;
  const canPause = task.status === "running" && S.mode === "live";
  const canResume = task.status === "blocked" && S.mode === "live";

  host.innerHTML = `
    <div class="insp-title">${esc(task.name)}</div>
    <div class="insp-sub">${esc(task.task_id)} · ${esc((task.design_refs || [])[0] || "M-未提供")} · ${badge(task.status)}</div>

    <div class="insp-section"><h4>决策溯源</h4>
      <div class="chain">
        ${(task.requirement_refs || []).length
          ? (task.requirement_refs || []).map((r) => `<span class="node">${esc(r)}</span>`).join('<span class="arrow">→</span>')
          : MISSING}
        <span class="arrow">→</span>
        ${(task.design_refs || []).length
          ? (task.design_refs || []).map((m) => `<span class="node">${esc(m)}</span>`).join(" ")
          : MISSING}
      </div>
      <p class="insp-hint">需求条款 → 设计模块逐级可点；讨论主张需 /api/job 的 claim 映射（未提供）。</p>
    </div>

    <div class="insp-section"><h4>内容</h4>
      <dl class="insp-kv">
        <dt>交付物</dt><dd>${missingIf(task.deliverable)}</dd>
        <dt>验收项</dt><dd>${(task.acceptance_items || []).length
          ? `<ul class="insp-list">${task.acceptance_items.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>`
          : MISSING}</dd>
        <dt>写路径</dt><dd>${(task.write_paths || []).length
          ? `<span class="mono">${task.write_paths.map(esc).join("<br>")}</span>` : MISSING}</dd>
        <dt>估时</dt><dd>${task.estimate_days != null ? esc(task.estimate_days) + " 天" : MISSING}</dd>
        <dt>kind</dt><dd>${missingIf(task.kind)}</dd>
        <dt>时间</dt><dd class="mono">${fmtClock(task.started_at)} → ${fmtClock(task.finished_at)}</dd>
      </dl>
    </div>

    <div class="insp-section"><h4>产物与证据</h4>
      ${(task.artifact_ids || []).length
        ? `<ul class="insp-list">${task.artifact_ids.map((id) => `<li class="mono">${esc(id)}</li>`).join("")}</ul>`
        : `<p class="insp-empty">产物未提供</p>`}
      ${evidence && evidence.length
        ? evidence.map((e) => `<div class="evidence">
            <div class="row1"><span class="badge ${Number(e.exit_code) === 0 ? "passed" : "failed"}">exit ${esc(e.exit_code)}</span>
            <span class="cmd">${esc(e.command || "manual")}</span>
            ${e.duration_ms != null ? `<span class="muted">${esc(e.duration_ms)} ms</span>` : ""}</div>
            ${e.environment ? `<div class="muted mono">${esc(e.environment)}</div>` : ""}
            ${e.content_hash ? `<div class="muted mono">${esc(e.content_hash).slice(0, 24)}…</div>` : ""}
            ${e.stdout_tail ? `<pre>${esc(e.stdout_tail)}</pre>` : ""}
          </div>`).join("")
        : `<p class="insp-empty">证据未提供（无证据记 unverified，不按 passed）</p>`}
    </div>

    <div class="insp-section"><h4>决策记录</h4>
      ${relatedDecisions.length
        ? `<ul class="insp-list">${relatedDecisions.map((d) => `<li><span class="mono">${esc(d.decision_id)}</span>
            ${esc(d.action)} · ${esc(String(d.actor || "").replace("human:", ""))}
            ${d.reason ? `<div class="muted">${esc(d.reason)}</div>` : ""}</li>`).join("")}</ul>`
        : `<p class="insp-empty">${decisions() ? "该任务暂无决策" : "Progress.decisions 未提供"}</p>`}
    </div>

    <div class="insp-section"><h4>事件</h4>
      ${related.length
        ? `<ul class="insp-list">${related.map((e) => `<li><span class="mono">#${e.seq} ${fmtClock(e.ts)}</span>
            ${esc(e.action)}<div class="muted">${esc(e.detail || "").slice(0, 120)}</div></li>`).join("")}</ul>`
        : `<p class="insp-empty">无该任务事件</p>`}
    </div>

    <div class="insp-section"><h4>操作</h4>
      <div class="insp-actions">
        ${["approve", "return", "retry", "skip"].map((op) => {
          const allowed = ops.includes(op);
          return `<button class="btn ${op === "approve" ? "primary" : (op === "return" ? "ghost" : "ghost")}"
            data-op="${op}" ${allowed && S.mode === "live" ? "" : "disabled"}
            title="${allowed ? "" : opReason(task, op)}">${OP_LABEL[op]}</button>`;
        }).join("")}
        ${canPause ? `<button class="btn ghost" data-op="pause">暂停</button>` : ""}
        ${canResume ? `<button class="btn ghost" data-op="resume">恢复</button>` : ""}
        <button class="btn danger" data-op="terminate" ${ops.includes("terminate") && S.mode === "live" ? "" : "disabled"}
          title="${ops.includes("terminate") ? "" : opReason(task, "terminate")}">终止</button>
      </div>
      <p class="insp-hint">${S.mode === "replay" ? "回放只读：所有写操作已禁用。"
        : (isGateObject ? `当前人工门对象：${esc((liveState.waiting_on.gate_type))}` : "按钮可用性由对象状态决定（文档表 9）；禁用时有原因提示。")}</p>
    </div>`;

  $$("#inspector [data-op]").forEach((btn) => {
    btn.addEventListener("click", () => onTaskOp(btn.dataset.op, task));
  });
}

function opReason(task, op) {
  if (S.mode === "replay") return "回放只读";
  const allowed = OP_MATRIX[task.status] || [];
  if (allowed.includes(op)) return "";
  return `${STATUS[task.status] ? STATUS[task.status].text : task.status} 状态不允许「${OP_LABEL[op]}」`;
}

/* ---------------------------------------------------------------- 8. 渲染：状态栏与回放条 */
function renderStatusbar() {
  const p = viewState() || {};
  const req = (S.health && S.health.requirements) || null;
  const orch = (S.health && S.health.orchestrator) || null;
  const backend = orch && orch.ok
    ? `<span class="ok">●</span> 编排器 ${esc(orch.upstream)}`
    : `<span class="bad">●</span> 编排器不可用`;
  $("#sbBackend").innerHTML = `后端 ${backend} · 需求模块 ${req && req.ok ? '<span class="ok">●</span> 在线' : '<span class="bad">●</span> 不可用'}`;

  const storage = p.storage || S.summary && S.summary.storage;
  $("#sbStorage").textContent = `存储 ${storage || "未提供"}`;
  $("#sbPlan").textContent = `计划 ${p.plan_id || "未提供"}${p.plan_version != null ? " v" + p.plan_version : ""}`;
  $("#sbSpec").textContent = `规格 ${(S.jobResult && S.jobResult.spec && S.jobResult.spec.id) || p.spec_version || "未提供"}`;

  const gates = gateSummary();
  const ok = gates.filter((g) => g.state === "ok").length;
  const warn = gates.filter((g) => g.state === "warn").length;
  const unknown = gates.filter((g) => g.state === "unknown").length;
  $("#sbGates").innerHTML = `质量门禁：<span class="${warn ? "warn" : "ok"}">${ok} 通过</span>`
    + (warn ? ` · <span class="warn">${warn} 待处理</span>` : "")
    + (unknown ? ` · <span class="muted">${unknown} 未提供</span>` : "");

  const stale = S.lastSync ? (Date.now() - S.lastSync) / 1000 : null;
  $("#sbSync").innerHTML = S.mode === "replay"
    ? `回放位置 seq ${esc(S.replay ? S.replay.seq : "—")} / ${esc(S.events.length ? S.events[S.events.length - 1].seq : "—")}`
    : (stale == null ? "同步 —"
      : `<span class="${stale > 15 ? "bad" : stale > 5 ? "warn" : "ok"}">同步 ${stale.toFixed(1)}s 前</span>`);
}

function renderReplayBar() {
  const bar = $("#replayBar");
  if (S.mode !== "replay") { bar.hidden = true; return; }
  bar.hidden = false;
  const maxSeq = S.events.length ? S.events[S.events.length - 1].seq : 0;
  const range = $("#replayRange");
  range.max = String(maxSeq);
  range.value = String(S.replay ? S.replay.seq : 0);
  $("#replayPos").textContent = `seq ${S.replay ? S.replay.seq : "—"} / ${maxSeq}`;
}

/* ---------------------------------------------------------------- 9. 交互 */
function selectTask(taskId) {
  S.selected = { type: "task", id: taskId };
  render();
}
function selectStage(stageKey) {
  S.stage = stageKey;
  S.selected = { type: "stage", id: stageKey };
  history.replaceState(null, "", `#stage=${stageKey}&view=${S.view}`);
  render();
}
function toggleEditMode() {
  if (S.editing) { S.editing = null; render(); return; }
  if (!edges().length) { toast("没有依赖边可编辑", "error"); return; }
  S.editing = { mode: "add", from: null, type: "force" };
  render();
}
function onNodeClick(taskId) {
  if (!S.editing) { selectTask(taskId); return; }
  if (S.editing.mode === "add") {
    if (!S.editing.from) { S.editing.from = taskId; toast(`起点 ${taskId}，请点终点`, "ok"); render(); return; }
    if (S.editing.from === taskId) { toast("起点和终点不能相同", "error"); return; }
    const op = { op: "add_edge", from: S.editing.from, to: taskId, type: S.editing.type };
    S.editing.from = null;
    submitGraphEdit([op], `加边 ${op.from} → ${op.to}（${op.type}）`);
  }
}
function askDeleteEdge(edge) {
  submitGraphEdit([{ op: "del_edge", from: edge.from, to: edge.to }],
    `删边 ${edge.from} → ${edge.to}`);
}

/* 本地校验（文档 5.4：能立刻报错的不发请求） */
function validateOps(ops) {
  const byId = new Map(tasks().map((t) => [t.task_id, t]));
  const current = edges().map((e) => ({ ...e }));
  ops.forEach((op) => {
    if (op.op === "add_edge") {
      if (!byId.has(op.from) || !byId.has(op.to)) {
        return { code: "GRAPH_DANGLING", missing: !byId.has(op.from) ? op.from : op.to };
      }
      if (op.from === op.to) return { code: "GRAPH_SELF_DEP", task_id: op.from };
      if (current.some((e) => e.from === op.from && e.to === op.to)) {
        return { code: "GRAPH_DUP_ID", task_id: `${op.from}→${op.to}` };
      }
      const source = byId.get(op.from);
      if (source && !["pending"].includes(source.status)) {
        return { code: "GRAPH_TASK_STARTED", task_id: op.from, status: source.status };
      }
      current.push({ from: op.from, to: op.to, type: op.type || "force" });
    } else if (op.op === "del_edge") {
      const index = current.findIndex((e) => e.from === op.from && e.to === op.to);
      if (index < 0) return { code: "GRAPH_DANGLING", missing: `${op.from}→${op.to}` };
      const target = byId.get(op.to);
      if (target && !["pending"].includes(target.status)) {
        return { code: "GRAPH_TASK_STARTED", task_id: op.to, status: target.status };
      }
      current.splice(index, 1);
    }
  });
  /* 成环检测（DFS，忽略 resource 边） */
  const graph = new Map();
  current.filter((e) => e.type !== "resource").forEach((e) => {
    if (!graph.has(e.from)) graph.set(e.from, []);
    graph.get(e.from).push(e.to);
  });
  const state = new Map();
  const stack = [];
  const walk = (node) => {
    state.set(node, 1);
    stack.push(node);
    for (const next of (graph.get(node) || [])) {
      if (state.get(next) === 1) {
        const cycle = stack.slice(stack.indexOf(next)).concat(next);
        return cycle;
      }
      if (!state.get(next)) {
        const found = walk(next);
        if (found) return found;
      }
    }
    stack.pop();
    state.set(node, 2);
    return null;
  };
  for (const node of graph.keys()) {
    if (!state.get(node)) {
      const cycle = walk(node);
      if (cycle) return { code: "GRAPH_CYCLE", cycle };
    }
  }
  return null;
}
function graphErrorText(error) {
  const base = GRAPH_ERRORS[error.code] || error.code || "校验失败";
  if (error.code === "GRAPH_CYCLE") return `${base}：${(error.cycle || []).join(" → ")}`;
  if (error.code === "GRAPH_DANGLING") return `${base}：${error.missing}`;
  if (error.code === "GRAPH_TASK_STARTED") return `${base}：${error.task_id}（当前 ${error.status}）`;
  return `${base}${error.task_id ? "：" + error.task_id : ""}`;
}

async function submitGraphEdit(ops, summary) {
  const local = validateOps(ops);
  if (local) { toast(graphErrorText(local), "error"); return; }
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  const planId = (S.progress && S.progress.plan_id) || null;
  const planVersion = (S.progress && S.progress.plan_version);
  if (!planId || planVersion == null) {
    toast("计划号或计划版本未提供，无法提交图编辑（需要 Progress.plan_id / plan_version）", "error");
    return;
  }
  openModal({
    title: "提交图编辑",
    hint: `${summary}。成功后计划版本 +1 并重新进入待批准（文档 6.7）。`,
    needReason: true,
    reasonLabel: "编辑理由（必填）",
    onOk: async (reason) => {
      try {
        await postJson("/api/graph/edit", {
          plan_id: planId, plan_version: planVersion, ops, actor: "human:web", reason,
        });
        toast("图编辑已提交，计划升版并重新待批", "ok");
        await pollProgress();
      } catch (error) {
        const body = error.body || {};
        const code = body.error || "";
        if (code === "PLAN_VERSION_STALE") toast(`计划版本已变化（当前 v${planVersion}），请刷新后重试`, "error");
        else if (GRAPH_ERRORS[code]) toast(graphErrorText(body.details || { code }), "error");
        else toast(`图编辑失败：${error.message}`, "error");
      }
    },
  });
}

/* 人工操作：审批 / 退回 / 重试 / 跳过 / 暂停 / 恢复 / 终止 */
function onTaskOp(op, task) {
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  const label = OP_LABEL[op] || op;
  const needReason = ["return", "skip", "terminate"].includes(op);
  openModal({
    title: `${label}：${task.task_id} ${task.name}`,
    hint: op === "approve" ? "批准后该任务进入 done，下游解锁。"
      : op === "return" ? "退回会写入决策记录，并要求按阶段退回（规格 / 计划）。"
        : op === "terminate" ? "终止后该任务不再推进；已产生的产物保留。"
          : op === "retry" ? "重试会把任务重新入队。" : "跳过会阻塞其下游。",
    needReason,
    reasonLabel: needReason ? "理由（必填）" : "理由（可选）",
    requireText: needReason,
    onOk: async (reason) => {
      const packet = {
        type: "human_op", action: op, task_id: task.task_id,
        object_id: task.task_id, operator: "web", priority: "high",
      };
      if (reason) packet.reason = reason;
      if (op === "return") packet.return_to = S.stage && STAGE_INDEX[S.stage] <= STAGE_INDEX.spec ? "spec" : "plan";
      await sendEvent(packet, `${label} ${task.task_id}`);
    },
  });
}

function confirmDelivery(ok) {
  const dlv = delivery();
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  if (ok) {
    openModal({
      title: "确认交付",
      hint: `交付 ${dlv ? dlv.delivery_id : "（未提供 delivery_id）"} 将标记为 confirmed，实例进入 completed。`,
      needReason: false, reasonLabel: "备注（可选）",
      onOk: async (note) => sendEvent({
        type: "human_op", action: "approve", target_type: "delivery",
        object_id: dlv ? dlv.delivery_id : undefined, operator: "web",
        reason: note || undefined, priority: "high",
      }, "确认交付"),
    });
    return;
  }
  const affected = tasks().filter((t) => t.status !== "done").map((t) => t.task_id);
  openModal({
    title: "退回交付",
    hint: `退回必须说明理由；受影响任务：${affected.join("、") || "无"}。旧产物保留。`,
    needReason: true, reasonLabel: "退回理由（必填）",
    onOk: async (reason) => sendEvent({
      type: "human_op", action: "reject", target_type: "delivery",
      object_id: dlv ? dlv.delivery_id : undefined, operator: "web",
      reason, priority: "high",
    }, "退回交付"),
  });
}

async function sendEvent(packet, label) {
  try {
    await postJson("/api/events", packet);
    toast(`${label} 已提交`, "ok");
    await pollProgress();
  } catch (error) {
    toast(`${label} 失败：${error.message}`, "error");
  }
}

/* 需求单条文本编辑（PATCH /api/spec/item，成员 2 的 T-07） */
function editSpecItem(itemId) {
  const items = (S.jobResult && S.jobResult.snapshot && S.jobResult.snapshot.items) || [];
  const item = items.find((i) => i.id === itemId);
  if (!item) { toast("找不到该条目", "error"); return; }
  const jobId = jobIdFromUrl();
  const runId = S.jobResult && S.jobResult.run_id;
  openModal({
    title: `改需求：${itemId}`,
    hint: "保存后规格升版、审计重跑，旧版本保留（文档 5.3）。",
    needReason: true, reasonLabel: "修改理由（必填）",
    textValue: item.text,
    textLabel: "条目文本",
    onOk: async (reason, text) => {
      try {
        await patchJson("/api/spec/item", {
          run_id: runId, job_id: jobId, item_id: itemId, text,
          actor: "human:web", reason,
        });
        toast("已提交，规格将升版并重跑审计", "ok");
        await loadJob();
      } catch (error) {
        const code = (error.body && (error.body.error || (error.body.error || {}).code)) || "";
        if (code === "UNKNOWN_ITEM") toast("条目不存在（UNKNOWN_ITEM）", "error");
        else if (code === "STALE_ITEM") toast("条目已过期（STALE_ITEM），请刷新", "error");
        else if (code === "INVALID_TEXT") toast("文本不合法（INVALID_TEXT）", "error");
        else toast(`接口未就绪：${error.message}`, "error");
      }
    },
  });
}

/* ---------------------------------------------------------------- 10. 弹层 */
let modalHandler = null;
function openModal(opts) {
  const { title, hint, needReason, reasonLabel, requireText, textLabel, textValue, onOk } = opts;
  $("#modalTitle").textContent = title;
  $("#modalHint").textContent = hint || "";
  $("#modalReasonField").hidden = needReason === false;
  $("#modalReasonLabel").textContent = reasonLabel || "理由";
  $("#modalReason").value = "";
  const textField = $("#modalTextField");
  if (textField) textField.remove();
  if (textValue !== undefined) {
    const wrap = document.createElement("label");
    wrap.className = "field";
    wrap.id = "modalTextField";
    wrap.innerHTML = `<span>${esc(textLabel || "文本")}</span><textarea id="modalText" rows="4"></textarea>`;
    $("#modalReasonField").before(wrap);
    wrap.querySelector("textarea").value = textValue;
  }
  $("#modalError").hidden = true;
  $("#modalOk").disabled = false;
  modalHandler = async () => {
    const reason = $("#modalReason").value.trim();
    const textEl = $("#modalText");
    const text = textEl ? textEl.value.trim() : undefined;
    if (requireText && !reason) { showModalError("理由必填"); return; }
    if (textEl && !text) { showModalError("文本不能为空"); return; }
    $("#modalOk").disabled = true;
    try {
      await onOk(reason, text);
      closeModal();
    } catch (error) {
      showModalError(error.message || "操作失败");
    } finally {
      $("#modalOk").disabled = false;
    }
  };
  $("#modal").hidden = false;
  setTimeout(() => { const focus = $("#modalText") || $("#modalReason"); if (focus && !$("#modalReasonField").hidden) focus.focus(); }, 30);
}
function showModalError(text) {
  $("#modalError").textContent = text;
  $("#modalError").hidden = false;
}
function closeModal() {
  $("#modal").hidden = true;
  modalHandler = null;
}

let toastTimer = null;
function toast(message, tone) {
  const el = $("#toast");
  el.textContent = message;
  el.dataset.tone = tone || "";
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}

/* ---------------------------------------------------------------- 11. 启动 */
function jobIdFromUrl() {
  const params = new URLSearchParams(location.search);
  return params.get("job") || params.get("job_id") || "";
}
function readHash() {
  const params = new URLSearchParams(location.hash.replace(/^#/, ""));
  const stage = params.get("stage");
  const view = params.get("view");
  const replay = params.get("replay");
  if (stage && STAGE_INDEX[stage] != null) {
    S.stage = stage;
    S.selected = { type: "stage", id: stage };
  }
  if (view && ["process", "graph", "board"].includes(view)) S.view = view;
  return replay;
}

function bindStaticEvents() {
  $("#btnLive").addEventListener("click", exitReplay);
  $("#btnReplayMode").addEventListener("click", () => {
    const maxSeq = S.events.length ? S.events[S.events.length - 1].seq : 0;
    if (!maxSeq) { toast("还没有事件可回放", "error"); return; }
    enterReplay(maxSeq);
  });
  $("#btnReplayExit").addEventListener("click", exitReplay);
  $("#replayRange").addEventListener("change", (ev) => enterReplay(Number(ev.target.value)));
  $("#stageList").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-stage]");
    if (btn) selectStage(btn.dataset.stage);
  });
  $("#viewTabs").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-view]");
    if (!btn) return;
    S.view = btn.dataset.view;
    history.replaceState(null, "", `#stage=${S.stage}&view=${S.view}`);
    render();
  });
  $("#view-process").addEventListener("click", (ev) => {
    const row = ev.target.closest("[data-stage]");
    if (row) selectStage(row.dataset.stage);
  });
  document.querySelector(".rail").addEventListener("click", (ev) => {
    const entry = ev.target.closest("[data-obs]");
    if (!entry || entry.disabled) return;
    if (entry.dataset.obs === "gates") {
      const gates = gateSummary();
      toast(gates.map((g) => `${g.label}${g.state === "ok" ? "✓" : g.state === "warn" ? "△" : "?"}（${g.detail}）`).join(" · "), "ok");
    } else if (entry.dataset.obs === "replay") {
      const maxSeq = S.events.length ? S.events[S.events.length - 1].seq : 0;
      if (maxSeq) enterReplay(maxSeq); else toast("还没有事件可回放", "error");
    }
  });
  $("#overlayRetry").addEventListener("click", () => { pollProgress(); loadHealth(); loadJob(); });
  $("#modalCancel").addEventListener("click", closeModal);
  $("#modalOk").addEventListener("click", () => { if (modalHandler) modalHandler(); });
  $("#modal").addEventListener("click", (ev) => { if (ev.target.id === "modal") closeModal(); });
  $("#btnExport").addEventListener("click", exportReport);
  $("#btnNewRun").addEventListener("click", () => {
    toast("新建运行走编排器 /api/start（四种入口），本周页面只读展示", "ok");
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.target.matches("input, textarea, select")) return;
    if (ev.key === "Escape") { if (!$("#modal").hidden) closeModal(); else { S.selected = null; render(); } }
    if (ev.key === "/") { ev.preventDefault(); toast("搜索：按阶段或任务号筛选（本周以阶段导航为主）", "ok"); }
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      const keys = STAGES.map((s) => s.key);
      const index = Math.max(0, keys.indexOf(S.stage));
      const next = ev.key === "ArrowDown" ? Math.min(keys.length - 1, index + 1) : Math.max(0, index - 1);
      selectStage(keys[next]);
    }
  });
  window.addEventListener("resize", () => { if (S.view === "graph") render(); });
}

function exportReport() {
  const payload = {
    exported_at: new Date().toISOString(),
    progress: S.progress, job: S.job, summary: S.summary,
    events_tail: S.events.slice(-200),
    gates: gateSummary(), stages: computeStages(),
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `ideaflow-run-${(S.progress && S.progress.instance_id) || "export"}.json`;
  document.body.appendChild(link);
  link.click();
  setTimeout(() => { URL.revokeObjectURL(link.href); link.remove(); }, 0);
  toast("已导出报告", "ok");
}

async function init() {
  bindStaticEvents();
  const replayAt = readHash();
  await loadHealth();
  await pollProgress();
  await loadJob();
  if (!S.stage) {
    const stages = computeStages();
    const current = stages.find((s) => ["running", "waiting", "failed", "blocked"].includes(s.state))
      || stages.find((s) => s.state !== "done" && s.state !== "pending") || stages[0];
    S.stage = current.key;
    S.selected = { type: "stage", id: S.stage };
  }
  if ((S.progress && S.progress.status === "completed") || (S.progress && S.progress.status === "delivery_pending")) {
    loadSummary();
  }
  render();
  if (replayAt) await enterReplay(Number(replayAt));
  setInterval(() => {
    pollProgress();
    if (Date.now() - (S.jobLoadedAt || 0) > 2000) { S.jobLoadedAt = Date.now(); loadJob(); }
  }, 1000);
  setInterval(loadHealth, 5000);
}
init();
