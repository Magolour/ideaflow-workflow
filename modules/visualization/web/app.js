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

/* 实例状态文案（Progress.status） */
const INSTANCE_LABEL = {
  created: "未启动", waiting_human: "等待人工", running: "执行中",
  delivery_pending: "待确认交付", completed: "已完成", blocked: "阻塞",
  aborted: "已中止", error: "出错",
};

/* 立场四态（contracts.py 的 STANCES）与共识状态（CONSENSUS_STATES） */
const STANCE_LABEL = { agree: "赞同", conditional: "有条件", oppose: "反对", disagree: "反对", unreviewed: "未评审" };
const STANCE_CLASS = { agree: "passed", conditional: "blocked", oppose: "failed", disagree: "failed", unreviewed: "unverified" };
const CONSENSUS_CLASS = {
  consensus: "passed", conditional: "blocked", pending_verification: "unverified", no_consensus: "failed",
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
/* 图编辑错误码（contracts/README 第 21 条） */
const GRAPH_ERRORS = {
  GRAPH_CYCLE: "编辑后成环",
  GRAPH_DANGLING: "引用了不存在的任务",
  GRAPH_SELF_DEP: "自依赖",
  GRAPH_DUP_ID: "任务编号重复",
  GRAPH_EDGE_EXISTS: "依赖已存在",
  GRAPH_TASK_STARTED: "改动或删除已开始的任务",
  PLAN_VERSION_STALE: "计划版本已变化",
  INVALID_OP: "不支持的编辑操作",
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
  runDetail: null,         // /api/run 的历史运行（?run= 时使用）
  events: [],              // 累计事件
  cursor: 0,
  summary: null,           // /api/summary
  summaryState: "",        // "" | "pending"（409 NOT_TERMINAL）| "error"
  replay: null,            // 回放快照 {state, edges, at, seq}
  mode: "live",            // live | replay
  stage: "",               // 当前阶段 key
  view: "graph",           // process | graph | board
  selected: null,          // {type:'task'|'stage'|'delivery'|..., id}
  health: {},              // /api/agg/health
  lastSync: 0,
  staleMs: 0,
  errors: {},              // 各接口错误：{progress: {...}, job: {...}}
  editing: null,           // 图编辑：{mode:'add'|'del'|'type', from, type}
  workspace: null,         // /api/workspace 产物列表
  workspaceLoaded: false,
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
const postRawJson = (path, text) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json; charset=utf-8" }, body: text,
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
  if (S.mode === "replay") return;   // 回放时暂停实时轮询，退出后从最后 seq 继续增量（文档 5.2）
  try {
    const data = await getJson(`/api/progress?since=${S.cursor}&limit=200`);
    S.progress = data;
    S.lastSync = Date.now();
    S.staleMs = 0;
    setError("progress", null);
    const doneCount = Array.isArray(data.tasks) ? data.tasks.filter((t) => t.status === "done").length : 0;
    if (doneCount !== (S.lastDoneCount || 0)) {
      S.lastDoneCount = doneCount;
      S.workspaceLoaded = false;
    }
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

let jobLoading = false;
async function loadJob(force = true) {
  if (jobLoading && !force) return;
  const runId = runIdFromUrl();
  const jobId = jobIdFromUrl();
  if (runId) {
    if (!force && S.runDetail && S.runDetail.id === runId) return;
    /* 历史运行：/api/run 返回 {id, flow, board, consensus_matrix, spec, audit, snapshot, features, events} */
    jobLoading = true;
    try {
      S.runDetail = await getJson(`/api/run?id=${encodeURIComponent(runId)}`);
      setError("job", null);
    } catch (error) {
      setError("job", error);
    } finally {
      jobLoading = false;
    }
    render();
    return;
  }
  if (!jobId) { S.job = null; S.jobResult = null; render(); return; }
  /* 定时轮询在 job 已终态且 runDetail 已就绪时不再重复拉取，避免刷屏与竞态；
     仍检查是否需要补提交编排器。 */
  const alreadyTerminal = S.job && S.job.id === jobId
    && ["done", "error"].includes(S.job.state)
    && (S.job.state === "error" || (S.jobResult && S.jobResult.run_id && S.runDetail && S.runDetail.id === S.jobResult.run_id));
  if (!force && alreadyTerminal) {
    if (S.job.state === "done" && S.jobResult && S.jobResult.run_id) {
      maybeAutoStart(S.jobResult.run_id, S.job && S.job.live);
    }
    return;
  }
  jobLoading = true;
  try {
    const data = await getJson(`/api/job?id=${encodeURIComponent(jobId)}`);
    S.job = (data && data.job) || null;
    S.jobResult = (S.job && S.job.result) || null;
    setError("job", null);
    /* /api/job 的 result 不含 consensus_matrix；按契约补一次 /api/run 拿矩阵与完整规格 */
    const doneRunId = S.jobResult && S.jobResult.run_id;
    if (doneRunId) {
      try {
        S.runDetail = await getJson(`/api/run?id=${encodeURIComponent(doneRunId)}`);
      } catch (error) {
        setError("run", error);
      }
      render();
      maybeAutoStart(doneRunId, S.job && S.job.live);
      return;
    }
  } catch (error) {
    setError("job", error);
  } finally {
    jobLoading = false;
  }
  render();
}

/* 需求分析完成后统一由这里自动提交编排器（去重防竞态，不再依赖弹窗轮询或整页刷新） */
async function maybeAutoStart(runId, live) {
  const p = S.progress || {};
  if (!runId || p.total) return;
  if (autoStartFor === runId || S.mode === "replay") return;
  autoStartFor = runId;
  S.handoffError = "";
  try {
    toast("规格已生成，正在提交编排器…", "ok");
    await getJson(`/api/start-from-run?run_id=${encodeURIComponent(runId)}`
      + `&codegen=${live ? "on" : "off"}`);
    toast("规格已生成，已提交编排器", "ok");
    await pollProgress();
    if (S.view !== "panorama" && ["discussion", "snapshot", "draft", "review", "spec"].includes(S.stage)
        && S.progress && S.progress.total) {
      selectStage("plan");
    } else {
      render(true);
    }
  } catch (error) {
    S.handoffError = error.code; render();
    toast(`自动提交失败：${error.message}（可在任务计划页手动提交）`, "error");
  }
}

async function submitJobRun() {
  const runId = S.jobResult && S.jobResult.run_id;
  if (!runId) { toast("没有可提交的规格", "error"); return; }
  try {
    await getJson(`/api/start-from-run?run_id=${encodeURIComponent(runId)}`
      + `&codegen=${S.job && S.job.live ? "on" : "off"}`);
    toast("已提交编排器", "ok");
    await pollProgress();
    selectStage("plan");
  } catch (error) {
    toast(`提交失败：${error.message}`, "error");
  }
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
    S.summaryState = "";
    setError("summary", null);
  } catch (error) {
    S.summary = null;
    const code = (error.body && error.body.error) || error.code;
    /* 未终态是正常状态，不是错误（409 NOT_TERMINAL） */
    S.summaryState = code === "NOT_TERMINAL" ? "pending" : "error";
    setError("summary", code === "NOT_TERMINAL" ? null : error);
  }
  render();
}

async function enterReplay(seq) {
  try {
    let data = null;
    let target = seq;
    for (let step = 0; step <= 8 && target >= 0; step += 1) {
      try {
        data = await getJson(`/api/replay?seq=${target}`);
        break;
      } catch (error) {
        const missing = (error.body && error.body.error) || error.code;
        if (error.status !== 404 || step === 8) throw error;
        target -= 1;
      }
    }
    if (!data) throw new Error("没有可回放的状态");
    seq = target;
    S.replay = { ...data, seq };
    S.mode = "replay";
    document.body.dataset.mode = "replay";
    const range = $("#replayRange");
    if (range) {
      range.max = String(S.progress && S.progress.total ? (S.events.length ? S.events[S.events.length - 1].seq : seq) : seq);
      range.value = String(seq);
    }
    render();
  } catch (error) {
    const code = (error.body && error.body.error) || error.code;
    if (code === "SEQ_OUT_OF_RANGE") {
      const max = error.body && error.body.details && error.body.details.max;
      toast(`seq 超出范围${max != null ? `（0–${max}）` : ""}`, "error");
    } else if (error.status === 404) {
      toast("回放接口不可用（GET /api/replay）", "error");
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
/* 需求侧数据源：?job= 取 result，?run= 取历史运行详情（字段名不同，按来源判断） */
const getResult = () => S.jobResult || S.runDetail || null;
const tasks = () => { const s = viewState(); return Array.isArray(s.tasks) ? s.tasks : []; };
const edges = () => {
  if (S.mode === "replay" && S.replay) {
    if (Array.isArray(S.replay.edges)) return S.replay.edges;
    if (S.replay.state && Array.isArray(S.replay.state.edges)) return S.replay.state.edges;
    /* 契约的 replay 只返回 state + at；依赖边用当前图（回放只改任务状态，不改拓扑） */
    return (S.progress && Array.isArray(S.progress.edges)) ? S.progress.edges : [];
  }
  const s = viewState();
  return Array.isArray(s.edges) ? s.edges : [];
};
const layers = () => { const s = viewState(); return Array.isArray(s.layers) ? s.layers : []; };
const decisions = () => { const s = viewState(); return Array.isArray(s.decisions) ? s.decisions : null; };
const delivery = () => viewState().delivery || null;
const discussion = () => {
  const r = getResult();
  return (r && r.discussion) || null;
};
const taskById = (id) => tasks().find((t) => t.task_id === id) || null;
const sourceEdges = () => edges();

/* 评审任务折叠（方案 1）：图只画开发/测试，评审作为测试节点上的徽章；
   计划表、事件流、回放仍保留 T{n}R，数据不删。 */
const isReviewTask = (t) => !!t && (t.kind === "review" || /R\d*$/.test(String(t.task_id || "")));
const isTestTask = (t) => !!t && (t.kind === "test" || /T\d+T\d*$/.test(String(t.task_id || "")));
const graphTasks = () => tasks().filter((t) => !isReviewTask(t) && !isTestTask(t));
const graphEdges = () => {
  const ids = new Set(graphTasks().map((t) => t.task_id));
  return sourceEdges().filter((e) => ids.has(e.from) && ids.has(e.to));
};
const reviewsFor = (taskId) => tasks().filter(
  (t) => isReviewTask(t) && (t.depends_on || []).includes(taskId));
const testsFor = (taskId) => tasks().filter(
  (t) => isTestTask(t) && (t.depends_on || []).includes(taskId));
const graphLayers = () => {
  const ids = graphTasks().map((t) => t.task_id);
  const visible = new Set(ids);
  /* 事件里没有边时（旧实例/回放缺 edges）回退服务端分层，剔除已折叠的评审 */
  const fromServer = layers().map((layer) => layer.filter((id) => visible.has(id))).filter((l) => l.length);
  if (!graphEdges().length && fromServer.length) return fromServer;
  const level = new Map(ids.map((id) => [id, 0]));
  const ins = new Map();
  graphEdges().filter((e) => e.type !== "resource").forEach((e) => {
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
};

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
  const result = getResult() || {};
  const jobState = S.job ? S.job.state : (Object.keys(result).length ? "done" : "");
  const jobMissing = !S.job && !S.runDetail;
  const events = (S.mode === "replay" && S.replay)
    ? S.events.filter((row) => row.seq <= S.replay.seq) : S.events;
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
    stages.slice(0, 5).forEach((s) => { s.state = "pending"; s.meta = "本次未参与（规格入口）"; });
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
    /* 规格状态以 Progress.spec 为准（编排器按当前 spec.json 装配），缺失时才回落到需求模块 */
    const liveSpec = progress.spec || null;
    const specStatus = (liveSpec && liveSpec.status) || (spec && spec.status);
    const specVersion = (liveSpec && liveSpec.version != null) ? liveSpec.version
      : (spec ? spec.version : null);
    const specLabel = {
      confirmed: "已确认", awaiting_human: "待确认", blocked: "有阻断", draft: "草稿",
    }[specStatus] || specStatus;
    Object.assign(by("spec"), {
      state: specStatus ? (specStatus === "awaiting_human" ? "waiting"
        : (specStatus === "confirmed" ? "done" : (specStatus === "blocked" ? "failed" : "running")))
        : "pending",
      meta: specVersion != null ? `v${specVersion} · ${specLabel || specStatus}` : "未开始",
      at: firstAt("spec_generated"),
    });
  }

  /* ---- 后四阶段：编排器 ---- */
  const status = progress.status;
  const term = tasks().length > 0 && tasks().every((t) => ["done", "skipped"].includes(t.status));
  const graphBuilt = seeAction("graph_built") || (!!progress.graph_id && tasks().length > 0);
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
    meta: graphBuilt
      ? `${graphEdges().length} 边 · ${graphLayers().length} 层`
        + ` · 测试 ${tasks().filter(isTestTask).length}`
        + (tasks().filter(isReviewTask).length
          ? ` · 评审 ${tasks().filter(isReviewTask).length} 折叠` : "")
      : "未开始",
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

  /* Progress.phase 优先（契约 6.1 / 文档 3.4）：取值 discussion…delivery，与九阶段 key 一一对应。
     只在事件还没把该阶段推起来时补一个 running，不覆盖 waiting / failed。 */
  const phase = progress.phase;
  if (phase && STAGE_INDEX[phase] != null) {
    const target = stages[STAGE_INDEX[phase]];
    if (target.state === "pending") target.state = "running";
    target.phaseHint = true;
  }
  function seeAction(action) { return seen(action); }
  return stages;
}

/* 质量门禁汇总（表 2 / 7.3）：契约、规格自审查、计划评审 */
function gateSummary() {
  const result = getResult() || {};
  const audits = Array.isArray(result.audits) ? result.audits : null;
  const planReview = viewState().plan_review || null;
  const rows = [];
  rows.push({
    key: "contract", label: "契约",
    state: S.errors.progress ? "unknown" : "ok",
    detail: S.errors.progress ? "编排器不可用" : "已连接",
  });
  const liveSpec = viewState().spec || null;
  if (liveSpec && liveSpec.audit_counts) {
    /* 编排器按当前 spec.json 装配的审计结论，优先于需求模块生成时的快照 */
    const blocking = Number(liveSpec.audit_counts.blocking || 0);
    rows.push({ key: "audit", label: "自审查", state: blocking ? "warn" : "ok",
      detail: blocking ? `${blocking} 阻断` : "通过" });
  } else if (!audits) {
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
  const byId = new Map(graphTasks().map((t) => [t.task_id, t]));
  const weight = (id) => {
    const t = byId.get(id);
    return t && typeof t.estimate_days === "number" ? t.estimate_days : 1;
  };
  const inbound = new Map();
  graphEdges().filter((e) => e.type !== "resource").forEach((e) => {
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
  graphTasks().forEach((t) => { const cand = best(t.task_id); if (cand.total > top.total) top = cand; });
  return { nodes: new Set(top.path), edges: new Set(top.path.slice(1).map((id, i) => `${top.path[i]}->${id}`)), total: top.total };
}

/* 交付三态（表 14）：任一 exit_code≠0 → failed；有证据且全 0 → passed；无证据 → unverified */
/* 交付三态（contracts/README 第 17、22 条）：
   - 没跑命令（manual / codegen…）→ unverified，即使 exit_code=-1 也不能算 failed
   - 最新一条证据 exit_code != 0 → failed
   - 最新一条真实跑过命令且 exit_code == 0 → passed */
function evidenceKind(entry) {
  const command = String((entry && entry.command) || "");
  if (!command) return "unknown";
  if (command === "manual") return "manual";
  if (command.startsWith("codegen")) return "codegen";
  return "command";
}
function isGeneratedEvidence(entry) {
  const kind = evidenceKind(entry);
  return kind === "manual" || kind === "codegen";
}
/* 证据徽标与命令列：缺命令时显示“无命令/—”，不要兜底成 manual 误导复盘 */
function evidenceBadge(entry) {
  const kind = evidenceKind(entry);
  if (kind === "command") return "exit " + esc(entry.exit_code);
  if (kind === "unknown") return "无命令";
  return kind === "codegen" ? "已生成" : "人工证据";
}
function evidenceCommandText(entry) {
  return esc(String((entry && entry.command) || "")) || "—";
}
function evidenceState(evidence) {
  const rows = Array.isArray(evidence) ? evidence : [];
  if (!rows.length) return "unverified";
  const latest = rows[rows.length - 1];
  if (isGeneratedEvidence(latest)) return "unverified";
  const exit = Number(latest.exit_code);
  if (Number.isFinite(exit) && exit !== 0) return "failed";
  return "passed";
}
/* 单条证据的三态：生成不算验证，manual/codegen 统一灰，不按 exit_code 标红 */
function evidenceRowState(entry) {
  if (isGeneratedEvidence(entry)) return "unverified";
  const exit = Number(entry && entry.exit_code);
  if (Number.isFinite(exit) && exit !== 0) return "failed";
  return exit === 0 ? "passed" : "unverified";
}
function acceptanceOf(item, task) {
  if (item && item.acceptance) return item.acceptance;
  return evidenceState(task && task.evidence);
}
function acceptanceBadge(state) {
  const map = {
    passed: ["passed", "passed 通过"],
    failed: ["failed", "failed 失败"],
    unverified: ["unverified", "unverified 未验证"],
  };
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
  const waiting = p.waiting_on || null;
  const todo = $("#todoChip");
  if (todo) {
    if (waiting) {
      const label = { plan_approval: "计划待批准", task_failed: "任务失败待处理",
        task_execution: "人工节点待处理", delivery_confirm: "交付待确认" }[waiting.gate_type] || waiting.gate_type;
      todo.textContent = `待处理：${label} · ${waiting.object_id}`;
      todo.hidden = false;
    } else {
      todo.hidden = true;
    }
  }
  const jobId = jobIdFromUrl();
  $("#projectSel").title = jobId ? `job ${jobId}` : "未绑定需求模块 job";
  const projectLabel = (p.spec && p.spec.spec_id ? `${p.spec.spec_id}${p.spec.version != null ? " v" + p.spec.version : ""}` : "")
    || p.spec_version || p.plan_id || (jobId ? "需求模块 job" : "当前运行");
  const projectSel = $("#projectSel");
  if (!projectSel.options.length || projectSel.options[0].textContent !== projectLabel) {
    projectSel.innerHTML = `<option>${esc(projectLabel)}</option>`;
  }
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
  $("#gateCount").textContent = pending ? `${pending} 项待处理` : "全部通过";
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

function renderSignature() {
  const p = viewState() || {};
  const rows = (p.tasks || []).map((t) => `${t.task_id}:${t.status}:${(t.evidence || []).length}`).join(",");
  const logs = S.job && Array.isArray(S.job.logs) ? S.job.logs : [];
  const lastLog = logs.length ? logs[logs.length - 1] : null;
  const jobSig = S.job
    ? `${S.job.id || ""}:${S.job.state || ""}:${logs.length}:${lastLog ? (lastLog.at + ":" + (lastLog.text || "").slice(0, 40)) : ""}:${S.job.error ? (S.job.error.code || S.job.error.message || "") : ""}`
    : "";
  const sigOf = (obj) => obj ? [
    obj.run_id || obj.id || "",
    obj.snapshot ? `${obj.snapshot.version || ""}:${(obj.snapshot.items || []).length}` : "",
    obj.spec ? `${obj.spec.version || ""}:${obj.spec.status || ""}:${obj.spec.escalation ? obj.spec.escalation.id : ""}` : "",
    Array.isArray(obj.events) ? obj.events.length : "",
  ].join(":") : "";
  const resSig = `${sigOf(S.jobResult)}/${sigOf(S.runDetail)}`;
  const wsSig = S.workspace && Array.isArray(S.workspace.files) ? S.workspace.files.length : "";
  const errSig = `${S.errors.progress ? S.errors.progress.message : ""}:${S.errors.job ? S.errors.job.message : ""}`;
  const healthSig = `${S.health && S.health.orchestrator ? (S.health.orchestrator.ok ? 1 : 0) : ""}:${S.health && S.health.requirements ? (S.health.requirements.ok ? 1 : 0) : ""}`;
  return [S.stage, S.view, S.handoffError, JSON.stringify(models), S.mode, S.replay ? S.replay.seq : "",
    p.status, p.waiting_on ? p.waiting_on.object_id : "",
    p.delivery ? p.delivery.status : "", rows,
    S.editing ? S.editing.mode : "", S.onlyCritical, S.statusFilter, S.zoom,
    S.selected ? S.selected.id : "", S.events.length,
    jobSig, resSig, wsSig, errSig, healthSig, S.summary ? "1" : "0"].join("|");
}

function render(force) {
  const active = document.activeElement;
  if (!force && active && active.tagName === "SELECT") return;  /* 下拉框打开时不重绘 */
  const signature = renderSignature();
  if (!force && signature === S.lastRenderSig) return;
  S.lastRenderSig = signature;
  renderTopbar();
  renderRail();
  renderMainHead();
  renderStageHead();
  renderView();
  renderInspector();
  renderStatusbar();
  renderReplayBar();
}

/* ---------- 图标（内联 SVG，页面保持自包含） ---------- */
const ICONS = {
  chat: '<path d="M21 12a8 8 0 0 1-8 8H7l-4 3v-6a8 8 0 1 1 18-5Z"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5 9-5ZM3 13l9 5 9-5M3 17l9 5 9-5"/>',
  check: '<path d="m20 6-11 11-5-5"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/>',
  code: '<path d="m8 6-6 6 6 6M16 6l6 6-6 6"/>',
  play: '<path d="m6 3 14 9-14 9V3Z"/>',
  box: '<path d="M21 8 12 3 3 8v8l9 5 9-5V8Z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
  flag: '<path d="M4 22V3h12l-2 4 2 4H4"/>',
  users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.9"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  alert: '<path d="M12 3 2 21h20L12 3Z"/><path d="M12 10v5M12 18h.01"/>',
  download: '<path d="M12 3v12m0 0 4-4m-4 4-4-4"/><path d="M4 21h16"/>',
  prd: '<path d="M6 3h9l3 3v15H6V3Z"/><path d="M9 9h6M9 13h6M9 17h4"/>',
};
function icon(name, cls) {
  const path = ICONS[name] || ICONS.file;
  return `<svg class="icon${cls ? " " + cls : ""}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
}
const STAGE_ICON = { discussion: "chat", snapshot: "list", draft: "layers", review: "check",
  spec: "file", plan: "flag", graph: "box", execution: "play", delivery: "check" };
const AVATAR_COLORS = ["#e8f0ff", "#eaf7ef", "#fff4e6", "#f3ecff", "#e9f6fb", "#fdeef1"];
const AVATAR_INK = ["#2f5fd0", "#1f7a4d", "#b0611a", "#6b3fbf", "#1b6f8a", "#b13b53"];

/* ---------- 阶段页：每页只放该阶段的内容 ---------- */
function renderView() {
  if (S.view === "panorama") {
    $("#view-graph").hidden = $("#view-board").hidden = $("#overlay").hidden = true;
    $("#view-process").hidden = false;
    $("#view-process").innerHTML = panorama();
    $("#view-process").querySelectorAll("[data-jump]").forEach(node => {
      node.onclick = () => selectStage(node.dataset.jump);
      node.onkeydown = e => { if (["Enter"," "].includes(e.key)) { e.preventDefault(); node.onclick(); } };
    });
    return;
  }
  const graphStage = S.stage === "graph";
  const stageHost = $("#view-process");
  const graphHost = $("#view-graph");
  $("#view-board").hidden = true;
  graphHost.hidden = !graphStage;
  stageHost.hidden = graphStage;
  if (graphStage) {
    renderGraph();
  } else {
    stageHost.innerHTML = stagePage(S.stage);
  }
  renderOverlay();
}

function renderStageHead() {
  if (S.view === "panorama") { $("#stageHead").innerHTML = "<h2>全景流程图</h2>"; return; }
  const stages = computeStages();
  const stage = stages.find((row) => row.key === S.stage) || stages[0];
  const labels = { done: "已完成", running: "进行中", waiting: "等待人工",
    failed: "失败", blocked: "阻塞", pending: "未开始" };
  const wait = (viewState() || {}).waiting_on;
  const waitStage = { plan_approval: "plan", task_execution: "execution",
    task_failed: "execution", delivery_confirm: "delivery" }[wait && wait.gate_type] || "plan";
  const waitName = (STAGES.find((row) => row.key === waitStage) || {}).name || "任务计划";
  const banner = wait ? `<div class="gate-banner">${icon("alert")}
      <span>流程停在人工门：<b>${esc(GATE_LABEL[wait.gate_type] || wait.gate_type)}</b>（${esc(wait.object_id || "")}），系统不会自己继续。</span>
      <button class="btn primary small" data-goto-wait="${waitStage}">去「${esc(waitName)}」处理</button></div>` : "";
  $("#stageHead").innerHTML = `
    <div class="sh-main">
      <span class="sh-icon">${icon(STAGE_ICON[stage.key] || "file")}</span>
      <div class="sh-text"><h2>${esc(stage.name)}</h2><p>${esc(stage.meta || "")}${S.editing ? " · 编辑中：只能改未开始的任务，已开始的任务请用变更重新入队" : ""}</p></div>
      <span class="pill ${stage.state}">${labels[stage.state] || stage.state}</span>
    </div>
    <div class="sh-actions">${stageActions(stage.key)}</div>
    ${banner}`;
  const go = $("#stageHead [data-goto-wait]");
  if (go) go.addEventListener("click", () => selectStage(go.dataset.gotoWait));
}

async function reopenTask(taskId) {
  const instanceDone = ["completed", "blocked", "aborted"].includes((viewState() || {}).status);
  if (instanceDone) {
    toast("实例已交付，不能再改任务；返工请重新发起运行", "error");
    return;
  }
  openModal({
    title: `重新打开 ${taskId}`,
    hint: "任务回到 pending 重新执行；旧证据会归档为 evidence.vN.json，新一次执行覆盖最新证据。",
    needReason: true,
    requireText: true,
    reasonLabel: "变更理由（必填，写入决策记录）",
    onOk: async (reason) => {
      await postJson("/api/events", {
        type: "change", change_id: `CR-${Date.now()}`, reopen: [taskId],
        summary: reason,
      });
      toast(`${taskId} 已重新打开`, "ok");
      await pollProgress();
    },
  });
}

async function requestChange() {
  openModal({
    title: "提交变更",
    hint: "用一句话说明要改什么（例如：把通知提醒拆成两个任务）。系统会按影响面重置相关任务，重新待批准。",
    needReason: true,
    requireText: true,
    reasonLabel: "变更内容（必填）",
    onOk: async (reason) => {
      await postJson("/api/events", {
        type: "change", change_id: `CR-${Date.now()}`,
        change_type: "task", summary: reason,
      });
      toast("变更已提交，相关任务重新进入调度", "ok");
      await pollProgress();
    },
  });
}
function stageActions(key) {
  const p = viewState() || {};
  const waiting = p.waiting_on || null;
  const instanceDone = ["completed", "blocked", "aborted"].includes(p.status || "");
  const hasRun = !!(p && p.total);
  const buttons = [];
  if (key === "plan" && !hasRun && S.job && S.job.state === "done"
      && S.jobResult && S.jobResult.run_id && S.mode !== "replay") {
    buttons.push(`<button class="btn primary" data-submit-run="1">提交规格到编排器</button>`);
  }
  if (key === "plan" && waiting && waiting.gate_type === "plan_approval") {
    buttons.push(`<button class="btn primary" data-plan-op="approve">批准计划</button>`,
      `<button class="btn ghost" data-plan-op="plan">退回计划</button>`);
  }
  if (key === "delivery") {
    const dlv = delivery();
    if (dlv && dlv.status === "draft" && p.status === "delivery_pending") {
      buttons.push(`<button class="btn primary" data-deliver="ok">确认交付</button>`,
        `<button class="btn ghost" data-deliver="no">退回</button>`);
    }
  }
  if (key === "execution" && waiting && waiting.gate_type === "task_failed") {
    const id = esc(waiting.object_id);
    buttons.push(`<button class="btn primary" data-task-op="approve" data-task-id="${id}">放行</button>`,
      `<button class="btn ghost" data-task-op="retry" data-task-id="${id}">重试</button>`,
      `<button class="btn ghost" data-task-op="skip" data-task-id="${id}">跳过</button>`);
  }
  if ((key === "plan" || key === "execution") && hasRun && !instanceDone && S.mode === "live") {
    buttons.push(`<button class="btn ghost" data-change="1">变更</button>`);
  }
  return buttons.join("");
}

function stagePage(key) {
  switch (key) {
    case "discussion": return pageDiscussion();
    case "snapshot": return pageSnapshot();
    case "draft": return pageDraft();
    case "review": return pageReview();
    case "spec": return pageSpec();
    case "plan": return pagePlan();
    case "execution": return pageExecution();
    case "delivery": return pageDelivery();
    default: return pageDiscussion();
  }
}

function pageHero(title, lead, extra) {
  return `<div class="page-hero"><div><h3>${esc(title)}</h3><p>${esc(lead || "")}</p></div>${extra || ""}</div>`;
}

function stageEmpty(title, text, actionsHtml) {
  return `<div class="page"><div class="empty-note">
      ${icon("chat")}
      <b>${esc(title)}</b>
      <p>${esc(text || "")}</p>
      <div class="row-actions">${actionsHtml || ""}</div>
    </div></div>`;
}
function runNewIdeaBtn() {
  return `<button class="btn primary" data-nr="idea">用需求文本运行</button>`;
}
function runNewSpecBtn() {
  return `<button class="btn ghost" data-nr="spec">导入规格</button>`;
}

function reqMissing() {
  return !S.job && !S.runDetail;
}

function jobLogs() {
  return (S.job && Array.isArray(S.job.logs)) ? S.job.logs : [];
}

function jobRunning() {
  return !!(S.job && ["running", "queued", "pending", "starting"].includes(S.job.state));
}

/* 需求分析进行中：把 job 日志当实时进度，别让页面看起来卡死 */
function stageRunning(title) {
  const logs = jobLogs();
  const rows = logs.slice(-40).reverse().map((row) => `
    <li><span class="mono">${row.at != null ? `${Math.round(row.at)}s` : ""}</span><span>${esc(row.text || "")}</span></li>`).join("");
  return `<div class="page">
    ${pageHero(title, "需求分析进行中 · 模型单轮约 10–60 秒，页面每 2 秒刷新", "")}
    <div class="card"><h4>${icon("clock")}实时进度<span class="count">${logs.length} 条</span></h4>
      ${rows ? `<ul class="claim-list">${rows}</ul>` : '<p class="muted">正在提交任务，等待第一条进度…</p>'}
      <p class="muted">每个阶段结束会写进运行目录；全部完成后这里自动换成结果。</p>
    </div></div>`;
}

function pageDiscussion() {
  if (reqMissing()) return stageEmpty("本次没有走需求分析", "从规格入口进入时，讨论、快照、草案、评审这四步不参与；用需求文本运行入口 1 才能看到六角色讨论。", runNewIdeaBtn() + runNewSpecBtn());
  const res = getResult() || {};
  const disc = res.discussion;
  if (!disc) {
    if (jobRunning()) return stageRunning("六角色讨论");
    return stageEmpty("讨论数据没有被保存", "这次运行可能是在旧版本需求模块上跑的；重新跑一次入口 1 即可看到角色发言。", runNewIdeaBtn());
  }
  const roles = (disc.roles || []).map((role, i) => `
    <div class="role-card">
      <span class="avatar" style="background:${AVATAR_COLORS[i % 6]};color:${AVATAR_INK[i % 6]}">${esc((role.name || "?").slice(0, 1))}</span>
      <div class="role-main"><b>${esc(role.name || role.id)}</b><p>${esc(role.focus || "")}</p></div>
      <div class="role-meta"><span>${role.claims || 0} 主张</span><span>${role.objections || 0} 异议</span></div>
    </div>`).join("");
  const steps = (disc.stages || []).map((row) => `<span class="step ${row.done ? "done" : ""}">${row.done ? icon("check") : ""}${esc(row.label)}</span>`).join("");
  const claims = (disc.claims || []).slice(0, 8).map((row) => `
    <li><span class="mono">${esc(row.id || "")}</span><span>${esc(row.text || "")}</span></li>`).join("");
  return `<div class="page">
    ${pageHero("六角色讨论", `第 ${disc.round || 1} 轮 · ${(disc.claims || []).length} 条主张 · ${(disc.objections || []).length} 条异议`, `<div class="steps">${steps}</div>`)}
    <div class="role-grid">${roles}</div>
    <div class="card"><h4>${icon("chat")}主要主张</h4>
      ${claims ? `<ul class="claim-list">${claims}</ul>` : `<p class="muted">没有主张记录。</p>`}
    </div>
    ${(disc.objections || []).length ? `<div class="card"><h4>${icon("alert")}异议与风险<span class="count">${disc.objections.length}</span></h4>
      <ul class="claim-list">${disc.objections.slice(0, 8).map((row) => `<li><span class="mono">${esc(row.id || "")}</span><span>${esc(row.text || "")}</span></li>`).join("")}</ul></div>` : ""}
    ${(res.events || []).length ? `<div class="card"><h4>${icon("clock")}讨论时间线<span class="count">${(res.events || []).length} 条</span></h4>
      <ul class="claim-list">${(res.events || []).slice(-16).reverse().map((row) => `<li><span class="mono">#${row.seq}</span><span>${esc(row.action)} · ${esc(row.detail || "")}</span></li>`).join("")}</ul></div>` : ""}
  </div>`;
}

function runIdOf() {
  return (S.jobResult && S.jobResult.run_id) || (S.runDetail && S.runDetail.id) || "";
}
function currentSpecOf() {
  const rdSpec = S.runDetail && S.runDetail.spec;
  const jrSpec = S.jobResult && S.jobResult.spec;
  if (rdSpec && jrSpec) {
    return Number(rdSpec.version || 0) >= Number(jrSpec.version || 0) ? rdSpec : jrSpec;
  }
  return rdSpec || jrSpec || null;
}
function escalationOf() {
  const spec = currentSpecOf();
  if (spec && spec.escalation) return spec.escalation;
  if (S.runDetail && S.runDetail.spec && S.runDetail.spec.escalation) return S.runDetail.spec.escalation;
  if (S.jobResult && S.jobResult.question) return S.jobResult.question;
  return null;
}
function specRefOf() {
  const spec = currentSpecOf() || {};
  return { spec_id: spec.spec_id || spec.id || "", version: spec.version, hash: spec.hash || "" };
}
async function editSnapshotItem(itemId) {
  const res = getResult() || {};
  const item = ((res.snapshot || {}).items || []).find((row) => row.id === itemId);
  if (!item) return;
  const runId = runIdOf();
  if (!runId) { toast("当前没有可编辑的运行", "error"); return; }
  openModal({
    title: `编辑 ${itemId}`,
    hint: "修改需求原文会触发规格升版与重新审查，旧版本保留。",
    needReason: false,
    textLabel: "需求文本",
    textValue: item.text || "",
    requireText: true,
    onOk: async (reason, text) => {
      const ref = specRefOf();
      await patchJson("/api/spec/item", {
        run_id: runId, item_id: itemId, text,
        expected_version: ref.version, expected_hash: ref.hash,
        actor: "human:web",
      });
      toast(`已更新 ${itemId}`, "ok");
      await loadJob();
    },
  });
}
async function answerEscalation(option) {
  const question = escalationOf();
  if (!question) { toast("当前没有待回答的问题", "error"); return; }
  openModal({
    title: `处理 ${question.id}`,
    hint: question.question || "",
    needReason: false,
    textLabel: "补充说明 / 自定义决策内容（写入决策记录）",
    textValue: option,
    requireText: true,
    onOk: async (reason, text) => {
      await postJson("/api/spec/answer", {
        run_id: runIdOf(), spec_ref: specRefOf(), question_id: question.id,
        option, answer: text, actor: "human:web",
      });
      toast("已回答人工问题", "ok");
      await loadJob(true);
    },
  });
}

function pageSnapshot() {
  if (reqMissing()) return stageEmpty("本次没有需求快照", "规格入口直接带着已审定的规格进入，跳过了快照确认。", runNewIdeaBtn());
  const snap = (getResult() || {}).snapshot;
  if (!snap) return jobRunning() ? stageRunning("需求快照") : stageEmpty("快照没有被保存", "重新跑一次入口 1，快照会写入运行目录。", runNewIdeaBtn());
  const groups = [["requirement", "明确要求"], ["constraint", "约束"], ["open", "待澄清"]];
  const body = groups.map(([type, label]) => {
    const rows = (snap.items || []).filter((item) => item.type === type);
    if (!rows.length) return "";
    return `<div class="card"><h4>${icon("list")}${label}<span class="count">${rows.length}</span></h4>
      <ul class="claim-list">${rows.map((item) => `
        <li><span class="mono">${esc(item.id)}</span><span>${esc(item.text || "")}</span>
        <span class="tag">${esc(item.priority || "")}</span>
        ${item.type === "requirement" ? `<button class="btn ghost small" data-edit-item="${esc(item.id)}">编辑</button>` : ""}</li>`).join("")}</ul></div>`;
  }).join("");
  const versions = ((getResult() || {}).history || {}).snapshot || [];
  const chip = versions.length > 1 ? ` · 版本 ${versions.map((v) => `v${v}`).join(" → ")}` : "";
  return `<div class="page">${pageHero("需求快照", `${snap.snapshot_id || snap.id || ""} v${snap.version}${chip}`)}${body}</div>`;
}

function pageDraft() {
  if (reqMissing()) return stageEmpty("本次没有方案草案", "规格入口直接导入成品规格，A/B 出案没有参与。", runNewIdeaBtn());
  const res = getResult() || {};
  const drafts = res.drafts || [];
  if (!drafts.length) return jobRunning() ? stageRunning("方案草案") : stageEmpty("草案没有被保存", "重新跑一次入口 1，草案会写入运行目录的 drafts/。", runNewIdeaBtn());
  const base = (res.spec && res.spec.base_draft) || "";
  const cards = drafts.map((draft) => `
    <div class="card draft-card ${draft.group === base ? "base" : ""}">
      <div class="draft-head"><b>${esc(draft.group)} · ${esc(draft.group_name || "")}</b>
        ${draft.group === base ? `<span class="badge passed">基线</span>` : ""}</div>
      <p>${esc(draft.summary || draft.objective || "")}</p>
      <div class="draft-meta"><span>${icon("clock")}${draft.commit_days} 天</span>
        <span>${(draft.decisions || []).length} 条决策</span>
        ${draft.declined ? `<span class="tag">被否</span>` : ""}</div>
    </div>`).join("");
  return `<div class="page">${pageHero("方案草案", "两组独立出案，取其一作为规格基线")}<div class="draft-grid">${cards}</div></div>`;
}

function pageReview() {
  if (reqMissing()) return stageEmpty("本次没有评审记录", "规格入口不经过方案评审；用需求文本运行才能看到评审整合。", runNewIdeaBtn());
  const res = getResult() || {};
  const reviews = res.reviews || {};
  const rows = Object.entries(reviews.drafts || {}).map(([group, row]) => `
    <tr><td class="mono">${esc(group)}</td><td>${row.weighted != null ? row.weighted : "—"}</td>
      <td>${(row.disagreements || []).length}</td>
      <td>${esc(row.summary || "")}</td></tr>`).join("");
  if (!rows) return jobRunning() ? stageRunning("评审整合") : stageEmpty("没有评审记录", "这次运行的评审文件为空；重新跑一次入口 1。", runNewIdeaBtn());
  const verdict = reviews.verdict;
  const verdictText = typeof verdict === "string"
    ? verdict
    : (verdict && (verdict.reason || (verdict.base_draft ? `基线 ${verdict.base_draft}，加权 ${verdict.weighted}` : ""))) || "按评分排序后选基线";
  const detail = Object.entries(reviews.drafts || {}).map(([group, row]) => `
    <div class="card"><h4>${icon("check")}${esc(group)} 评分明细</h4>
      <table class="grid"><thead><tr><th>维度</th><th>评审人</th><th>权重</th><th>得分</th><th>理由</th></tr></thead><tbody>
      ${(row.criteria || []).map((c) => `<tr><td>${esc(c.label || c.key)}</td><td>${esc(c.reviewer || "")}</td>
        <td>${c.weight != null ? c.weight : "—"}</td><td>${c.score != null ? c.score : "—"}</td><td>${esc(c.reason || "")}</td></tr>`).join("")}
      </tbody></table></div>`).join("");
  return `<div class="page">${pageHero("评审整合", verdictText)}
    <div class="card"><table class="grid"><thead><tr><th>组</th><th>加权分</th><th>分歧</th><th>结论</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${detail}
  </div>`;
}

function pageSpec() {
  const spec = currentSpecOf();
  if (!spec) return jobRunning() ? stageRunning("设计规格") : stageEmpty("还没有设计规格", "先跑需求分析拿到规格，或从入口 2 导入一份已审定的规格。", runNewIdeaBtn() + runNewSpecBtn());
  const escalation = escalationOf();
  const affectedReqs = (escalation && escalation.affected && Array.isArray(escalation.affected.requirements))
    ? escalation.affected.requirements : [];
  const modules = spec.modules || [];
  const rows = modules.map((m) => `
    <tr><td class="mono">${esc(m.id)}</td><td>${esc(m.name)}</td>
      <td>${(m.interfaces || []).length}</td><td>${esc(m.estimate_days)} 天</td>
      <td class="mono">${esc((m.write_paths || []).join(" ")) || "—"}</td>
      <td>${esc((m.acceptance_items || [])[0] || "")}</td></tr>`).join("");
  const runId = (S.jobResult && S.jobResult.run_id) || (S.runDetail && S.runDetail.id);
  const prdCard = runId ? `<div class="card prd-card">
      <h4>${icon("prd")}需求文档 PRD</h4>
      <p>与规格同源：讨论结束后由同一个 board 渲染。</p>
      <div class="row-actions">
        <button class="btn primary" data-file-url="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=prd">预览 PRD</button>
        <a class="btn ghost" href="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=prd" download>下载 Markdown</a>
      </div></div>` : "";
  const specVersions = ((getResult() || {}).history || {}).spec || [];
  const versionsText = specVersions.length > 1 ? ` · 版本 ${specVersions.map((v) => `v${v}`).join(" → ")}` : "";
  const exports = runId ? `<div class="row-actions">
      <a class="btn ghost" href="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=spec-md" download>导出规格 Markdown</a>
      <a class="btn ghost" href="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=spec-input" download>导出 JSON</a>
    </div>` : "";
  return `<div class="page">
    ${pageHero("设计规格", `${spec.id || ""} v${spec.version || ""} · ${modules.length} 个模块 · ${esc(spec.status || "")}${versionsText}`, exports)}
    ${prdCard}
    ${escalation ? `<div class="card prd-card"><h4>${icon("alert")}待人工决策 · ${esc(escalation.id)}（${esc(escalation.type || "")}）</h4>
      <p>${esc(escalation.question || "")}</p>
      ${Array.isArray(escalation.background) && escalation.background.length ? `<ul class="claim-list">${escalation.background.map((b) => `<li><span>${esc(b)}</span></li>`).join("")}</ul>` : ""}
      <div class="row-actions">${(escalation.options || []).map((row) => `<button class="btn ${row.key === escalation.recommended ? "primary" : "ghost"}" data-answer="${esc(row.key)}">${esc(row.key)} · ${esc(row.label || row.text || "")}</button>`).join("")}
      ${affectedReqs.map((rid) => `<button class="btn primary" data-edit-item="${esc(rid)}">自定义修订需求 ${esc(rid)}</button>`).join("")}</div>
      ${escalation.type && escalation.type !== "SCHEDULE_CONFLICT" ? `<p class="muted">提示：当前为范围/价值冲突（${esc(escalation.type)}），后端要求人工修订需求条目后重审，请直接点上方「自定义修订需求」按钮自由修改。</p>` : ""}</div>` : ""}
    <div class="card"><table class="grid"><thead><tr><th>模块</th><th>名称</th><th>接口</th><th>估时</th><th>写路径</th><th>验收</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${(spec.decisions || []).length ? `<div class="card"><h4>${icon("layers")}关键决策<span class="count">${spec.decisions.length}</span></h4>
      <ul class="claim-list">${spec.decisions.slice(0, 8).map((d) => `<li><span class="mono">${esc(d.id || "")}</span><span>${esc(d.choice || d.scope || "")}</span></li>`).join("")}</ul></div>` : ""}
    ${(spec.open_items || []).length ? `<div class="card"><h4>${icon("alert")}未决项<span class="count">${spec.open_items.length}</span></h4>
      <ul class="claim-list">${spec.open_items.map((o) => `<li><span class="mono">${esc(o.id || "")}</span><span>${esc(o.question || "")}</span>${o.blocking ? `<span class="pill failed">阻断</span>` : ""}</li>`).join("")}</ul></div>` : ""}
  </div>`;
}

function pagePlan() {
  const p = viewState() || {};
  const rows = tasks().map((t) => `
    <tr class="clickable" data-task-row="${esc(t.task_id)}">
      <td class="mono">${esc(t.task_id)}</td><td>${esc(t.name)}</td>
      <td>${badge(t.status)}</td><td>${esc(t.kind || "code")}</td>
      <td class="mono">${esc((t.depends_on || []).join(", ") || "—")}</td>
      <td>${t.estimate_days != null ? esc(t.estimate_days) + " 天" : "—"}</td>
      <td>${(t.acceptance_items || []).length} 项</td></tr>`).join("");
  const review = p.plan_review;
  const issues = review && Array.isArray(review.issues) ? review.issues : [];
  const issueRows = issues.map((i) => `<li><span class="mono">${esc(i.code)}</span> ${esc(i.task_id || "")} ${esc(i.message || "")}</li>`).join("");
  return `<div class="page">
    ${pageHero("任务计划", p.plan_id
      ? `${p.plan_id} v${p.plan_version || ""} · ${tasks().length} 个任务`
      : "还没有计划：先导入规格或提交需求", "")}
    <div class="card"><table class="grid"><thead><tr><th>ID</th><th>任务</th><th>状态</th><th>kind</th><th>依赖</th><th>估时</th><th>验收</th></tr></thead><tbody>${rows || "<tr><td colspan=7 class=muted>没有任务</td></tr>"}</tbody></table></div>
    ${issues.length ? `<div class="card"><h4>${icon("alert")}计划评审问题</h4><ul class="claim-list">${issueRows}</ul></div>` : ""}
  </div>`;
}

function fileRows(files) {
  return files.map((row) => `
    <div class="file-row">
      <span class="file-icon">${icon("code")}</span>
      <div class="file-main"><b>${esc(row.path)}</b><span>${row.size} 字节</span></div>
      <div class="row-actions">
        <button class="btn ghost small" data-file="${esc(row.path)}">查看</button>
        <a class="btn ghost small" href="/api/file?path=${encodeURIComponent(row.path)}" target="_blank" rel="noopener">打开</a>
      </div>
    </div>`).join("");
}

function pageExecution() {
  const rows = tasks().map((t) => {
    const ev = (t.evidence || [])[0];
    const kind = ev ? (ev.command || "").startsWith("codegen") ? "已生成" : (ev.command === "manual" ? "人工" : "命令") : "无";
    const codePath = ev && ev.stdout_tail ? (ev.stdout_tail.match(/^CODEGEN\s+(\S+)/) || [])[1] : "";
    const ops = [];
    if (t.status === "running") ops.push(`<button class="btn ghost small" data-task-op="pause" data-task-id="${esc(t.task_id)}">暂停</button>`);
    if (t.status === "failed") ops.push(`<button class="btn ghost small" data-task-op="retry" data-task-id="${esc(t.task_id)}">重试</button>`);
    const instanceDone = ["completed", "blocked", "aborted"].includes((viewState() || {}).status);
    if (["done", "failed", "blocked", "skipped"].includes(t.status)) {
      ops.push(`<button class="btn ghost small${instanceDone ? " is-disabled" : ""}" data-reopen="${esc(t.task_id)}"
        title="${instanceDone ? "实例已交付，返工请重新发起运行" : "回到 pending 重新执行"}">重新打开</button>`);
    }
    return `<div class="exec-row">
      <span class="pill ${t.status === "done" ? "ok" : t.status === "failed" ? "bad" : ""}">${esc(t.status)}</span>
      <div class="exec-main"><b>${esc(t.task_id)} ${esc(t.name)}</b>
        <span>${esc(kind)} · ${ev && ev.exit_code != null ? "exit " + ev.exit_code : "—"} · ${ev && ev.duration_ms != null ? ev.duration_ms + " ms" : ""}</span></div>
      ${codePath ? `<button class="btn ghost small" data-file="${esc(codePath)}">查看代码</button>` : ""}
      ${ops.join("")}
    </div>`;
  }).join("");
  if (!S.workspace && !S.workspaceLoaded) loadWorkspace();
  const files = (S.workspace && S.workspace.files) || [];
  return `<div class="page">
    ${pageHero("执行", `${tasks().filter((t) => t.status === "done").length}/${tasks().length} 完成`, "")}
    <div class="card"><h4>${icon("play")}任务</h4><div class="exec-list">${rows || "<p class=muted>还没有任务</p>"}</div></div>
    <div class="card"><h4>${icon("code")}产物文件 <span class="count">${files.length}</span></h4>
      ${files.length ? `<div class="file-list">${fileRows(files)}</div>` : `<p class="muted">还没有产物。代码任务完成后这里会出现生成的文件。</p>`}
    </div>
    <div class="card"><h4>${icon("clock")}最近事件</h4>
      <ul class="claim-list">${(S.mode === "replay" && S.replay ? S.events.filter((e) => e.seq <= S.replay.seq) : S.events).slice(-10).reverse().map((e) => `<li><span class="mono">#${e.seq}</span><span>${esc(e.action)} · ${esc(e.detail || "")}</span></li>`).join("") || '<li class="muted">还没有事件</li>'}</ul>
    </div>
  </div>`;
}

function pageDelivery() {
  const dlv = delivery();
  if (!dlv) return stageEmpty("还没有交付记录", "计划批准、全部任务终态后才会生成交付清单。", "");
  const rows = (dlv.items || []).map((item) => {
    const task = taskById(item.task_id);
    const ev = (task && task.evidence) || [];
    return `<tr class="clickable" data-task-row="${esc(item.task_id)}">
      <td class="mono">${esc(item.task_id)}</td><td>${esc(task ? task.name : "")}</td>
      <td>${acceptanceBadge(item.acceptance || acceptanceOf(item, task))}${item.note ? `<div class="muted note">${esc(item.note)}</div>` : ""}</td>
      <td class="mono">${esc((item.artifact_ids || []).join(", "))}</td>
      <td>${ev.length ? `1 条证据` : "—"}</td></tr>`;
  }).join("");
  const summary = S.summary && S.summary.duration ? `
    <div class="card"><h4>${icon("clock")}运行总结</h4>
      <div class="kv-grid"><div><b>${S.summary.duration.seconds}</b><span>秒</span></div>
        <div><b>${(S.summary.gate_waits || []).length}</b><span>次人工门</span></div></div></div>` : "";
  return `<div class="page">${pageHero("交付", `${dlv.delivery_id} · ${dlv.status}`, "")}
    <div class="card"><table class="grid"><thead><tr><th>任务</th><th>名称</th><th>结论</th><th>产物</th><th>证据</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${summary}</div>`;
}

/* 空 / 加载 / 错误三态 */
function renderOverlay() {
  const overlay = $("#overlay");
  const hasRun = !!(S.progress && S.progress.total);
  const job = S.job || null;
  const jobRunning = !!(job && ["running", "queued", "pending", "starting"].includes(job.state));
  let show = false, title = "", text = "", retry = false;
  if (S.errors.progress && !S.progress) {
    show = true;
    title = "编排器不可用";
    text = `${S.errors.progress.message}。请确认编排器已启动（python modules/orchestrator/python/agent.py serve）。`;
    retry = true;
  } else if (job && job.state === "error") {
    show = true;
    title = "需求分析失败";
    text = `${(job.error && job.error.message) || "需求模块报错"}。可以点重试重新跑；也可以取消勾选「走真实模型」用离线模板。`;
    retry = true;
  } else if (jobRunning || (job && job.state === "done" && !hasRun)) {
    /* 需求分析进行中/刚完成待提交：空态会盖住进度，别显示 */
    show = false;
  } else if (!hasRun && S.mode === "live") {
    show = true;
    title = "从一句话或规格开始";
    text = "还没有运行实例：点「新建运行」写需求，或粘贴一份已审定的规格。";
    retry = true;
  }
  overlay.hidden = !show;
  if (show) {
    $("#overlayTitle").textContent = title;
    $("#overlayText").textContent = text;
    $("#overlayRetry").hidden = !retry;
    $("#overlayNewRun").hidden = !(retry && !hasRun);
  }
}

/* ---------- 文件预览 / 工作区 ---------- */
const FILE_VIEW = { path: "", content: "" };
async function openFile(path) {
  $("#fileModal").hidden = false;
  $("#fileTitle").textContent = path;
  $("#fileMeta").textContent = "加载中…";
  $("#fileBody").textContent = "";
  try {
    const data = await getJson(`/api/file?path=${encodeURIComponent(path)}`);
    FILE_VIEW.path = data.path;
    FILE_VIEW.content = data.content;
    $("#fileMeta").textContent = `${data.size} 字节 · UTF-8`;
    $("#fileBody").textContent = data.content;
  } catch (error) {
    $("#fileMeta").textContent = "";
    $("#fileBody").textContent = `读取失败：${error.message}`;
  }
}
function downloadFileView() {
  if (!FILE_VIEW.path) return;
  const name = FILE_VIEW.path.split("/").pop() || "file.txt";
  const blob = new Blob([FILE_VIEW.content], { type: "text/plain;charset=utf-8" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = name;
  document.body.appendChild(link);
  link.click();
  setTimeout(() => { URL.revokeObjectURL(link.href); link.remove(); }, 0);
}
async function loadWorkspace() {
  S.workspaceLoaded = true;
  try {
    S.workspace = await getJson("/api/workspace");
  } catch (error) {
    S.workspace = null;
  }
  render();
}
function closeFileView() { $("#fileModal").hidden = true; }

async function openUrl(url) {
  $("#fileModal").hidden = false;
  $("#fileTitle").textContent = "预览";
  $("#fileMeta").textContent = "加载中…";
  $("#fileBody").textContent = "";
  try {
    const response = await fetch(url, { headers: { Accept: "text/markdown, text/plain, */*" } });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const text = await response.text();
    FILE_VIEW.path = (url.split("artifact=")[1] || "preview").split("&")[0] + ".md";
    FILE_VIEW.content = text;
    $("#fileMeta").textContent = `${text.length} 字符`;
    $("#fileBody").textContent = text;
  } catch (error) {
    $("#fileBody").textContent = `读取失败：${error.message}`;
  }
}

/* ---------- 依赖图 ---------- */

const NODE_W = 152, NODE_H = 64, GAP_X = 96, GAP_Y = 22, PAD = 24;

function renderGraph() {
  const host = $("#view-graph");
  if (!graphEdges().length && !graphTasks().length) { host.innerHTML = ""; return; }
  const L = graphLayers();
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
  const matches = (task) => (!S.statusFilter || task.status === S.statusFilter)
    && (!S.onlyCritical || crit.nodes.has(task.task_id));
  const shown = graphTasks().filter(matches).length;
  const filtered = !!S.statusFilter;
  const testCount = tasks().filter(isTestTask).length;
  const reviewCount = tasks().filter(isReviewTask).length;
  const parts = [];
  /* 层头 */
  L.forEach((layer, li) => {
    parts.push(`<text x="${PAD + li * (NODE_W + GAP_X)}" y="${PAD - 8}" font-size="11" fill="#6B7280">第 ${li + 1} 层 · 并行 ${layer.length}</text>`);
    if (li) {
      const x = PAD + li * (NODE_W + GAP_X) - GAP_X / 2;
      parts.push(`<line x1="${x}" y1="${PAD - 4}" x2="${x}" y2="${height - 16}" stroke="#EDF0F4" stroke-dasharray="3 6" />`);
    }
  });

  /* 边（评审节点的边已折叠，不出现在图里） */
  graphEdges().forEach((edge, index) => {
    const from = pos.get(edge.from);
    const to = pos.get(edge.to);
    if (!from || !to) return;
    const style = EDGE_STYLE[edge.type] || EDGE_STYLE.force;
    const x1 = from.x + NODE_W, y1 = from.y + NODE_H / 2;
    const x2 = to.x, y2 = to.y + NODE_H / 2;
    const mx = (x1 + x2) / 2;
    const onCrit = crit.edges.has(`${edge.from}->${edge.to}`);
    const fromTask = taskById(edge.from) || {};
    const toTask = taskById(edge.to) || {};
    const dim = !matches(fromTask) || !matches(toTask);
    const targetStatus = (taskById(edge.to) || {}).status;
    const bad = targetStatus === "failed" || targetStatus === "blocked";
    const color = bad ? "#D64545" : (onCrit && !compact ? "#2F6FED" : style.color);
    parts.push(`<path class="edge${dim ? " edge-dim" : ""}" data-edge="${index}" d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}"
      fill="none" stroke="${color}" stroke-width="${onCrit && !compact ? 2.4 : 1.6}"
      stroke-dasharray="${style.dash}" ${editing && editing.mode === "del" ? 'style="cursor:pointer"' : ""} />`);
    if (!compact) {
      parts.push(`<circle cx="${x2}" cy="${y2}" r="2.5" fill="${color}" />`);
    }
  });

  /* 节点（评审任务折叠成测试节点上的徽章） */
  graphTasks().forEach((task) => {
    const at = pos.get(task.task_id);
    if (!at) return;
    const meta = STATUS[task.status] || STATUS.pending;
    const selected = S.selected && S.selected.id === task.task_id;
    const isCrit = crit.nodes.has(task.task_id);
    const role = task.suggested_role || "ai";
    const kind = task.kind || "code";
    const coarse = typeof task.estimate_days === "number" && task.estimate_days > 3;
    const evidenceState = acceptanceOf(null, task);
    const kindTag = kind !== "code" ? ` · ${esc(kind)}` : "";
    const dim = !matches(task);
    const test = testsFor(task.task_id)[0] || null;
    const review = test ? (reviewsFor(test.task_id)[0] || null) : null;
    const badgeOf = (item, prefix) => {
      if (!item) return null;
      const meta = STATUS[item.status] || STATUS.pending;
      const mark = item.status === "done" ? "✓" : (item.status === "failed" ? "✕"
        : (item.status === "running" ? "中" : "待"));
      return { task: item, meta, text: `${prefix}${mark}` };
    };
    const badges = [badgeOf(test, "测试"), badgeOf(review, "评审")].filter(Boolean);
    parts.push(`<g class="node-card${dim ? " node-dim" : ""}" data-task="${esc(task.task_id)}" data-selected="${selected}"
        transform="translate(${at.x},${at.y})">
      <title>${esc(task.task_id)} ${esc(task.name)}
kind：${esc(kind)}　状态：${esc((STATUS[task.status] || {}).text || task.status)}
来源：${esc((task.requirement_refs || []).join(" / ") || "未提供")} · ${esc((task.design_refs || []).join(" / ") || "未提供")}
验收：${esc((task.acceptance_items || []).join("；") || "未提供")}</title>
      <rect class="node-body" width="${NODE_W}" height="${NODE_H}" rx="8" fill="#fff"
            stroke="${isCrit && !compact ? "#2F6FED" : "#E3E6EB"}" stroke-width="${isCrit && !compact ? 2 : 1.4}" />
      <rect width="4" height="${NODE_H}" rx="2" fill="${meta.color}" />
      <text x="12" y="20" font-size="12.5" font-weight="600" fill="#1B1F27">${esc(task.name || task.task_id).slice(0, 14)}</text>
      ${compact ? "" : `<text x="12" y="38" font-size="11.5" fill="#6B7280">${esc((task.design_refs || [])[0] || "M-未提供")} · ${task.estimate_days != null ? esc(task.estimate_days) + " 天" : "估时未提供"}${kindTag}</text>`}
      <g transform="translate(12,${compact ? 30 : 44})">
        <rect width="${NODE_W - 24}" height="14" rx="3" fill="${meta.color}" opacity="0.12" />
        <text x="5" y="11" font-size="10.5" fill="${meta.color}">${esc(meta.text)}${badges.length ? "" : ` · ${esc(role)}${coarse && !compact ? " · 粒度偏粗" : ""}${task.artifact_ids && task.artifact_ids.length ? " · ART" : ""}`}</text>
      </g>
      ${task.evidence && task.evidence.length ? `<circle cx="${NODE_W - 12}" cy="12" r="4" fill="${evidenceState === "failed" ? "#D64545" : (evidenceState === "passed" ? "#1F9D63" : "#9AA4B2")}" />` : ""}
      ${badges.map((badge, index) => `<g class="task-badge" data-badge-task="${esc(badge.task.task_id)}" style="cursor:pointer">
        <rect x="${NODE_W - 50 - (badges.length - 1 - index) * 48}" y="${NODE_H - 17}" width="44" height="12" rx="3" fill="${badge.meta.color}" opacity="0.16" />
        <text x="${NODE_W - 46 - (badges.length - 1 - index) * 48}" y="${NODE_H - 8}" font-size="9.5" fill="${badge.meta.color}">${badge.text}</text>
        <title>${esc(badge.task.task_id)} ${esc(badge.task.name)} · ${esc(badge.meta.text)}</title>
      </g>`).join("")}
    </g>`);
  });

  const svgW = Math.round(width * zoom);
  const svgH = Math.round(height * zoom);
  host.innerHTML = `
    <div class="graph-shell">
      <div class="graph-toolbar">
        <span class="title">依赖图 · 按层并排</span>
        ${S.mode === "replay" ? '<span class="edit-hint">回放只读</span>' : ""}
        ${editing ? `<span class="edit-hint">${editing.mode === "add" ? `加边：先点起点，再点终点（类型 ${editing.type}）` : (editing.mode === "del" ? "删边：点击要删除的连线" : `改类型：点击连线，改为 ${editing.type}`)}</span>` : ""}
        ${editing ? `<button class="tool ${editing.mode === "add" ? "on" : ""}" data-editmode="add">加边</button>
          <button class="tool ${editing.mode === "del" ? "on" : ""}" data-editmode="del">删边</button>
          <button class="tool ${editing.mode === "type" ? "on" : ""}" data-editmode="type">改类型</button>
          <select class="tool" id="edgeType" aria-label="边类型">
            ${["force", "data", "resource"].map((t) => `<option value="${t}" ${editing.type === t ? "selected" : ""}>${EDGE_STYLE[t].label}</option>`).join("")}
          </select>` : ""}
        <span class="grow"></span>
        <button class="tool" id="toolEdit" ${S.mode === "replay" ? "disabled" : ""}>${editing ? "退出编辑" : "编辑"}</button>
        <button class="tool ${S.onlyCritical ? "on" : ""}" id="toolCrit">仅关键路径</button>
        <select class="tool" id="filterStatus" aria-label="按状态过滤">
          <option value="">全部状态</option>
          ${Object.entries(STATUS).map(([k, v]) => `<option value="${k}" ${S.statusFilter === k ? "selected" : ""}>${v.text}</option>`).join("")}
        </select>
        <span class="tool-count">显示 ${shown}/${graphTasks().length} · 测试 ${testCount}${reviewCount ? ` · 评审 ${reviewCount} 折叠` : ""}</span>
        ${filtered ? `<button class="tool on" data-clear-filter="1">只看 ${esc((STATUS[S.statusFilter] || {}).text || S.statusFilter)} · 清除</button>` : ""}
        <button class="tool" id="zoomOut">−</button>
        <button class="tool" id="zoomReset">${Math.round(zoom * 100)}%</button>
        <button class="tool" id="zoomIn">+</button>
      </div>
      ${!graphEdges().length && graphTasks().length > 1 ? `<div class="graph-hint">计划里没有任务间依赖，所有任务都在同一层。需要先后关系请在「编辑」里加边，或退回计划重新拆分。</div>` : ""}
      <div class="graph-canvas" data-editing="${editing ? "true" : "false"}">
        <svg width="${svgW}" height="${svgH}" viewBox="0 0 ${width} ${height}">${parts.join("")}</svg>
        ${shown === 0 ? `<div class="graph-empty">没有匹配的任务：调整状态筛选或「仅关键路径」开关即可恢复</div>` : ""}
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
  $$("#view-graph .task-badge").forEach((badge) => {
    badge.addEventListener("click", (ev) => {
      ev.stopPropagation();
      selectTask(badge.dataset.badgeTask);
    });
  });
  $$("#view-graph .edge").forEach((path) => {
    path.addEventListener("click", (ev) => {
      if (!S.editing) return;
      ev.stopPropagation();
      const edge = sourceEdges()[Number(path.dataset.edge)];
      if (!edge) return;
      if (S.editing.mode === "del") askDeleteEdge(edge);
      else if (S.editing.mode === "type") askChangeEdgeType(edge);
    });
  });
  $("#toolEdit").addEventListener("click", toggleEditMode);
  $$("#view-graph [data-editmode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      S.editing = { ...S.editing, mode: btn.dataset.editmode, from: null };
      render();
    });
  });
  const typeSel = $("#edgeType");
  if (typeSel) typeSel.addEventListener("change", (ev) => {
    S.editing = { ...S.editing, type: ev.target.value, from: null };
    render();
  });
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
  const clearFilter = $("#view-graph [data-clear-filter]");
  if (clearFilter) clearFilter.addEventListener("click", () => { S.statusFilter = ""; render(); });
}

/* ---------- 看板 ----------
   前五个阶段（需求侧）承载作业 1 的三块：讨论/主张/异议/共识 + 快照 + 规格；
   后四个阶段（编排侧）承载作业 2/3：计划、证据、交付。 */
function renderBoard() {
  const host = $("#view-board");
  const stage = S.stage || "discussion";
  const idx = STAGE_INDEX[stage];
  const blocks = [boardKpis()];
  const gate = (viewState() || {}).waiting_on;
  if (gate && gate.gate_type === "plan_approval") blocks.push(planApprovalBlock());
  if (idx <= STAGE_INDEX.spec) {
    if (idx <= STAGE_INDEX.review) blocks.push(discussionBlock());
    blocks.push(roleClaimsBlock(), stanceMatrixBlock(), objectionBlock(), questionBlock());
    if (idx >= STAGE_INDEX.snapshot) blocks.push(snapshotBlock());
    if (idx >= STAGE_INDEX.draft && idx <= STAGE_INDEX.review) blocks.push(draftsBlock());
    if (idx >= STAGE_INDEX.spec) blocks.push(specBlock());
  } else {
    if (idx >= STAGE_INDEX.delivery) blocks.push(deliveryBlock(), summaryBlock());
    blocks.push(planBlock());
    if (idx >= STAGE_INDEX.execution) blocks.push(evidenceBlock());
  }
  host.innerHTML = `<div class="board">${blocks.join("")}</div>`;
  bindBoard();
}

/* 终态总结卡（文档 6.3 / 4.10 第 5 条）：coverage 可能是对象，也可能是 "not_applicable" 字符串 */
function summaryBlock() {
  const p = viewState() || {};
  if (S.summaryState === "pending") {
    return `<section class="section"><header><h3>运行总结</h3></header>
      <div class="body"><p class="insp-empty">运行尚未进入终态（409 NOT_TERMINAL），总结要等全部任务结束或交付确认后生成。</p></div></section>`;
  }
  const s = S.summary;
  if (!s) {
    return `<section class="section"><header><h3>运行总结</h3></header>
      <div class="body"><p class="insp-empty">未提供：GET /api/summary 未返回${S.summaryState === "error" ? "（接口报错，见顶栏健康状态）" : ""}。</p></div></section>`;
  }
  const cov = s.coverage;
  let coverageText;
  if (cov === "not_applicable" || cov == null) {
    coverageText = `<span class="badge unverified">not_applicable（没有绑定需求）</span>`;
  } else if (typeof cov === "object") {
    coverageText = `需求 ${esc(cov.requirements ?? "—")} · 有模块 ${esc(cov.with_module ?? "—")} · 有验收 ${esc(cov.with_acceptance ?? "—")} · 有证据 ${esc(cov.with_evidence ?? "—")}`;
  } else {
    coverageText = esc(String(cov));
  }
  const rework = s.rework || {};
  const duration = s.duration || {};
  const gateWaits = Array.isArray(s.gate_waits) ? s.gate_waits : [];
  const failures = Array.isArray(s.failures) ? s.failures : [];
  const openItems = Array.isArray(s.open_items) ? s.open_items : [];
  return `<section class="section"><header><h3>运行总结</h3><span class="grow"></span>
      <span class="badge ${s.status === "completed" ? "passed" : "blocked"}">${esc(s.status || "—")}</span>
      <span class="muted mono">${fmtDur(duration.seconds)}</span></header>
    <div class="body">
      <div class="board-cards" style="grid-template-columns:repeat(3,minmax(0,1fr))">
        ${kpi("周期", fmtDur(duration.seconds), `${fmtClock(duration.start)} → ${fmtClock(duration.end)}`)}
        ${kpi("返工", `${rework.returns ?? 0} 退回 / ${rework.retries ?? 0} 重试`, `变更 ${rework.changes ?? 0} 次`)}
        ${kpi("门禁等待", `${gateWaits.length} 次`, gateWaits.length ? `最长 ${fmtDur(Math.max(...gateWaits.map((g) => g.seconds || 0)))}` : "无")}
      </div>
      <div class="sect" style="margin-top:16px"><div class="st">覆盖</div><p style="margin:4px 0 0">${coverageText}</p></div>
      <div class="sect" style="margin-top:12px"><div class="st">失败</div>
        ${failures.length ? `<table class="grid"><thead><tr><th>任务</th><th>code</th><th>说明</th></tr></thead><tbody>
          ${failures.map((f) => `<tr><td class="mono">${esc(f.task_id)}</td><td class="mono">${esc(f.code || "—")}</td><td>${esc(f.detail || "")}</td></tr>`).join("")}
        </tbody></table>` : `<p class="insp-empty">无失败记录</p>`}</div>
      <div class="sect" style="margin-top:12px"><div class="st">未决项</div>
        ${openItems.length ? `<ul class="insp-list">${openItems.map((o) => `<li><span class="mono">${esc(o.id || "—")}</span>
          ${esc(o.question || textOf(o))}${o.blocking ? ' <span class="badge failed">blocking</span>' : ""}</li>`).join("")}</ul>`
          : `<p class="insp-empty">无未决项</p>`}</div>
    </div></section>`;
}

function boardKpis() {
  const p = viewState() || {};
  const gates = gateSummary();
  const warn = gates.filter((g) => g.state === "warn").length;
  const unknown = gates.filter((g) => g.state === "unknown").length;
  const total = p.total || 0;
  const done = p.done || 0;
  const waiting = p.waiting_on ? 1 : 0;
  const interventions = (S.events || []).filter((e) => e.action === "human_gate_exited").length;
  const coverage = S.summary && S.summary.coverage;
  const coverageText = (coverage && typeof coverage === "object")
    ? ` · 覆盖 ${coverage.with_evidence ?? "—"}/${coverage.requirements ?? "—"}`
    : (coverage === "not_applicable" ? " · 覆盖 not_applicable" : "");
  return `<div class="board-cards">
    ${kpi("进度", `${done}/${total}`, total ? `${p.percent != null ? p.percent + "%" : "—"} · 失败 ${p.failed || 0} · 阻塞 ${p.blocked || 0}` : "未提供")}
    ${kpi("人工介入", `${interventions}`, p.waiting_on ? `等待 ${GATE_LABEL[p.waiting_on.gate_type] || p.waiting_on.gate_type}：${esc(p.waiting_on.object_id)}` : (interventions ? "已处理" : "无人工门"), waiting ? "warn" : "")}
    ${kpi("成本", "未提供", "token / 调用数需要 /api/metrics（P3）", "")}
    ${kpi("质量门禁", warn ? `${warn} 项待处理` : "全部通过", `${gates.map((g) => g.label + (g.state === "ok" ? "✓" : g.state === "warn" ? "△" : "?")).join(" · ")}${unknown ? " · 未提供 " + unknown : ""}${coverageText}`, warn ? "warn" : "")}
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

/* 作业 1：共识 / 分歧矩阵 —— 直接消费 consensus_matrix（契约：前端不要自己算第二套矩阵）
   形状：{options:[{id,key,name}], roles:[{id,name}],
          cells:[{role,role_name,option,option_key,stance,reason,condition}], support:[...]} */
function consensusMatrix() {
  const r = getResult() || {};
  const disc = discussion() || {};
  return r.consensus_matrix
    || (S.runDetail && S.runDetail.consensus_matrix)
    || disc.consensus_matrix
    || null;
}

function stanceMatrixBlock() {
  const matrix = consensusMatrix();
  if (!matrix || !Array.isArray(matrix.cells) || !matrix.cells.length) {
    return `<section class="section"><header><h3>共识 / 分歧矩阵</h3></header>
      <div class="body"><p class="insp-empty">未提供：该运行没有 consensus_matrix（讨论矩阵只在启用讨论的运行里生成，proposal 流程与 /api/run 历史运行才有）。</p></div></section>`;
  }
  const options = Array.isArray(matrix.options) ? matrix.options : [];
  const roles = Array.isArray(matrix.roles) && matrix.roles.length
    ? matrix.roles
    : [...new Set(matrix.cells.map((c) => c.role))].map((id) => ({ id, name: id }));
  const cellOf = (roleId, optionId) => matrix.cells.find((c) => c.role === roleId && c.option === optionId) || null;
  const labelOf = (option) => option.name || option.key || option.id;
  const rows = roles.map((role) => `<tr>
      <td>${esc(role.name || role.id)}</td>
      ${options.map((option) => {
        const cell = cellOf(role.id, option.id);
        if (!cell) return `<td><span class="badge unverified">无记录</span></td>`;
        const stance = cell.stance || "unreviewed";
        const tip = [cell.reason, cell.condition ? `条件：${cell.condition}` : ""].filter(Boolean).join("；");
        return `<td title="${esc(tip)}">
          <span class="badge ${STANCE_CLASS[stance] || "unverified"}">${esc(STANCE_LABEL[stance] || stance)}</span>
          ${cell.condition ? `<div class="muted" style="font-size:11px">条件：${esc(cell.condition).slice(0, 24)}</div>` : ""}
          ${cell.reason ? `<div class="muted" style="font-size:11px">${esc(cell.reason).slice(0, 28)}</div>` : ""}
        </td>`;
      }).join("")}
    </tr>`).join("");
  const support = Array.isArray(matrix.support) ? matrix.support : [];
  const supportRows = support.map((row) => {
    const option = options.find((o) => (o.id || o.key) === (row.option || row.id)) || {};
    const counts = ["agree", "conditional", "oppose", "unreviewed"]
      .filter((k) => row[k] != null)
      .map((k) => `${STANCE_LABEL[k]} ${row[k]}`).join(" · ");
    const ratio = row.ratio != null ? `${Math.round(Number(row.ratio) * 100)}%` : (row.support != null ? `${Math.round(Number(row.support) * 100)}%` : "");
    return `<tr><td>${esc(labelOf(option))}</td><td class="mono">${esc(ratio || "—")}</td><td class="muted">${esc(counts || "—")}</td></tr>`;
  }).join("");
  const consensus = (discussion() || {}).consensus || null;
  return `<section class="section"><header><h3>共识 / 分歧矩阵</h3><span class="grow"></span>
      ${consensus ? `<span class="badge ${CONSENSUS_CLASS[consensus.state] || "unverified"}"
        title="${esc(consensus.reason || "")}">${esc(consensus.label || consensus.state)}</span>` : ""}
      <span class="muted">${roles.length} 个角色 × ${options.length} 个方案 · 四态</span></header>
    <div class="body flush">
      <table class="grid">
        <thead><tr><th>角色</th>${options.map((o) => `<th>${esc(labelOf(o))}</th>`).join("")}</tr></thead>
        <tbody>${rows}</tbody></table>
      ${supportRows ? `<table class="grid" style="margin-top:12px"><thead><tr><th>方案支持度</th><th>比例</th><th>立场分布</th></tr></thead><tbody>${supportRows}</tbody></table>` : ""}
    </div></section>`;
}

/* 作业 1：异议与未决 */
function objectionBlock() {
  const disc = discussion();
  const result = getResult() || {};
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
  const question = (getResult() && getResult().question) || null;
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
  const drafts = (getResult() && Array.isArray(getResult().drafts)) ? getResult().drafts : [];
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
  const items = (getResult() && getResult().snapshot && getResult().snapshot.items) || [];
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
  const snapshotMeta = (getResult() && getResult().snapshot) || null;
  return `<section class="section"><header><h3>需求快照</h3><span class="grow"></span>
      <span class="muted">${snapshotMeta ? `v${esc(snapshotMeta.version)} · ${esc(items.length)} 条` : "未提供"}</span></header>
    <div class="body${items.length ? " flush" : ""}">${body}</div></section>`;
}

/* 作业 1/2：设计规格与审查 */
function specBlock() {
  const spec = (getResult() && getResult().spec) || null;
  if (!spec) {
    return `<section class="section"><header><h3>设计规格与审查</h3></header>
      <div class="body"><p class="insp-empty">未提供：/api/job 尚无 spec。</p></div></section>`;
  }
  const modules = Array.isArray(spec.modules) ? spec.modules : [];
  const audits = Array.isArray((getResult() || {}).audits) ? getResult().audits : [];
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
        <td class="mono">${evidenceCommandText(e)}</td>
        <td class="mono">${evidenceKind(e) === "command"
          ? (Number(e.exit_code) === 0 ? `<span style="color:var(--green)">0</span>` : `<span style="color:var(--red)">${esc(e.exit_code)}</span>`)
          : '<span class="muted">—</span>'}</td>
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
        ? `<details class="inline"><summary>${evidence.length} 条证据</summary>${evidence.map((e) => `<div class="evidence"><div class="row1"><span class="badge ${evidenceRowState(e)}">${evidenceBadge(e)}</span><span class="cmd">${evidenceCommandText(e)}</span></div>${e.stdout_tail ? `<pre>${esc(e.stdout_tail)}</pre>` : ""}</div>`).join("")}</details>`
        : '<span class="badge unverified">无证据</span>'}</td>
    </tr>`;
  }).join("");
  const canConfirm = items.length > 0 && items.every((i) => ["passed", "failed", "unverified"].includes(i.acceptance || "unverified"));
  const isPending = p.status === "delivery_pending";
  const dlvStatus = dlv ? dlv.status : (p.status === "completed" ? "confirmed" : "未提供");
  const actions = S.mode === "replay" || !isPending
    ? `<span class="muted">${S.mode === "replay" ? "回放只读"
      : (dlv && dlv.status === "confirmed" ? "交付已确认"
      : (dlv && dlv.status === "rejected" ? "交付已退回" : "未进入交付确认"))}</span>`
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
  const pa = $("#btnPlanApprove");
  if (pa) pa.addEventListener("click", () => planOp("approve"));
  const prp = $("#btnPlanReturnPlan");
  if (prp) prp.addEventListener("click", () => planOp("plan"));
  const prs = $("#btnPlanReturnSpec");
  if (prs) prs.addEventListener("click", () => planOp("spec"));
}

/* 回答人工问题：A/B/C + 理由（POST /api/spec/answer） */
function submitAnswer() {
  const question = (getResult() && getResult().question) || null;
  if (!question) return;
  const picked = document.querySelector('input[name="qopt"]:checked');
  if (!picked) { toast("请选择一个选项（A/B/C）", "error"); return; }
  const reason = ($("#qReason") && $("#qReason").value.trim()) || "";
  if (!reason) { toast("理由必填", "error"); return; }
  const runId = (getResult() && (getResult().run_id || getResult().id)) || (S.job && S.job.id) || runIdFromUrl();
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
  const spec = (getResult() && getResult().spec) || null;
  const runId = (getResult() && (getResult().run_id || getResult().id)) || (S.job && S.job.id) || runIdFromUrl();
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
  const visibleEvents = (S.mode === "replay" && S.replay)
    ? S.events.filter((e) => e.seq <= S.replay.seq) : S.events;
  const recent = visibleEvents.slice(-5).reverse();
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
  const related = (S.mode === "replay" && S.replay ? S.events.filter((e) => e.seq <= S.replay.seq) : S.events)
    .filter((e) => ACTION_STAGE[e.action] === stageKey).slice(-8).reverse();
  const host = $("#inspector");
  const sourceNote = stage.src === "req"
    ? (S.job ? "数据来自 /api/job（需求模块）" : "本次从规格入口进入，需求分析未参与（无 /api/job）")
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
  const related = (S.mode === "replay" && S.replay ? S.events.filter((e) => e.seq <= S.replay.seq) : S.events)
    .filter((e) => e.object_id === task.task_id).slice(-6).reverse();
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
          ? `<span class="mono">${task.write_paths.map(esc).join("<br>")}</span>` : "—（该任务不写文件）"}</dd>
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
            <div class="row1"><span class="badge ${evidenceRowState(e)}">${evidenceBadge(e)}</span>
            <span class="cmd">${evidenceCommandText(e)}</span>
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
  $("#sbStorage").textContent = `存储 ${storage || "未启用"}`;
  const phaseLabel = p.phase ? ` · 阶段 ${p.phase}` : "";
  $("#sbPlan").textContent = `计划 ${p.plan_id || "未提供"}${p.plan_version != null ? " v" + p.plan_version : ""}${phaseLabel}`;
  /* 规格用 Progress.spec（编排器当前装配），缺失时才用需求模块的结果 */
  const liveSpec = p.spec || null;
  const specResult = (getResult() || {}).spec || null;
  const specId = (liveSpec && liveSpec.spec_id)
    || (specResult && (specResult.id || specResult.spec_id)) || p.spec_version;
  const specStatus = (liveSpec && liveSpec.status) || (specResult && specResult.status);
  $("#sbSpec").textContent = `规格 ${specId || "未提供"}`
    + `${liveSpec && liveSpec.version != null ? " v" + liveSpec.version : ""}`
    + `${specStatus ? " · " + specStatus : ""}`;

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
  const banner = $("#replayBanner");
  if (banner) {
    if (S.mode === "replay" && S.replay) {
      const max = S.events.length ? S.events[S.events.length - 1].seq : S.replay.seq;
      banner.hidden = false;
      banner.innerHTML = `${icon("clock")}<span>正在回放 <b>seq ${S.replay.seq} / ${max}</b> 的历史状态：页面只展示当时的数据，不能操作。</span>
        <button class="btn primary small" id="replayExitInline">返回实时</button>`;
      const back = $("#replayExitInline");
      if (back) back.onclick = exitReplay;
    } else {
      banner.hidden = true;
    }
  }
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
  S.view = stageKey === "graph" ? "graph" : "process";
  S.selected = { type: "stage", id: stageKey };
  history.replaceState(null, "", `#stage=${stageKey}&view=${S.view}`);
  render();
}
function toggleEditMode() {
  if (S.editing) { S.editing = null; render(); return; }
  if (!graphEdges().length) { toast("没有依赖边可编辑", "error"); return; }
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  S.editing = { mode: "add", from: null, type: "force" };
  render();
}
function onNodeClick(taskId) {
  if (!S.editing) { selectTask(taskId); return; }
  if (S.editing.mode !== "add") return;   // 删边 / 改类型 都是点边，不是点节点
  if (!S.editing.from) { S.editing.from = taskId; toast(`起点 ${taskId}，请点终点`, "ok"); render(); return; }
  if (S.editing.from === taskId) { toast("起点和终点不能相同", "error"); return; }
  const op = { op: "add_edge", from: S.editing.from, to: taskId, type: S.editing.type };
  S.editing.from = null;
  submitGraphEdit([op], `加边 ${op.from} → ${op.to}（${op.type}）`);
}
function askDeleteEdge(edge) {
  submitGraphEdit([{ op: "del_edge", from: edge.from, to: edge.to }],
    `删边 ${edge.from} → ${edge.to}`);
}
function askChangeEdgeType(edge) {
  const type = (S.editing && S.editing.type) || "force";
  if (edge.type === type) { toast(`这条边已是 ${type}`, "ok"); return; }
  submitGraphEdit([{ op: "set_edge_type", from: edge.from, to: edge.to, type }],
    `改边类型 ${edge.from} → ${edge.to}：${edge.type || "force"} → ${type}`);
}

/* 本地校验（文档 5.4：能立刻报错的不发请求；错误码与 contracts/README 第 21 条一致） */
function validateOps(ops) {
  const byId = new Map(tasks().map((t) => [t.task_id, t]));
  const current = edges().map((e) => ({ ...e }));
  for (const op of ops) {
    if (op.op === "add_edge") {
      if (!byId.has(op.from) || !byId.has(op.to)) {
        return { code: "GRAPH_DANGLING", missing: !byId.has(op.from) ? op.from : op.to };
      }
      if (op.from === op.to) return { code: "GRAPH_SELF_DEP", task_id: op.from };
      if (current.some((e) => e.from === op.from && e.to === op.to)) {
        return { code: "GRAPH_EDGE_EXISTS", from: op.from, to: op.to };
      }
      const source = byId.get(op.from);
      if (source && source.status !== "pending") {
        return { code: "GRAPH_TASK_STARTED", task_id: op.from, status: source.status };
      }
      current.push({ from: op.from, to: op.to, type: op.type || "force" });
    } else if (op.op === "del_edge") {
      const index = current.findIndex((e) => e.from === op.from && e.to === op.to);
      if (index < 0) return { code: "GRAPH_DANGLING", missing: `${op.from}→${op.to}` };
      const target = byId.get(op.to);
      if (target && target.status !== "pending") {
        return { code: "GRAPH_TASK_STARTED", task_id: op.to, status: target.status };
      }
      current.splice(index, 1);
    } else if (op.op === "set_edge_type") {
      const edge = current.find((e) => e.from === op.from && e.to === op.to);
      if (!edge) return { code: "GRAPH_DANGLING", missing: `${op.from}→${op.to}` };
      if (!["force", "data", "resource"].includes(op.type)) {
        return { code: "INVALID_OP", detail: op.type };
      }
      edge.type = op.type;
    } else {
      return { code: "INVALID_OP", detail: op.op };
    }
  }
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
  if (error.code === "GRAPH_DANGLING") return `${base}：${error.missing || ""}`;
  if (error.code === "GRAPH_EDGE_EXISTS") return `${base}：${error.from} → ${error.to}`;
  if (error.code === "GRAPH_TASK_STARTED") return `${base}：${error.task_id}（当前 ${error.status || "已开始"}）`;
  if (error.code === "INVALID_OP") return `${base}${error.detail ? "：" + error.detail : ""}`;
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

/* 计划审批面板（作业 2 的「计划审批」；文档 4.10 第 1 条），契约要求批准/退回都带 plan_id + plan_version */
function planApprovalBlock() {
  const p = viewState() || {};
  const gate = p.waiting_on;
  const isPlanGate = gate && gate.gate_type === "plan_approval";
  const review = p.plan_review || null;
  const issues = (review && Array.isArray(review.issues)) ? review.issues : [];
  const canApprove = isPlanGate && S.mode === "live";
  const canReturnSpec = !!p.can_return_spec;
  const body = issues.length
    ? `<table class="grid"><thead><tr><th>code</th><th>severity</th><th>任务</th><th>说明</th></tr></thead><tbody>
        ${issues.map((i) => `<tr><td class="mono">${esc(i.code)}</td><td>${esc(i.severity || "—")}</td>
          <td class="mono">${esc(i.task_id || "—")}</td><td>${esc(i.message || "")}</td></tr>`).join("")}
       </tbody></table>`
    : `<p class="insp-empty">计划评审无问题${review ? "" : "（Progress.plan_review 未提供）"}。</p>`;
  return `<section class="section"><header>
      <h3>计划审批${isPlanGate ? " · 等待批准" : ""}</h3><span class="grow"></span>
      <span class="muted mono">${esc(p.plan_id || "计划号未提供")}${p.plan_version != null ? " v" + esc(p.plan_version) : ""}</span>
      ${canApprove ? `<button class="btn primary small" id="btnPlanApprove">批准计划</button>
        <button class="btn ghost small" id="btnPlanReturnPlan">退回计划</button>
        <button class="btn ghost small" id="btnPlanReturnSpec" ${canReturnSpec ? "" : 'disabled title="没有可退回的规格正文"'}>退回规格</button>` : ""}
    </header>
    <div class="body${issues.length ? " flush" : ""}">${body}</div></section>`;
}

async function planOp(kind) {
  const p = viewState() || {};
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  if (!p.waiting_on || p.waiting_on.gate_type !== "plan_approval") {
    toast("当前没有待批准的计划", "error"); return;
  }
  const planId = p.plan_id;
  const planVersion = p.plan_version;
  if (!planId || planVersion == null) {
    toast("计划号或计划版本未提供，无法提交（需要 Progress.plan_id / plan_version）", "error"); return;
  }
  if (kind === "approve") {
    openModal({
      title: `批准计划 ${planId} v${planVersion}`,
      hint: "批准后开始派发任务；决定绑定当前计划版本。",
      needReason: false, reasonLabel: "备注（可选）",
      onOk: async (reason) => sendEvent({
        type: "human_op", action: "approve", plan_id: planId, plan_version: planVersion,
        operator: "web", priority: "high", reason,
      }, "批准计划"),
    });
    return;
  }
  openModal({
    title: kind === "spec" ? "退回规格" : "退回计划",
    hint: kind === "spec"
      ? "退回规格会沿用同一规格编号的下一版（已复审通过），规格与计划版本均递增。"
      : "退回计划沿用当前规格，计划版本递增，新计划重新等待批准。",
    needReason: true, reasonLabel: "退回理由（必填）",
    requireText: true,
    onOk: async (reason) => sendEvent({
      type: "human_op", action: "return", plan_id: planId, plan_version: planVersion,
      return_to: kind === "spec" ? "spec" : "plan", reason, operator: "web", priority: "high",
    }, kind === "spec" ? "退回规格" : "退回计划"),
  });
}

/* 人工操作：审批 / 退回 / 重试 / 跳过 / 暂停 / 恢复 / 终止 */
function onTaskOp(op, task) {
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  const label = OP_LABEL[op] || op;
  /* 任务级「退回」在编排器里是 reject（plan 级退回才带 return_to） */
  const action = op === "return" ? "reject" : op;
  const needReason = ["return", "skip", "terminate"].includes(op);
  openModal({
    title: `${label}：${task.task_id} ${task.name}`,
    hint: op === "approve" ? "批准后该任务进入 done，下游解锁。"
      : op === "return" ? "退回会把任务置为 blocked，并级联阻塞下游。"
        : op === "terminate" ? "终止后该任务不再推进；已产生的产物保留。"
          : op === "retry" ? "重试会把任务重新入队。" : "跳过会阻塞其下游。",
    needReason,
    reasonLabel: needReason ? "理由（必填）" : "理由（可选）",
    requireText: needReason,
    onOk: async (reason) => {
      if (["pause", "resume"].includes(op)) {
        const packet = { type: "human_op", action: op, task_id: task.task_id, operator: "web", priority: "high" };
        await sendEvent(packet, `${label} ${task.task_id}`);
        return;
      }
      const packet = {
        type: "human_op", action, task_id: task.task_id,
        object_id: task.task_id, operator: "web", priority: "high",
      };
      if (reason) packet.reason = reason;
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
/* 改需求条目：契约用 expected_version / expected_hash 做乐观锁，
   响应是平铺字段（spec_id / version / hash / snapshot_version / status / audit.counts） */
function editSpecItem(itemId) {
  const detail = getResult() || {};
  const items = (detail.snapshot && detail.snapshot.items) || [];
  const item = items.find((i) => i.id === itemId);
  if (!item) { toast("找不到该条目", "error"); return; }
  const runId = detail.run_id || detail.id || runIdFromUrl();
  const snapshot = detail.snapshot || {};
  const expectedVersion = snapshot.version;
  const expectedHash = String(snapshot.hash || "").replace(/^sha256:/, "");
  openModal({
    title: `改需求：${itemId}`,
    hint: `保存后规格升版、审计重跑，旧版保留（当前快照 v${expectedVersion ?? "未提供"}）。`,
    needReason: true, reasonLabel: "修改理由（必填）",
    textValue: item.text,
    textLabel: "条目文本",
    onOk: async (reason, text) => {
      try {
        const payload = {
          run_id: runId, item_id: itemId, text, actor: "human:web", reason,
        };
        if (expectedVersion != null) payload.expected_version = expectedVersion;
        if (expectedHash) payload.expected_hash = expectedHash;
        const body = await patchJson("/api/spec/item", payload);
        const version = body && body.version;
        toast(`已保存：规格升版至 v${version ?? "?"}，审计 ${body && body.audit && body.audit.counts ? "阻断 " + (body.audit.counts.blocking ?? 0) : "已重跑"}`, "ok");
        await loadJob();
      } catch (error) {
        const code = (error.body && (error.body.error || (error.body.error || {}).code)) || "";
        const label = {
          STALE_VERSION: "条目已被别人改过（STALE_VERSION），请刷新后重试",
          NOT_EDITABLE: "当前状态不允许编辑（NOT_EDITABLE）",
          UNKNOWN_RUN: "找不到该次运行（UNKNOWN_RUN）",
          UNKNOWN_ITEM: "条目不存在（UNKNOWN_ITEM）",
          INVALID_TEXT: "文本不合法（INVALID_TEXT）",
        }[code];
        toast(label || `保存失败：${error.message}`, "error");
        if (code === "STALE_VERSION") await loadJob();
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
    if (requireText && needReason !== false && !reason) { showModalError("理由必填"); return; }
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
function runIdFromUrl() {
  const params = new URLSearchParams(location.search);
  return params.get("run") || params.get("run_id") || "";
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
  if (view && ["process", "graph", "board", "panorama"].includes(view)) S.view = view;
  return replay;
}

/* ---------------------------------------------------------------- 新建运行：入口 1 / 入口 2 */
const NR = { jobId: "", tab: "idea", busy: false, fileRead: null };
let autoStartFor = "";

function setNrTab(tab) {
  NR.tab = tab === "spec" ? "spec" : "idea";
  $("#nrTabIdea").classList.toggle("on", NR.tab === "idea");
  $("#nrTabSpec").classList.toggle("on", NR.tab === "spec");
  $("#nrPaneIdea").hidden = NR.tab !== "idea";
  $("#nrPaneSpec").hidden = NR.tab !== "spec";
  $("#newRunHint").textContent = NR.tab === "idea"
    ? "入口 1：需求文本 → 讨论 → 规格 → 计划。真模型一轮约 6–14 分钟，期间不要关页面。"
    : "入口 2：粘贴已审定的 spec.json，直接生成计划并执行。";
}

function serverHasLlmConfig() {
  const payload = S.health && S.health.requirements && S.health.requirements.payload;
  return !!(payload && (payload.llm_configured || payload.mode === "live"));
}

function openNewRun(tab) {
  if (NR.busy) return;
  setNrTab(tab || "idea");
  NR.fileRead = null;
  $("#nrSpecName").textContent = "没有选择文件";
  const st = viewState() || {};
  const running = st.status && st.status !== "created";
  $("#nrInstance").textContent = running
    ? `当前实例 ${st.instance_id || ""} · ${INSTANCE_LABEL[st.status] || st.status}。开始新运行会先重置这一轮，旧记录归档到 output/archive/。`
    : "当前没有运行实例，本次会创建新实例。";
  $("#nrIdea").value = "";
  $("#nrSpec").value = "";
  $("#nrLive").checked = true;
  updateModelSummary();
  $("#nrError").hidden = true;
  $("#nrStatus").textContent = "";
  $("#nrStart").disabled = false;
  $("#nrBindings").hidden = false;
  $("#newRunModal").hidden = false;
  setTimeout(() => {
    const box = NR.tab === "idea" ? $("#nrIdea") : $("#nrSpec");
    if (box) box.focus();
  }, 30);
}

function closeNewRun() {
  $("#newRunModal").hidden = true;
}

function newRunError(message) {
  const box = $("#nrError");
  box.textContent = message;
  box.hidden = false;
}

async function resetPreviousRun(status) {
  const st = viewState() || {};
  if (!st.status || st.status === "created") return;
  status.textContent = `重置上一轮（${INSTANCE_LABEL[st.status] || st.status}）…`;
  await postJson("/api/reset", {});
  S.progress = null;
  S.events = [];
  S.cursor = 0;
  S.replay = null;
  S.job = null;
  S.jobResult = null;
  S.runDetail = null;
  S.workspace = null;
  S.workspaceLoaded = false;
  S.lastDoneCount = 0;
  S.summary = null;
  S.summaryState = "";
  autoStartFor = "";
  S.handoffError = "";
  const url = new URL(location.href);
  url.searchParams.delete("job");
  url.searchParams.delete("run");
  history.replaceState(null, "", url);
  render(true);
}

async function startNewRun() {
  if (NR.busy) return;
  NR.busy = true;
  $("#nrStart").disabled = true;
  $("#nrError").hidden = true;
  const status = $("#nrStatus");
  try {
    // 文件读取是异步的：等它落地，否则点太快会提交空文本
    if (NR.fileRead) { try { await NR.fileRead; } catch { /* 失败已在弹窗提示 */ } NR.fileRead = null; }
    const live = $("#nrLive").checked;
    const idea = $("#nrIdea").value.trim();
    const specText = $("#nrSpec").value.trim();
    if (NR.tab === "spec" || (!idea && specText)) {
      try { JSON.parse(specText); } catch (error) { throw new Error(`规格 JSON 解析失败：${error.message}`); }
      // 原样发送粘贴/读到的文本：JSON 往返会把 0.0 变成 0，正文哈希就对不上了
      await resetPreviousRun(status);
      status.textContent = "提交规格到编排器…";
      await postRawJson("/api/start", specText);
      S.handoffError = "";
      NR.busy = false;
      closeNewRun();
      await refreshAfterStart();
      return;
    }
    if (!idea) throw new Error("请输入需求文本，或切到入口 2 粘贴规格");
    if (live && !models.bindings.requirements?.default && !serverHasLlmConfig())
      throw new Error("请在模型配置中心绑定需求模块的默认模型");
    await resetPreviousRun(status);
    status.textContent = "需求分析中：讨论 → 快照 → 草案 → 评审 → 规格…";
    const payload = { idea, flow: "spec", live };
    const created = await postJson("/api/generate", payload);
    const jobId = created && created.job_id;
    if (!jobId) throw new Error("需求模块没有返回 job_id");
    NR.jobId = jobId;
    autoStartFor = "";
    S.job = { id: jobId, state: "queued", live, logs: [] };
    S.jobResult = null;
    S.runDetail = null;
    // 立刻把 job 写进地址栏并关闭弹窗，切到「讨论」阶段由统一轮询实时展示进度与自动提交
    const url = new URL(location.href);
    url.searchParams.set("job", jobId);
    url.searchParams.delete("run");
    history.replaceState(null, "", url);
    NR.busy = false;
    $("#nrStart").disabled = false;
    closeNewRun();
    selectStage("discussion");
    toast("需求分析已启动，正在实时刷新进度", "ok");
    await loadJob(true);
  } catch (error) {
    const code = error.code || (error.body && error.body.error) || "";
    const http = error.status ? `HTTP ${error.status}` : "";
    const details = (error.body && error.body.details) || {};
    let text = [error.message || "启动失败", http, code].filter(Boolean).join(" · ");
    if (code === "SPEC_AUDIT_MISMATCH") {
      S.handoffError = code; render();
      if (details.reason === "body_hash" && details.computed_hash) {
        text += `｜正文算出的 hash 是 ${String(details.computed_hash).slice(0, 12)}…，`
          + `文件里写的是 ${String(details.expected && details.expected.hash || "").slice(0, 12)}…`
          + "，说明正文被改过。请用「选择 spec.json 文件」导入原始文件，或回需求分析重新出品。";
      } else {
        text += "｜规格被改过或不是原始文件，建议用「选择 spec.json 文件」重新导入。";
      }
    }
    newRunError(text);
    status.textContent = "";
    NR.busy = false;
    $("#nrStart").disabled = false;
  }
}

async function refreshAfterStart() {
  S.cursor = 0;
  await pollProgress();
  await loadHealth();
  render();
}

function bindStaticEvents() {
  $("#btnLive").addEventListener("click", exitReplay);
  $("#btnReplayMode").addEventListener("click", () => {
    const maxSeq = S.events.length ? S.events[S.events.length - 1].seq : 0;
    if (!maxSeq) { toast("还没有事件可回放", "error"); return; }
    enterReplay(maxSeq);
  });
  $("#btnReplayExit").addEventListener("click", exitReplay);
  let replayTimer = null;
  $("#replayRange").addEventListener("input", (ev) => {
    const seq = Number(ev.target.value);
    clearTimeout(replayTimer);
    replayTimer = setTimeout(() => enterReplay(seq), 200);
  });
  $("#replayRange").addEventListener("change", (ev) => enterReplay(Number(ev.target.value)));
  const replayMax = () => (S.events.length ? S.events[S.events.length - 1].seq : 0);
  $("#replayPrev").addEventListener("click", () => enterReplay(Math.max(0, (S.replay ? S.replay.seq : replayMax()) - 1)));
  $("#replayNext").addEventListener("click", () => enterReplay(Math.min(replayMax(), (S.replay ? S.replay.seq : 0) + 1)));
  $("#replayJump").addEventListener("click", () => enterReplay(1));
  $("#stageList").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-stage]");
    if (btn) selectStage(btn.dataset.stage);
  });
  document.addEventListener("click", (ev) => {
    const planBtn = ev.target.closest("[data-plan-op]");
    if (planBtn) { planOp(planBtn.dataset.planOp); return; }
    const deliverBtn = ev.target.closest("[data-deliver]");
    if (deliverBtn) { confirmDelivery(deliverBtn.dataset.deliver === "ok"); return; }
    const taskBtn = ev.target.closest("[data-task-op]");
    if (taskBtn) {
      const task = taskById(taskBtn.dataset.taskId);
      if (task) onTaskOp(taskBtn.dataset.taskOp, task);
      return;
    }
    const fileBtn = ev.target.closest("[data-file]");
    if (fileBtn) { openFile(fileBtn.dataset.file); return; }
    const urlBtn = ev.target.closest("[data-file-url]");
    if (urlBtn) { openUrl(urlBtn.dataset.fileUrl); return; }
    const editBtn = ev.target.closest("[data-edit-item]");
    if (editBtn) { editSnapshotItem(editBtn.dataset.editItem); return; }
    const answerBtn = ev.target.closest("[data-answer]");
    if (answerBtn) { answerEscalation(answerBtn.dataset.answer); return; }
    const reopenBtn = ev.target.closest("[data-reopen]");
    if (reopenBtn) { reopenTask(reopenBtn.dataset.reopen); return; }
    const changeBtn = ev.target.closest("[data-change]");
    if (changeBtn) { requestChange(); return; }
    const submitBtn = ev.target.closest("[data-submit-run]");
    if (submitBtn) { submitJobRun(); return; }
    const nrBtn = ev.target.closest("[data-nr]");
    if (nrBtn) { openNewRun(nrBtn.dataset.nr); return; }
  });
  $("#fileClose").addEventListener("click", closeFileView);
  $("#fileDownload").addEventListener("click", downloadFileView);
  $("#fileModal").addEventListener("click", (ev) => {
    if (ev.target.id === "fileModal") closeFileView();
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
  $("#todoChip").addEventListener("click", () => {
    const waiting = (viewState() || {}).waiting_on;
    if (!waiting) return;
    const target = { plan_approval: "plan", task_failed: "execution",
      task_execution: "execution", delivery_confirm: "delivery" }[waiting.gate_type] || "execution";
    selectStage(target);
  });
  $("#btnExport").addEventListener("click", exportReport);
  $("#btnNewRun").addEventListener("click", () => openNewRun("idea"));
  $("#overlayNewRun").addEventListener("click", () => openNewRun("idea"));
  $("#nrCancel").addEventListener("click", closeNewRun);
  $("#nrStart").addEventListener("click", startNewRun);
  $("#nrSpecPick").addEventListener("click", () => $("#nrSpecFile").click());
  $("#nrSpecFile").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    $("#nrSpecName").textContent = `${file.name}（读取中…）`;
    NR.fileRead = (async () => {
      const text = await file.text();
      $("#nrSpec").value = text;
      $("#nrSpecName").textContent = `${file.name} · ${text.length} 字符`;
    })().catch((error) => {
      $("#nrSpecName").textContent = `${file.name}（读取失败）`;
      toast(`读取文件失败：${error.message}`, "error");
      throw error;
    });
  });
  $("#nrTabIdea").addEventListener("click", () => setNrTab("idea"));
  $("#nrTabSpec").addEventListener("click", () => setNrTab("spec"));
  $("#nrLive").addEventListener("change", () => {
    $("#nrBindings").hidden = !$("#nrLive").checked;
  });
  $("#newRunModal").addEventListener("click", (ev) => {
    if (ev.target.id === "newRunModal") closeNewRun();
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
  window.addEventListener("hashchange", () => {
    const stage = new URLSearchParams(location.hash.replace(/^#/, "")).get("stage");
    if (stage && STAGE_INDEX[stage] != null && stage !== S.stage) selectStage(stage);
  });
  window.addEventListener("resize", () => { if (S.stage === "graph") render(); });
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
  const pageTitle = new URLSearchParams(location.search).get("title");
  if (pageTitle) document.title = `IdeaFlow · ${pageTitle}`;
  bindStaticEvents();
  bindModelControls();
  await refreshModels();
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
    if (Date.now() - (S.jobLoadedAt || 0) > 2000) { S.jobLoadedAt = Date.now(); loadJob(false); }
  }, 1000);
  /* 浏览器会把后台标签的定时器冻结：切回本页时立刻补一次，避免日志停在旧位置 */
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    pollProgress();
    loadJob(false);
  });
  setInterval(loadHealth, 5000);
  setInterval(() => {
    const age = $("#syncAge");
    if (!age || !S.lastSync) return;
    age.textContent = `同步 ${((Date.now() - S.lastSync) / 1000).toFixed(1)}s 前`;
  }, 1000);
}
const modelRoles = {
  requirements: { default: "模块默认", ba: "业务分析", user: "用户代表", tech: "技术架构", innovation: "创新视角", risk: "风险控制", skeptic: "质疑者", synthesizer: "综合评审" },
  orchestrator: { default: "模块默认", codegen: "代码生成", deps: "依赖分析", spec_parse: "规格解析" }
};
let models = { profiles: [], bindings: {}, sync: {} };
let draftModels, modelStep = 1;
const probeResults = new Map();
function boundModel(module, role="default") {
  const group = models.bindings[module] || {};
  return models.profiles.find(p => p.id === (group[role] || group.default));
}
function updateModelSummary() {
  const button = $("#btnModels");
  button.textContent = "模型配置 · " + models.profiles.length;
  button.classList.toggle("model-ready", !!boundModel("requirements") && !!boundModel("orchestrator") && Object.values(models.sync).every(Boolean));
  $("#bindingSummary").textContent = ["需求默认：" + (boundModel("requirements")?.name || "未分配"),
    "编排默认：" + (boundModel("orchestrator")?.name || "未分配")].join(" · ");
}
async function refreshModels() {
  try { models = await getJson("/api/llm/config"); updateModelSummary(); }
  catch (e) { toast("读取模型配置失败：" + e.message, "error"); }
}
function profileOptions(current, empty) {
  return '<option value="">' + empty + '</option>' + draftModels.profiles.map(p =>
    `<option value="${esc(p.id)}" ${p.id===current?"selected":""}>${esc(p.name || "新模型")}</option>`).join("");
}
function renderModelPanel() {
  const panel = $("#modelsPanel");
  $("#modelsDialog").querySelectorAll("[data-model-step]").forEach(b=>b.classList.toggle("primary",Number(b.dataset.modelStep)===modelStep));
  if (modelStep === 2) {
    panel.innerHTML = `<div class="model-bulk"><label>一键全部设为 <select id="bulkProfile">${profileOptions("", "选择配置")}</select></label> <button id="applyBulk" class="btn">应用</button></div><div class="binding-grid">` +
      Object.entries(modelRoles).map(([m, roles])=>`<section><h3>${m==="requirements"?"需求模块（产品与架构部）":"编排器（研发与测试部）"}</h3>`+
      Object.entries(roles).map(([r,label])=>`<label>${label}<select data-module="${m}" data-role="${r}">${profileOptions(draftModels.bindings[m]?.[r],r==="default"?"未分配":"跟随模块默认")}</select></label>`).join("")+"</section>").join("")+"</div>";
    panel.querySelectorAll("[data-module]").forEach(el=>el.onchange=()=>{draftModels.bindings[el.dataset.module][el.dataset.role]=el.value;});
    $("#applyBulk").onclick=()=>{
      const pid=$("#bulkProfile").value;
      if (!pid) return;
      for (const [m,roles] of Object.entries(modelRoles)) for (const r of Object.keys(roles)) draftModels.bindings[m][r]=r==="default"?pid:"";
      renderModelPanel();
    };
    return;
  }
  panel.innerHTML = draftModels.profiles.map((p,i)=>`<section class="profile-row" data-profile="${i}"><div class="profile-fields">`+
    [["name","配置名称"],["model","模型"],["base_url","Base URL"],["api_key","API Key"],["timeout","超时（秒）"],["extra_body","额外请求参数（JSON）"]].map(([key,label])=>
    `<label>${label}<input data-field="${key}" type="${key==="api_key"?"password":key==="timeout"?"number":"text"}" autocomplete="off" placeholder="${key==="api_key"?esc(p.api_key_masked||"输入 Key"):""}" value="${esc(key==="extra_body"?JSON.stringify(p.extra_body||{}):p[key]??"")}"></label>`).join("")+
    `</div><button class="btn probe">测试连通</button> <span class="probe-result">${esc(probeResults.get(p.id)||"未测试")}</span> <button class="btn remove">删除</button></section>`).join("")+'<button id="addProfile" class="btn">新增配置</button>';
  panel.querySelectorAll("[data-profile]").forEach(row=>{
    const p=draftModels.profiles[Number(row.dataset.profile)];
    row.querySelectorAll("input").forEach(el=>el.oninput=()=>{
      const k=el.dataset.field;
      if(k==="extra_body"){try{p[k]=JSON.parse(el.value);el.setCustomValidity("");}catch{el.setCustomValidity("请输入 JSON 对象");}}
      else p[k]=k==="timeout"?Number(el.value):el.value;
      probeResults.delete(p.id);row.querySelector(".probe-result").textContent="未测试";
    });
    row.querySelector(".remove").onclick=()=>{
      draftModels.profiles=draftModels.profiles.filter(x=>x.id!==p.id);
      for(const group of Object.values(draftModels.bindings)) for(const r in group) if(group[r]===p.id)group[r]="";
      renderModelPanel();
    };
    row.querySelector(".probe").onclick=async()=>{
      const out=row.querySelector(".probe-result");out.textContent="测试中…";
      try {
        const data=await postJson("/api/llm/test",p.api_key?p:{profile_id:p.id, model:p.model, base_url:p.base_url, timeout:p.timeout, extra_body:p.extra_body});
        out.textContent=data.ok?`已连通 · ${data.latency_ms} ms`:data.error;
      } catch(e){out.textContent=e.message;}
      probeResults.set(p.id,out.textContent);
    };
  });
  $("#addProfile").onclick=()=>{draftModels.profiles.push({id:"p-"+crypto.randomUUID(),name:"",model:"",base_url:"",timeout:120,extra_body:{}});renderModelPanel();};
}
function bindModelControls(){
  const dialog=$("#modelsDialog");
  const open=async()=>{await refreshModels();draftModels=structuredClone(models);
    for(const m of Object.keys(modelRoles)) draftModels.bindings[m] ||= {};
    modelStep=1;$("#modelFeedback").textContent="";renderModelPanel();dialog.showModal();};
  $("#btnModels").onclick=$("#editBindings").onclick=open;
  $("#closeModels").onclick=()=>dialog.close();
  dialog.onclose=()=>{draftModels=null;$("#modelsPanel").replaceChildren();};
  dialog.querySelectorAll("[data-model-step]").forEach(b=>b.onclick=()=>{
    if(dialog.querySelector("input:invalid"))return dialog.querySelector("input:invalid").reportValidity();
    modelStep=Number(b.dataset.modelStep);renderModelPanel();});
  $("#saveModels").onclick=async()=>{
    if(dialog.querySelector("input:invalid"))return dialog.querySelector("input:invalid").reportValidity();
    const button=$("#saveModels");button.disabled=true;
    try {
      models=await postJson("/api/llm/config",draftModels);
      const msg=["需求模块"+(models.sync.requirements?"已同步":"同步失败"),"编排器"+(models.sync.orchestrator?"已同步":"同步失败")].join(" · ");
      updateModelSummary();dialog.close();toast(msg,Object.values(models.sync).every(Boolean)?"ok":"error");render(true);
    } catch(e){$("#modelFeedback").textContent=e.message;}finally{button.disabled=false;}
  };
  $("#btnPanorama").onclick=()=>{S.view="panorama";history.replaceState(null,"","#stage="+S.stage+"&view=panorama");render(true);};
}
function panorama(){
  const stages=Object.fromEntries(computeStages().map(s=>[s.key,s]));
  const p=viewState()||{}, gate=p.waiting_on?.gate_type;
  const total=p.total??p.tasks?.length??0, done=p.done??(p.tasks||[]).filter(t=>t.status==="done").length;
  const labels={discussion:"① 六角色讨论",snapshot:"② 需求快照",draft:"③ A/B 方案草案",review:"④ 评审整合 & PRD",spec:"⑤ 设计规格 & 自审查",plan:"⑥ 任务计划",graph:"⑦ 依赖编排 (DAG)",execution:"⑧ 执行 · 编码 / 验证",delivery:"⑨ 交付确认 & 总结"};
  function node(key,x,y,type="stage"){
    const st=stages[key], isGate=type==="gate", input=type==="input";
    const wait=key==="plan"?"plan_approval":"delivery_confirm";
    const failedTask = key==="execution" && (p.tasks||[]).some(t=>["failed","blocked"].includes(t.status));
    const failedJob = key==="discussion" && S.job?.state==="error";
    const state=failedTask || failedJob ? "failed" : isGate?(gate===wait || (key==="delivery" && p.status==="delivery_pending")?"waiting":st.state==="done"?"done":"pending"):st.state;
    const title=isGate?(key==="plan"?"计划审批":"交付确认"):input?"想法输入":labels[key];
    const model=boundModel(st.src==="req"?"requirements":"orchestrator",({execution:"codegen",graph:"deps",plan:"spec_parse",review:"synthesizer"})[key]);
    const metric=key==="discussion"?(S.job?.logs?.length||0)+" 条日志":key==="execution"?done+"/"+total:st.meta;
    return `<g role="button" tabindex="0" data-jump="${key}" data-kind="${type}" data-state="${state}" transform="translate(${x},${y})"><title>${esc(title+" · "+metric+" · "+(model?.model||"未分配模型"))}</title>${isGate?'<polygon points="0,37 75,0 150,37 75,74"/>':'<rect width="150" height="74" rx="9"/>'}<text x="75" y="${isGate?34:23}">${esc(title)}</text><text class="metric" x="75" y="${isGate?49:44}">${esc(isGate?(state==="waiting"?"等待人工":"人工门"):metric.slice(0,19))}</text>${isGate?"":`<text class="metric" x="75" y="63">${esc((model?.model||"未分配模型").slice(0,22))}</text>`}</g>`;
  }
  const upper=["discussion","discussion","snapshot","draft","review","spec"],lower=["plan","plan","graph","execution","delivery","delivery"];
  const failed=S.mode!=="replay" && S.handoffError==="SPEC_AUDIT_MISMATCH";
  const handedOff=Boolean(p.spec && total);
  const bridge=handedOff?"已通过":failed?"校验失败":"未交接";
  return `<div class="pan-scroll"><svg class="pan-flow" viewBox="0 0 1080 360" aria-label="全景流程图"><defs><marker id="panArrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0 L10 5 L0 10z"/></marker></defs>
  <text x="16" y="27">需求模块 · ${esc(portOf("requirements",8011))}</text><text x="16" y="237">编排器 · ${esc(portOf("orchestrator",8012))}</text>
  ${[65,270].map(y=>[0,1,2,3,4].map(i=>`<path class="flow-link" d="M${166+i*178} ${y+37}h26"/>`).join("")).join("")}
  <path class="flow-link" d="M981 139 V181 H91 V268"/><rect class="bridge" x="410" y="164" width="265" height="32" rx="16"/><text x="542" y="185" text-anchor="middle">规格 SHA-256 哈希门禁 · ${bridge}</text><circle cx="425" cy="180" r="5" fill="${handedOff?"#1f9d63":failed?"#d64545":"#9aa4b2"}"/>
  ${upper.map((k,i)=>node(k,16+i*178,65,i===0?"input":"stage")).join("")}${lower.map((k,i)=>node(k,16+i*178,270,i===1||i===4?"gate":"stage")).join("")}</svg></div>`;
}
function portOf(module,fallback){try{return new URL(S.health[module].upstream).port||fallback;}catch{return fallback;}}
init();
