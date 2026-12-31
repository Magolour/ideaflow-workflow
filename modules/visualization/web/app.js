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

/* 原始英文枚举中文化映射与语义色（仅优化展示，不改内部数据） */
const SEVERITY_META = {
  blocking: { text: "阻断", cls: "sev-blocking" },
  major: { text: "重要", cls: "sev-major" },
  minor: { text: "轻微", cls: "sev-minor" },
  error: { text: "错误", cls: "sev-blocking" },
  warn: { text: "警告", cls: "tone-amber" },
  warning: { text: "警告", cls: "tone-amber" },
  info: { text: "提示", cls: "sev-minor" },
};
const ENUM_BADGE_META = {
  resolved: { text: "已解决", cls: "tone-green" },
  open: { text: "未解决", cls: "tone-amber" },
  accept: { text: "已接受", cls: "tone-green" },
  refute: { text: "已反驳", cls: "tone-orange" },
  accurate: { text: "准确", cls: "tone-green" },
  conditional: { text: "有条件接受", cls: "tone-amber" },
  preserved: { text: "已保留", cls: "tone-green" },
  deferred: { text: "已顺延", cls: "tone-slate" },
  omitted: { text: "已遗漏", cls: "tone-amber" },
  distorted: { text: "有偏差", cls: "sev-blocking" },
  ok: { text: "通过", cls: "tone-green" },
  passed: { text: "已通过", cls: "tone-green" },
  unverified: { text: "待验证", cls: "tone-slate" },
  manual_pending: { text: "待人工体验核对", cls: "tone-amber" },
  verified: { text: "已验证", cls: "tone-green" },
  answered: { text: "已回答", cls: "tone-green" },
  full: { text: "完全满足", cls: "tone-green" },
  partial: { text: "部分满足", cls: "tone-amber" },
  declined: { text: "不纳入", cls: "tone-slate" },
};
const EVIDENCE_TYPE_LABEL = {
  fact: "事实依据",
  inference: "推论",
  assumption: "假设",
  risk: "风险判断",
  rule: "规则推演",
  value: "价值判断",
};
const PRIORITY_LABEL = { high: "高优", medium: "中优", low: "低优" };
const SPEC_STATUS_LABEL = { confirmed: "已确认", awaiting_human: "待人工确认", blocked: "有阻断", draft: "草稿" };
const DLV_STATUS_LABEL = { draft: "待确认", confirmed: "已确认", rejected: "已退回" };
const STAGE_STATE_LABEL = {
  done: "已完成", running: "进行中", waiting: "等待人工",
  failed: "失败", blocked: "阻塞", pending: "未开始", skipped: "已跳过",
};
const INSPECT_TYPE_LABEL = {
  stage: "阶段概览",
  task: "任务详情",
  role: "讨论角色",
  substep: "子阶段节点",
  claim: "讨论主张",
  objection: "异议与回应",
  snap_group: "快照分类",
  snap_item: "快照条目",
  draft: "方案草案",
  review_group: "方案评审",
  edge: "依赖连线",
  module: "规格模块",
  delivery_bucket: "交付统计",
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
  scaffold_failed: "execution", scaffold_ready: "execution",
  profile_validation_failed: "execution",
  task_started: "execution", task_dispatched: "execution", task_finished: "execution",
  task_done: "execution", task_failed: "execution", task_retried: "execution",
  task_paused: "execution", task_resumed: "execution",
  delivery_created: "delivery", delivery_confirmed: "delivery", delivery_rejected: "delivery",
  t_acc_started: "delivery", t_acc_passed: "delivery", t_acc_failed: "delivery",
  final_review_started: "delivery", final_review_passed: "delivery", final_review_failed: "delivery",
};
const STAGE_DONE_ACTION = {
  discussion: "snapshot_created", snapshot: "snapshot_confirmed", draft: "draft_created",
  review: "spec_generated", spec: "spec_confirmed", plan: "plan_validated",
  graph: "graph_built", execution: "task_finished", delivery: "delivery_confirmed",
};
const GATE_LABEL = {
  plan_approval: "计划审批", spec_approval: "规格审批", delivery_confirm: "交付确认",
  baseline_approval: "测试基线升版审批",
  task_execution: "人工任务", task_failed: "任务失败接管", plan_review: "计划评审",
  scaffold_failed: "装配失败接管",
  t_acc_failed: "T-ACC 验收失败",
  t_acc_input_error: "T-ACC 输入错误",
  t_acc_internal_error: "T-ACC 内部错误",
};
const ACTION_LABEL = {
  profile_validation_failed: "画像校验未通过",
  scaffold_failed: "装配检查失败",
  scaffold_ready: "装配工作区就绪",
  t_acc_started: "T-ACC 验收开始",
  t_acc_failed: "T-ACC 验收失败",
  t_acc_input_error: "T-ACC 输入错误",
  t_acc_internal_error: "T-ACC 内部错误",
  t_acc_passed: "T-ACC 验收通过",
  final_review_started: "最终评审开始",
  final_review_passed: "最终评审通过",
  final_review_failed: "最终评审未通过",
  task_failed: "任务执行失败",
  human_gate_entered: "进入人工门",
  human_gate_exited: "人工门放行",
};
function formatEventAction(action) {
  const key = String(action || "").trim();
  if (!key) return "事件";
  const label = ACTION_LABEL[key];
  return label ? `${label} (${key})` : key;
}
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
const hasContent = (v) => (Array.isArray(v) ? v.length > 0
  : (v && typeof v === "object" ? Object.keys(v).length > 0 : Boolean(v)));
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
function severityBadge(val) {
  if (isBlank(val)) return MISSING;
  const key = String(val).trim().toLowerCase();
  const meta = SEVERITY_META[key] || { text: String(val), cls: "tone-slate" };
  return `<span class="badge ${meta.cls}">${esc(meta.text)}</span>`;
}
function enumBadge(val) {
  if (isBlank(val)) return MISSING;
  const key = String(val).trim().toLowerCase();
  const meta = ENUM_BADGE_META[key] || SEVERITY_META[key] || { text: String(val), cls: "tone-slate" };
  return `<span class="badge ${meta.cls}">${esc(meta.text)}</span>`;
}
function evidenceTypeBadge(val) {
  if (isBlank(val)) return MISSING;
  const key = String(val).trim().toLowerCase();
  const text = EVIDENCE_TYPE_LABEL[key] || String(val);
  return `<span class="badge tone-slate">${esc(text)}</span>`;
}
function priorityText(val) {
  if (isBlank(val)) return "";
  return PRIORITY_LABEL[String(val).trim().toLowerCase()] || String(val);
}
function htmlVal(html) { return { __html: html }; }
function quoteVal(val) { return isBlank(val) ? null : { __quote: String(Array.isArray(val) ? val.join("\n") : val) }; }
function kpi(title, value, sub, tone) {
  return `<div class="kpi"><h4>${esc(title)}</h4>
    <div class="value">${value}</div>
    ${sub ? `<div class="sub ${tone || ""}">${sub}</div>` : ""}</div>`;
}

/* ---------------------------------------------------------------- 2. 状态 */
const S = {
  progress: null,          // /api/progress 快照
  jobId: "",               // 当前绑定的需求任务 ID
  job: null,               // /api/job 的 job 对象
  jobResult: null,         // job.result
  runDetail: null,         // /api/run 的历史运行（?run= 时使用）
  events: [],              // 累计事件
  cursor: 0,
  progressRun: "",         // 当前事件流所属运行标识；变化时清空旧运行事件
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
  workspaceRoot: "",       // /api/workspace 返回的成品目录本地绝对路径
  workspaceLoaded: false,
  zoom: "fit",             // "fit" 或数字
  overviewMode: "compact", // "compact" | "expanded" | "drill:<stage>"
  panZoom: "fit",          // 全景图缩放："fit" 或数字
  panOffset: { x: 0, y: 0 }, // 全景图拖拽偏移
  panAutoFocus: false,     // 切到全部展开时自动聚焦活跃/阻塞阶段
  panScroll: null,         // {mode, left, top, focusStage} 轮询重绘时保留滚动位置
  onlyCritical: false,
  statusFilter: "",
  planVersion: null,
  busy: false,
  retryingTask: "",
  retryError: "",
  traceReq: "",
  traceResponse: null,
  beta: null,
  betaLoaded: false,
  betaLoading: false,
  verifyLogs: null,
  importing: null,
  recordsAt: 0,
  docs: {},
  cursorForReplay: 0,
  projects: [],
  activeProjectId: "",
  activeEpoch: null,
  projectLifecycle: "idle",
  reqRuns: [],
  checkpoints: [],
  activeCheckpointId: "",
  checkpointScopeFilter: "all",
  liveSpec: null,
  liveSpecKey: "",
  liveSpecLoading: "",
  planView: "tasks",
  execView: "",
  deliveryTab: "result",
  records: null,
  recordsLoading: false,
  recordsError: "",
  runPreview: null,
  feedbackForm: {
    open: false,
    mode: "natural",
    projectId: "",
    items: [{ kind: "bug_fix", title: "", description: "", page_or_route: "", expected_behavior: "", error_log: "" }],
    manualReason: "",
    manualSelectedIds: [],
    activeFeedbackId: "",
    listData: null,
    detailData: null,
    iterationData: null,
    submitting: false,
    confirming: false,
    discarding: false,
    error: "",
    idempotencyKey: "",
    idempotencyChangeId: "",
  },
  baselineApprovalForm: {
    approvedBy: "human:成员6",
    approverToken: "",
    reason: "",
    submitting: false,
    error: "",
  },
  generationView: "active",
};

/* 第 15 条「规格确认后的状态滞后」：确认到计划就绪之间要有分步可见的进度，
   不能等 /api/start-from-run 一次性返回才跳页。 */
let handoffTrack = null;   // {startedAt, stage:'confirm'|'start'|'ready'|'error', projectId, runId, specId, specVersion, specHash, attempt, baseInstance, error, errorCode}
let planAttemptSeq = 0;

/* ---------------------------------------------------------------- 返修（v1.3）公共工具 */

/* OLD-03：把「当前运行 + 入口来源」持久化，刷新后按同一上下文恢复，避免误显「规格入口」。 */
const RUN_CONTEXT_KEY = "ideaflow.runContext.v1";
let restoredFromStorage = false;

function saveRunContext(entry) {
  try {
    const ctx = {
      jobId: jobIdFromUrl(),
      runId: runIdFromUrl(),
      entry: entry || (jobIdFromUrl() ? "idea" : (runIdFromUrl() ? "spec" : "")),
      at: Date.now(),
    };
    if (ctx.jobId || ctx.runId) localStorage.setItem(RUN_CONTEXT_KEY, JSON.stringify(ctx));
    return ctx;
  } catch { return null; }
}

function loadRunContext() {
  try { return JSON.parse(localStorage.getItem(RUN_CONTEXT_KEY) || "null"); } catch { return null; }
}

function clearRunContext({ clearUrl = true, clearJob = true, clearRun = false } = {}) {
  if (clearJob) S.jobId = "";
  try {
    const ctx = loadRunContext();
    if (ctx) {
      if (clearJob) ctx.jobId = "";
      if (clearRun) ctx.runId = "";
      if (ctx.jobId || ctx.runId) localStorage.setItem(RUN_CONTEXT_KEY, JSON.stringify(ctx));
      else localStorage.removeItem(RUN_CONTEXT_KEY);
    } else {
      localStorage.removeItem(RUN_CONTEXT_KEY);
    }
  } catch {}
  if (clearUrl && typeof location !== "undefined" && typeof history !== "undefined" && typeof history.replaceState === "function") {
    try {
      const url = new URL(location.href);
      if (clearJob) { url.searchParams.delete("job"); url.searchParams.delete("job_id"); }
      if (clearRun) { url.searchParams.delete("run"); url.searchParams.delete("run_id"); }
      history.replaceState(null, "", url);
    } catch {}
  }
}

function restoreRunContext() {
  if (jobIdFromUrl() || runIdFromUrl()) { restoredFromStorage = false; saveRunContext(); return false; }
  const ctx = loadRunContext();
  if (!ctx || !(ctx.jobId || ctx.runId)) { restoredFromStorage = false; return false; }
  const url = new URL(location.href);
  if (ctx.jobId) url.searchParams.set("job", ctx.jobId);
  if (ctx.runId) url.searchParams.set("run", ctx.runId);
  history.replaceState(null, "", url);
  restoredFromStorage = true;
  return true;
}

/* OLD-02 / NEW-07：C-03 统计字段（后端没有时保持 null，显示「未提供」，不猜 0）。 */
function progressStats() {
  const p = viewState() || {};
  const num = (value) => {
    if (value === null || value === undefined || value === "") return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  };
  const manual = num(p.manual_placeholder_count);
  const unverified = num(p.unverified_count);
  const generated = num(p.generated_file_count);
  const pendingGates = num(p.pending_gate_count);
  return {
    manual, unverified, generated, pendingGates,
    known: manual != null && unverified != null && generated != null,
    risky: (unverified != null && unverified > 0) || (generated != null && generated === 0),
  };
}

function statsChips() {
  const s = progressStats();
  const chip = (label, value, tone, hint) =>
    `<span class="stat-chip ${tone || ""}" title="${esc(hint || label)}">${value == null ? "未提供" : value} ${label}</span>`;
  return `<div class="stat-strip">
      ${chip("人工占位", s.manual, s.manual > 0 ? "warn" : "", "以 manual 自动过站、未执行外部命令的任务（如未开启强制评审的评审节点）")}
      ${chip("未验证", s.unverified, s.unverified > 0 ? "warn" : "", "当前尚未获得自动化测试通过证据的任务数量")}
      ${chip("真实产物", s.generated, s.generated === 0 ? "bad" : "", "已由代码生成落盘且哈希校验一致的工作区源码文件数量")}
    </div>`;
}

function deliveryRiskText() {
  const s = progressStats();
  if (!s.known) return "";
  const parts = [];
  if (s.generated === 0) parts.push("真实产物 0 个（全部为人工占位或生成未落盘）");
  if (s.unverified > 0) parts.push(`${s.unverified} 项未验证`);
  if (s.manual > 0) parts.push(`${s.manual} 项人工占位`);
  return parts.join(" · ");
}

/* 第 5 项：失败原因直显。优先 waiting_on.reason/detail，泛化文案回退到最新证据 stdout_tail。 */
const GENERIC_FAILURE = /^(执行失败|任务失败|失败|执行失败，退出码非 0|command failed|failed)$/i;

function latestEvidenceText(task) {
  const rows = task && Array.isArray(task.evidence) ? task.evidence : [];
  if (!rows.length) return "";
  const latest = rows[rows.length - 1] || {};
  return String(latest.stdout_tail || "").trim();
}

function failureReasonOf(gate, task) {
  const g = gate || {};
  const direct = String(g.reason || g.detail || "").trim();
  const pick = (text) => {
    const line = String(text || "").split(/\r?\n/).map((row) => row.trim()).filter(Boolean)[0];
    return line ? line.slice(0, 200) : "";
  };
  if (direct && !GENERIC_FAILURE.test(direct)) return pick(direct);
  const evidence = pick(latestEvidenceText(task));
  if (evidence) return evidence;
  if (direct) return direct;
  return "未提供失败原因（后端未返回 reason/detail，任务也没有证据输出）";
}

/* 讨论还在跑、blackboard/claim 尚未落盘时，节点副标题用「统计中 / 待汇总」，避免误读成「未提供」。 */
function discussionStatsText() {
  const active = S.job && ["running", "queued", "awaiting_human", "starting"].includes(S.job.state);
  const landed = !!(S.jobResult?.discussion || S.jobResult?.board
    || S.runDetail?.board || S.runDetail?.discussion);
  if (active && !landed) return "统计中 / 待汇总";
  return "未提供";
}
/* W-02：签核记录（本地留痕，键 = run_id），用于在规格页展示签字人/时间/版本。 */
const SIGNATURE_KEY = "ideaflow.specSignature.v1";

function signaturesAll() {
  try { return JSON.parse(localStorage.getItem(SIGNATURE_KEY) || "{}") || {}; } catch { return {}; }
}
function signatureOf(runId) {
  if (!runId) return null;
  return signaturesAll()[runId] || null;
}
function rememberSignature(record) {
  if (!record || !record.run_id) return;
  const all = signaturesAll();
  all[record.run_id] = record;
  try { localStorage.setItem(SIGNATURE_KEY, JSON.stringify(all)); } catch {}
}

/* W-02：单需求反向追溯 —— 验收标准 / 设计决定 / 任务与证据，全部来自服务端数据。 */
function requirementTrace(reqId, runId, specVersion) {
  const detail = getResult() || {};
  const spec = currentSpecOf() || detail.spec || {};
  const refsOf = (row) => row.requirement_ids || row.requirement_refs || row.requirements || [];
  const relatedTasks = tasks().filter((row) => (row.requirement_refs || []).includes(reqId));
  if (runId && !fullReplay()) {
    const key = JSON.stringify([runId, reqId, specVersion]);
    if (S.traceResponse?.key !== key) {
      const response = {key};
      S.traceResponse = response;
      const query = new URLSearchParams({run_id: runId, requirement_id: reqId});
      getJson("/api/spec/trace?" + query).then((data) => {
        response.data = data;
      }).catch((error) => {
        response.error = errorMessage(error);
      }).finally(() => {
        if (S.traceResponse === response) render(true);
      });
    }
    if (!S.traceResponse.data) return {error: S.traceResponse.error, loading: !S.traceResponse.error};
    return {...S.traceResponse.data, tasks: relatedTasks};
  }
  return {
    requirement: ((detail.snapshot || {}).items || []).find((row) => row.id === reqId) || null,
    acceptance: (spec.acceptance || []).filter((row) => row.requirement_id === reqId || refsOf(row).includes(reqId)),
    decisions: (spec.decisions || []).filter((row) => refsOf(row).includes(reqId)),
    tasks: relatedTasks,
  };
}

/* Beta 入口 + T-ACC 体检单：读工作区里的 app_manifest.json / acceptance_report.json，缺了就优雅降级。 */
async function loadBetaArtifacts(force = false) {
  if (S.betaLoading || (S.betaLoaded && !force)) return;
  S.betaLoading = true;
  const generation = workspaceGeneration;
  const progress = S.progress;
  let control = null;
  try {
    try { control = await getJson("/api/tacc/report"); } catch { /* legacy server */ }
    const workspace = await getJson("/api/workspace");
    const files = (workspace && workspace.files) || [];
    const rootDir = typeof workspace?.root_dir === "string" ? workspace.root_dir.trim() : "";
    if (workspace && typeof workspace === "object") {
      S.workspace = workspace;
      S.workspaceRoot = rootDir;
      S.workspaceLoaded = true;
    }
    const has = (name) => files.some((row) => (row.path || "") === name || (row.path || "").split("/").pop() === name);
    let manifest = null;
    if (has("app_manifest.json")) {
      const body = await getJson("/api/file?path=" + encodeURIComponent("app_manifest.json"));
      try { manifest = JSON.parse(body.content); } catch { manifest = null; }
    }
    const reportPath = (manifest && manifest.verification && manifest.verification.acceptance_report_path)
      || "acceptance_report.json";
    let report = control?.report || null;
    if (!report && has(reportPath)) {
      const body = await getJson("/api/file?path=" + encodeURIComponent(reportPath));
      try { report = JSON.parse(body.content); } catch { report = null; }
    }
    /* T-ACC 的 Web 运行证据（HTTP 地址 + 浏览器截图）由 /api/tacc/evidence 读取 */
    let webEvidence = null;
    const evidenceRows = Array.isArray(report?.evidence) ? report.evidence : [];
    const webEntry = evidenceRows.find((row) => row && (row.kind === "web_evidence"
      || /(?:^|[\\/])web_evidence\.json$/i.test(String(row.path || ""))));
    if (webEntry && webEntry.path) {
      try {
        webEvidence = await getJson(`/api/tacc/evidence?path=${encodeURIComponent(webEntry.path)}`);
      } catch { webEvidence = null; }
    }
    S.beta = { manifest, report, pipeline: control?.pipeline, reportPath, files, rootDir, webEvidence, error: "" };
  } catch (error) {
    S.beta = { manifest: null, report: control?.report, pipeline: control?.pipeline, reportPath: "", files: [], webEvidence: null, error: errorMessage(error) };
  } finally {
    S.betaLoaded = generation === workspaceGeneration && progress?.status === S.progress?.status
      && progress?.done === S.progress?.done;
    if (!S.betaLoaded) S.beta = null;
    S.betaLoading = false;
    render(true);
  }
}

function betaCard() {
  if (!fullReplay() && !S.betaLoaded && !S.betaLoading) { loadBetaArtifacts(); }
  const beta = fullReplay() ? {} : (S.beta || {});
  const manifest = beta.manifest;
  const report = beta.report;
  const statusBadge = (status) => {
    const map = { passed: ["passed", "通过"], failed: ["failed", "未通过"], skipped: ["unverified", "跳过"] };
    const [cls, label] = map[status] || ["unverified", status || "未提供"];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  };
  const cmd = manifest?.entrypoint?.start_command;
  const cmdText = Array.isArray(cmd) ? cmd.join(" ") : (typeof cmd === "string" ? cmd : "");
  const examples = manifest?.entrypoint?.usage_examples || [];
  const journeys = Array.isArray(manifest?.user_journeys) ? manifest.user_journeys : [];
  const checks = Array.isArray(report?.checks) ? report.checks : [];
  const passCount = checks.filter((row) => row.status === "passed").length;
  const failCount = checks.filter((row) => row.status === "failed").length;
  const head = `<header><h3>${icon("rocket")}Beta 上手 + T-ACC 体检单</h3><span class="grow"></span>
      ${report?.status ? statusBadge(report.status) : '<span class="badge unverified">体检单未提供</span>'}
      ${beta.pipeline?.attempt ? `<span class="muted">第 ${esc(beta.pipeline.attempt)} 次验收</span>` : ""}
      <button class="btn ghost small" data-beta-reload ${fullReplay() ? "disabled" : ""} title="重新读取 app_manifest.json 与体检单">${icon("refresh")}刷新</button>
      <button class="btn ghost small" data-repair-request ${fullReplay() ? "disabled" : ""}>定向返修单</button></header>`;
  if (!manifest && !report) {
    return `<section class="card beta-card">${head}<div class="body">
      <p class="muted">未提供：工作区里还没有 app_manifest.json / acceptance_report.json（老存档或尚未跑 T-ACC）。该区域优雅降级，不影响交付操作。</p>
      <div class="delivery-verify-grid" style="margin-top:12px">
        <div class="delivery-verify-step"><span class="step-no">1</span><div><b>先运行成品</b><p>根据 app_manifest.json 的启动命令或 README 启动成品。</p></div></div>
        <div class="delivery-verify-step"><span class="step-no">2</span><div><b>执行 T-ACC 验收</b><p>验收完成后会生成 acceptance_report.json，列出功能、G1、防套壳、覆盖等检查项。</p></div></div>
        <div class="delivery-verify-step"><span class="step-no">3</span><div><b>回填并刷新</b><p>生成报告后点击「刷新」，这里会展示每项结论与失败原因。</p></div></div>
      </div>
      ${beta.error ? `<p class="muted">读取失败：${esc(beta.error)}</p>` : ""}</div></section>`;
  }
  const stageLabel = manifest?.stage === "verified" ? "已验收 (verified)"
    : manifest?.stage === "draft" ? "草稿 (draft)" : (manifest?.stage || "");
  const rawCheck = manifest?.functional_check?.command;
  const testCmd = Array.isArray(rawCheck) ? rawCheck.join(" ") : (typeof rawCheck === "string" ? rawCheck.trim() : "");
  const manifestBlock = manifest ? `<div class="body">
      <p class="beta-title-row"><b>${esc(manifest.app_name || "未提供名称")}</b>
        <span class="badge kind">${esc(manifest.app_type || "未提供形态")}</span>
        <span class="muted">${esc(stageLabel)}${manifest.manifest_id ? " · " + esc(manifest.manifest_id) : ""}</span></p>
      <p class="muted">${esc(manifest.summary || "")}</p>
      <div class="delivery-verify-grid" style="margin:12px 0 14px">
        <div class="delivery-verify-step"><span class="step-no">1</span><div><b>进入成品目录</b><p>${esc(deliveryWorkspaceRoot() || "下载并解压交付压缩包")}</p></div></div>
        <div class="delivery-verify-step"><span class="step-no">2</span><div><b>启动成品</b><p>执行下方启动命令，按使用示例或试玩剧本逐项核对。</p></div></div>
        <div class="delivery-verify-step"><span class="step-no">3</span><div><b>运行自动化检验</b><p>${testCmd ? "执行检验命令，或直接查看下方 T-ACC 检查项。" : "查看下方 T-ACC 报告中的功能、G1、覆盖与防套壳检查项。"}</p></div></div>
      </div>
      ${cmdText ? `<div class="sect"><div class="st">启动命令</div>
        <div class="copy-row"><code class="mono" data-copy-source>${esc(cmdText)}</code>
        <button class="btn ghost small" data-copy="${esc(cmdText)}">复制</button></div>
        ${manifest.entrypoint?.path ? `<p class="muted">主入口：<span class="mono">${esc(manifest.entrypoint.path)}</span>${manifest.entrypoint.readme_path ? " · README：" + esc(manifest.entrypoint.readme_path) : ""}</p>` : ""}</div>`
        : `<p class="muted">启动命令未提供</p>`}
      ${testCmd ? `<div class="sect"><div class="st">自动化检验命令</div>
        <div class="copy-row"><code class="mono" data-copy-source>${esc(testCmd)}</code>
        <button class="btn ghost small" data-copy="${esc(testCmd)}">复制</button></div></div>` : ""}
      ${examples.length ? `<div class="sect"><div class="st">使用示例</div>
        <ul class="claim-list beta-examples">${examples.map((row) => `<li><span class="mono">${esc(row)}</span>
          <button class="btn ghost small" data-copy="${esc(row)}">复制</button></li>`).join("")}</ul></div>` : ""}
      ${journeys.length ? `<div class="sect"><div class="st">试玩剧本</div>
        <ul class="claim-list">${journeys.map((row) => `<li><b>${esc(row.title || row.journey_id || "")}</b>
          <span class="muted">${(row.steps || []).map(esc).join(" → ")}</span>
          ${row.expected_outcome ? `<div class="muted">预期：${esc(row.expected_outcome)}</div>` : ""}</li>`).join("")}</ul></div>` : ""}
    </div>` : `<div class="body"><p class="muted">app_manifest.json 未提供，只展示体检单。</p></div>`;
  const reportBlock = report ? `<div class="body flush">
      <div class="body" style="padding-bottom:8px"><div class="delivery-report-summary">
        <span class="muted">检查项：<b>${checks.length}</b></span>
        <span class="badge passed">通过 ${passCount}</span>
        ${failCount ? `<span class="badge failed">未通过 ${failCount}</span>` : ""}
        ${report.attempt_id ? `<span class="muted mono">attempt ${esc(report.attempt_id)}</span>` : ""}
        ${report.coverage ? `<span class="muted">覆盖：${esc(typeof report.coverage === "object" ? (report.coverage.requirements ?? report.coverage.core_acceptance_ids?.length ?? "已提供") : report.coverage)}</span>` : ""}
      </div></div>
      <div class="table-scroll"><table class="grid delivery-report-checks"><thead><tr><th>检查项</th><th>结论</th><th>说明</th><th>证据</th></tr></thead><tbody>
        ${checks.map((row) => `<tr><td class="mono">${esc(row.id || "—")}</td>
          <td>${statusBadge(row.status)}</td><td>${esc(row.message || "")}</td>
          <td class="mono">${esc(row.evidence || "—")}</td></tr>`).join("")}
      </tbody></table></div>
      ${(report.failures || []).length ? `<div class="body"><p class="muted">失败项：${report.failures.map((row) => esc(row.message || row.code || "")).join("；")}</p></div>` : ""}
    </div>` : `<div class="body"><p class="muted">acceptance_report.json 未提供（${esc(beta.reportPath || "acceptance_report.json")}）。</p></div>`;
  return `<section class="card beta-card">${head}${manifestBlock}${reportBlock}</section>`;
}

async function submitRepairRequest() {
  openModal({
    title: "定向返修单",
    hint: "把问题写给产线：会作为 change 事件记录，并在有失败任务时重新打开对应任务。",
    needReason: true, requireText: true, reasonLabel: "返修原因（必填）",
    onOk: async (reason) => {
      const failed = tasks().filter((row) => row.status === "failed").map((row) => row.task_id);
      try {
        await postJson("/api/events", {
          type: "change", change_id: `CR-REPAIR-${Date.now()}`, reason, summary: reason, change_type: "repair",
          reopen: failed, actor: "human:web",
        });
        toast(failed.length ? `返修单已提交，已重开 ${failed.length} 个失败任务` : "返修单已提交（当前没有失败任务）", "ok");
        await pollProgress();
      } catch (error) {
        toast(`定向返修接口不可用：${errorMessage(error)}`, "error");
        throw error;
      }
    },
  });
}

/* NEW-01：一键跳过非阻断待答（逐条提交 skip，blocking 项不允许跳过）。 */
async function skipOptionalPending() {
  if (!S.job || !Array.isArray(S.job.pending_questions)) return;
  const optional = S.job.pending_questions.filter((row) => row && row.id && !row.blocking);
  if (!optional.length) { toast("没有可跳过的非阻断项", "warn"); return; }
  let ok = 0;
  const failures = [];
  for (const row of optional) {
    try {
      const res = await postJson("/api/job/answer", {
        job_id: S.job.id, question_id: row.id, answer: "跳过（非阻断项，稍后可在需求侧补答）",
        skip: true, expected_state_version: S.job.state_version, actor: "human:web",
      });
      if (res && res.job) S.job = { ...S.job, ...res.job };
      ok += 1;
    } catch (error) {
      const code = errorCode(error);
      if (code === "QUESTION_ALREADY_ANSWERED" || code === "STALE_STATE" || code === "STALE_QUESTION") { ok += 1; continue; }
      failures.push(`${row.id}：${errorMessage(error)}`);
    }
  }
  const remaining = (S.job.pending_questions || []).filter((row) => row && row.id && row.blocking);
  S.job = {
    ...S.job,
    pending_questions: remaining,
    ...(remaining.length === 0 && ["awaiting_human", "waiting_answers"].includes(S.job.state)
      ? { state: "running" } : {}),
  };
  render();
  if (failures.length) {
    toast(`跳过失败：${failures.slice(0, 3).join("；")}`, "error");
  } else {
    toast(`已跳过 ${ok} 项非阻断待答，阻断项仍需处理`, "ok");
  }
  await loadJob(true);
}

/* ---------------------------------------------------------------- 3. 接口层 */
let projectContextSyncing = false;

function shouldAttachProjectHeaders(path, method, options) {
  if (options && options.skipProjectHeaders) return false;
  const upper = String(method || "GET").toUpperCase();
  if (upper === "GET" || upper === "HEAD" || upper === "OPTIONS") return false;
  if (!S.activeProjectId || S.activeEpoch == null) return false;
  if (path === "/api/projects" || /\/api\/projects\/[^/]+\/switch(?:\?|$)/.test(path)) return false;
  return true;
}

async function api(path, options) {
  const opts = Object.assign({}, options || {});
  const headers = Object.assign({ Accept: "application/json" }, opts.headers || {});
  if (shouldAttachProjectHeaders(path, opts.method, opts)) {
    if (!headers["X-IdeaFlow-Project"]) headers["X-IdeaFlow-Project"] = String(S.activeProjectId);
    if (!headers["X-IdeaFlow-Epoch"]) headers["X-IdeaFlow-Epoch"] = String(S.activeEpoch);
  }
  opts.headers = headers;
  delete opts.skipProjectHeaders;
  const response = await fetch(path, opts);
  const text = await response.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch { body = { raw: text }; }
  if (!response.ok) {
    const rawErr = body && body.error;
    const errObj = rawErr && typeof rawErr === "object" ? rawErr : null;
    const code = errObj
      ? (typeof errObj.code === "string" ? errObj.code : "")
      : (typeof rawErr === "string" ? rawErr : "");
    const message = (body && typeof body.message === "string" && body.message)
      || (errObj && typeof errObj.message === "string" && errObj.message)
      || (typeof rawErr === "string" && rawErr)
      || code
      || `HTTP ${response.status}`;
    if (response.status === 409 && code === "PROJECT_CONTEXT_CHANGED") {
      if (errObj && errObj.active_project_id) S.activeProjectId = errObj.active_project_id;
      if (errObj && errObj.active_epoch != null) S.activeEpoch = errObj.active_epoch;
      toast("当前活跃工程已在其他窗口切换或回退，正在同步最新状态…", "warn");
      void syncProjectContext({ forceReload: true, silent: true });
    }
    const error = new Error(message);
    error.status = response.status;
    error.body = body;
    error.code = code;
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

/* 两个后端模块的错误体形状不同：需求模块是 {error:{code,message}}，编排模块是 {error:"CODE"}。
   在这里统一取一次，调用处不用各写一遍兼容。 */
function errorCode(error) {
  if (!error) return "";
  if (typeof error.code === "string") return error.code;
  return (error.code && error.code.code) || "";
}
function errorMessage(error) {
  if (!error) return "操作失败";
  const nested = error.body && error.body.error;
  if (nested && typeof nested === "object" && nested.message) return nested.message;
  if (typeof error.message === "string" && error.message && !error.message.startsWith("[object"))
    return error.message;
  return "操作失败";
}

function setError(channel, error) {
  S.errors[channel] = error ? { at: Date.now(), status: error.status || 0,
    code: error.code || "", message: error.message } : null;
}

let workspaceGeneration = 0;
let switchingSave = false;
let pollAbortController = null;
let writerActiveRetryCount = 0;
let writerActiveRetryTimer = null;
const WRITER_ACTIVE_RETRY_MAX = 3;

function clearWriterActiveRetry() {
  if (writerActiveRetryTimer != null) {
    clearTimeout(writerActiveRetryTimer);
    writerActiveRetryTimer = null;
  }
}

function abortActivePolls() {
  if (pollAbortController) {
    try { pollAbortController.abort(); } catch {}
    pollAbortController = null;
  }
}

function beginWorkspaceTransition() {
  workspaceGeneration += 1;
  abortActivePolls();
  clearWriterActiveRetry();
  writerActiveRetryCount = 0;
}

function endWorkspaceTransition() {
  workspaceGeneration += 1;
}

async function pollProgress(opts = null) {
  const allowDuringSwitch = Boolean(opts && opts.allowDuringSwitch);
  if ((!allowDuringSwitch && (switchingSave || projectContextSyncing)) || specHandoffBusy) return;
  const generation = workspaceGeneration;
  if (S.mode === "replay") return;   // 回放时暂停实时轮询，退出后从最后 seq 继续增量（文档 5.2）
  const ctrl = (typeof AbortController === "function") ? new AbortController() : null;
  if (ctrl) pollAbortController = ctrl;
  try {
    const data = await api(`/api/progress?since=${S.cursor}&limit=200`, ctrl ? { signal: ctrl.signal } : undefined);
    if (generation !== workspaceGeneration) return;
    if (!allowDuringSwitch && switchingSave) return;
    if (S.mode === "replay") return;
    writerActiveRetryCount = 0;
    clearWriterActiveRetry();
    const incomingRun = String(data.run_id || data.instance_id || "");
    if (incomingRun && S.progressRun && incomingRun !== S.progressRun) {
      /* 新运行复用同一工作区时序号会从头开始：清空旧运行事件并从 seq 0 重新拉取 */
      S.events = [];
      S.cursor = 0;
      S.progressRun = incomingRun;
      return pollProgress(opts);
    }
    if (incomingRun && !S.progressRun) S.progressRun = incomingRun;
    if (S.progress?.status !== data.status || S.progress?.done !== data.done) {
      S.betaLoaded = false;
      S.beta = null;
      S.verifyLogs = null;
    }
    const prevProjectId = S.activeProjectId;
    const prevEpoch = S.activeEpoch;
    if (data.project_id) S.activeProjectId = data.project_id;
    if (data.active_epoch != null) S.activeEpoch = data.active_epoch;
    if (data.lifecycle) S.projectLifecycle = data.lifecycle;
    if (Array.isArray(S.projects) && S.activeProjectId && data.lifecycle) {
      const curProj = S.projects.find((row) => row && row.project_id === S.activeProjectId);
      if (curProj && curProj.lifecycle !== data.lifecycle) {
        curProj.lifecycle = data.lifecycle;
      }
    }
    if ((prevProjectId && data.project_id && prevProjectId !== data.project_id)
        || (prevEpoch != null && data.active_epoch != null && prevEpoch !== data.active_epoch)) {
      S.progress = data;
      void syncProjectContext({ forceReload: true, silent: true });
      return;
    }
    S.progress = data;
    if (data.spec) void ensureLiveSpec(data.spec);
    else { S.liveSpec = null; S.liveSpecKey = ""; }
    if (["completed", "blocked", "aborted"].includes(data.status)) void loadSummary();
    S.lastSync = Date.now();
    S.staleMs = 0;
    setError("progress", null);
    const doneCount = Array.isArray(data.tasks) ? data.tasks.filter((t) => t.status === "done").length : 0;
    const workspaceKey = `${doneCount}:${data.generated_file_count ?? ""}:${data.failed ?? 0}`;
    if (workspaceKey !== (S.lastWorkspaceKey || "") || doneCount !== (S.lastDoneCount || 0)) {
      S.lastDoneCount = doneCount;
      S.lastWorkspaceKey = workspaceKey;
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
    if (S.view === "records" && !S.recordsLoading && Date.now() - (S.recordsAt || 0) > 3000) {
      void loadRecords(true);
    }
    renderAuto();
  } catch (error) {
    if (error && error.name === "AbortError") return;
    if (generation !== workspaceGeneration) return;
    if (error && error.status === 409 && errorCode(error) === "CHANGE_WRITER_ACTIVE") {
      if (switchingSave) return;
      if (writerActiveRetryCount < WRITER_ACTIVE_RETRY_MAX) {
        writerActiveRetryCount += 1;
        clearWriterActiveRetry();
        const delayMs = 400 * writerActiveRetryCount;
        void syncProjectContext({ forceReload: true, silent: false });
        writerActiveRetryTimer = setTimeout(() => {
          writerActiveRetryTimer = null;
          void pollProgress();
        }, delayMs);
        return;
      }
    }
    setError("progress", error);
    renderAuto();
  } finally {
    if (ctrl && pollAbortController === ctrl) pollAbortController = null;
  }
}

let jobLoading = false;
/* 需求 job 的 live_progress.phase 上一次观察值：只在阶段真正推进时跟随，不抢用户手动打开的页面 */
let reqPhaseWatch = { jobId: "", stage: "" };
function advanceReqPhaseWatch(job, view, stage) {
  /* 手动导航优先：需求阶段推进只更新状态，不自动切换页面。 */
  return "";
}
function isExplicitEntry2Import(progress = null, proj = null) {
  const p = progress || (typeof viewState === "function" ? viewState() : null) || {};
  const project = proj || (typeof activeProject === "function" ? activeProject() : null);
  const prov = p.import_provenance || project?.import_provenance || null;
  if (!prov || typeof prov !== "object") return false;
  const src = String(prov.source || prov.entry || prov.mode || prov.kind || "").trim().toLowerCase();
  return prov.direct_import === true || ["entry2_import", "entry2", "direct_import"].includes(src);
}

function projectReqRunId(progress = null, proj = null) {
  const p = progress || (typeof viewState === "function" ? viewState() : null) || {};
  const project = proj || (typeof activeProject === "function" ? activeProject() : null);
  const direct = String(project?.req_run_id || "").trim();
  if (direct) return direct;
  const list = Array.isArray(project?.req_run_ids)
    ? project.req_run_ids.map((v) => String(v || "").trim()).filter(Boolean)
    : [];
  if (list.length) return list[list.length - 1];
  const fromProgress = String(p.req_run_id || "").trim();
  if (fromProgress) return fromProgress;
  return "";
}

function isDeliveryWaitingOn(waiting) {
  if (!waiting || typeof waiting !== "object") return false;
  const gt = String(waiting.gate_type || "").trim();
  const obj = String(waiting.object_id || "").trim();
  if (gt === "delivery_confirm" || gt === "baseline_approval" || gt.startsWith("t_acc_") || gt.startsWith("final_review")) return true;
  if (/^(T-ACC(?:$|-R)|FR-R)/i.test(obj)) return true;
  return false;
}

async function loadJob(force = true, opts = null) {
  const allowDuringSwitch = Boolean(opts && opts.allowDuringSwitch);
  if (S.mode === "replay" || (!allowDuringSwitch && (switchingSave || projectContextSyncing)) || (jobLoading && !force)) return;
  const generation = workspaceGeneration;
  const paint = force ? () => render() : renderAuto;
  const urlRunId = runIdFromUrl();
  const proj = typeof activeProject === "function" ? activeProject() : null;
  const projRunId = isExplicitEntry2Import(S.progress, proj) ? "" : projectReqRunId(S.progress, proj);
  const jobId = jobIdFromUrl();
  const runId = S.jobId ? "" : (urlRunId || (!jobId ? projRunId : ""));
  if (runId) {
    if (!force && ((S.runDetail && S.runDetail.id === runId) || S.missingRunId === runId)) return;
    /* 历史运行：/api/run 返回 {id, flow, board, consensus_matrix, spec, audit, snapshot, features, events} */
    jobLoading = true;
    try {
      const detail = await getJson(`/api/run?id=${encodeURIComponent(runId)}`);
      if (generation !== workspaceGeneration || S.mode === "replay") return;
      restoredFromStorage = false;
      S.runDetail = detail;
      S.missingRunId = "";
      setError("job", null);
    } catch (error) {
      if (generation === workspaceGeneration) {
        if (error.status === 404) S.missingRunId = runId;
        if (error.status === 404 && restoredFromStorage) {
          restoredFromStorage = false;
          clearRunContext({ clearUrl: true, clearJob: false, clearRun: true });
          S.runDetail = null;
          setError("job", null);
        } else if (error.status === 404 && S.runDetail && S.runDetail.id === runId) {
          setError("job", null);
        } else if (error.status === 404 && !urlRunId && runId === projRunId) {
          setError("job", null);
        } else {
          setError("job", error);
        }
      }
    } finally {
      if (generation === workspaceGeneration) jobLoading = false;
    }
    paint();
    return;
  }
  if (!jobId) { S.jobId = ""; S.job = null; S.jobResult = null; paint(); return; }
  /* Job 终态且运行详情已就绪后停止重复读取。 */
  const alreadyTerminal = S.job && S.job.id === jobId
    && ["done", "error"].includes(S.job.state)
    && (S.job.state === "error"
      ? (!S.job.run_id || Boolean(S.runDetail && S.runDetail.id === S.job.run_id))
      : Boolean(S.jobResult && S.jobResult.run_id && S.runDetail && S.runDetail.id === S.jobResult.run_id));
  if (!force && (S.job?.detached || alreadyTerminal)) return;
  const wasPaused = S.job?.id === jobId && S.job.state === "awaiting_human";
  jobLoading = true;
  try {
    const data = await getJson(`/api/job?id=${encodeURIComponent(jobId)}`);
    if (generation !== workspaceGeneration || S.mode === "replay") return;
    restoredFromStorage = false;
    S.job = (data && data.job) || null;
    S.jobId = (S.job && S.job.id) || jobId;
    S.jobResult = (S.job && (S.job.result || S.job.live_result)) || null;
    setError("job", null);
    /* 页面不会随轮询自动跳转；阶段推进只更新状态，用户点页签或左侧导航才切换。 */
    /* 运行中使用任务提供的讨论和产物，完成后读取完整运行详情。 */
    const livePartial = Boolean(S.jobResult && S.jobResult === S.job?.live_result);
    const doneRunId = !livePartial && S.jobResult && S.jobResult.run_id;
    if (doneRunId) {
      try {
        const detail = await getJson(`/api/run?id=${encodeURIComponent(doneRunId)}`);
        if (generation !== workspaceGeneration || S.mode === "replay") return;
        S.runDetail = detail;
      } catch (error) {
        setError("run", error);
      }
      paint();
      return;
    }
    const errorRunId = S.job && S.job.state === "error" && S.job.run_id
      && !(S.runDetail && S.runDetail.id === S.job.run_id) ? S.job.run_id : "";
    if (errorRunId) {
      try {
        const detail = await getJson(`/api/run?id=${encodeURIComponent(errorRunId)}`);
        if (generation !== workspaceGeneration || S.mode === "replay") return;
        S.runDetail = detail;
        setError("run", null);
      } catch (error) {
        if (generation === workspaceGeneration) setError("run", error);
      }
      paint();
      return;
    }
  } catch (error) {
    if (generation === workspaceGeneration) {
      if (error.status === 404 && S.job?.restored_snapshot) {
        S.job.detached = true;
        toast("当前需求任务已不在服务中，已显示存档时的需求进度", "warn");
        setError("job", error);
      } else if (error.status === 404 && (urlRunId || projRunId)) {
        const fallbackRunId = urlRunId || projRunId;
        restoredFromStorage = false;
        clearRunContext({ clearUrl: true, clearJob: true, clearRun: false });
        S.jobId = "";
        S.job = null;
        S.jobResult = null;
        if (!S.runDetail || S.runDetail.id !== fallbackRunId) {
          try {
            const detail = await getJson(`/api/run?id=${encodeURIComponent(fallbackRunId)}`);
            if (generation !== workspaceGeneration || S.mode === "replay") return;
            S.runDetail = detail;
            S.missingRunId = "";
          } catch (runErr) {
            if (generation === workspaceGeneration && runErr.status === 404) {
              S.missingRunId = fallbackRunId;
            }
          }
        }
        setError("job", null);
      } else if (error.status === 404 && restoredFromStorage) {
        restoredFromStorage = false;
        clearRunContext({ clearUrl: true, clearJob: true, clearRun: false });
        S.jobId = "";
        S.job = null;
        S.jobResult = null;
        setError("job", null);
      } else if (error.status === 404 && ["interrupted", "paused"].includes(projectLifecycleOf())) {
        clearRunContext({ clearUrl: true, clearJob: true, clearRun: false });
        S.jobId = "";
        S.job = null;
        S.jobResult = null;
        setError("job", null);
      } else {
        setError("job", error);
      }
    }
  } finally {
    if (generation === workspaceGeneration) jobLoading = false;
  }
  paint();
}

function currentHandoffBinding(runId, spec, confirmed) {
  return {
    projectId: S.activeProjectId || "",
    projectEpoch: S.activeEpoch == null ? null : S.activeEpoch,
    generation: workspaceGeneration,
    runId: runId || runIdOf() || "",
    specId: (confirmed && confirmed.spec_id) || spec?.spec_id || "",
    specVersion: confirmed && confirmed.version != null ? confirmed.version : (spec?.version == null ? null : spec?.version),
    specHash: (confirmed && confirmed.hash) || spec?.hash || "",
    attempt: `PA-${Date.now()}-${++planAttemptSeq}`,
  };
}

function handoffTrackCurrent(track) {
  if (!track) return false;
  if (track.generation != null && track.generation !== workspaceGeneration) return false;
  if (track.projectId && (S.activeProjectId || "") && track.projectId !== S.activeProjectId) return false;
  if (track.projectEpoch != null && S.activeEpoch != null && track.projectEpoch !== S.activeEpoch) return false;
  if (track.runId && runIdOf() && track.runId !== runIdOf()) return false;
  return true;
}

function planGenerationOf() {
  const p = viewState() || {};
  const pg = p.plan_generation || null;
  return pg && typeof pg === "object" ? pg : null;
}

function planFailureInfo() {
  const pg = planGenerationOf();
  if (pg && pg.status === "failed") {
    const meta = pg.request_meta || {};
    const runId = runIdOf();
    const runMatches = !meta.run_id || !runId || meta.run_id === runId;
    const projectMatches = !meta.project_id || !S.activeProjectId || meta.project_id === S.activeProjectId;
    const spec = currentSpecOf();
    const specMatches = !spec || !meta.spec_id || !spec.spec_id || meta.spec_id === spec.spec_id;
    if (runMatches && projectMatches && specMatches) {
      const attempts = Array.isArray(pg.attempts) ? pg.attempts : [];
      const lastErrors = attempts.flatMap((row) => (Array.isArray(row.errors) ? row.errors : [])).filter(Boolean);
      return {
        failed: true, source: "backend",
        error: pg.error || lastErrors.join("；") || "计划生成失败",
        errorCode: "", attempts, attemptId: meta.attempt || "", raw: pg,
      };
    }
  }
  if (handoffTrack && handoffTrack.stage === "error" && handoffTrackCurrent(handoffTrack)) {
    return {
      failed: true, source: "client",
      error: handoffTrack.error || "计划提交失败",
      errorCode: handoffTrack.errorCode || "", attempts: [],
      attemptId: handoffTrack.attempt || "", raw: handoffTrack,
    };
  }
  return { failed: false };
}

async function requestPlanStart(binding, runId, useLiveModel) {
  const buildHeaders = (epochOverride) => {
    const headers = {
      "X-IdeaFlow-Run-Id": encodeURIComponent(binding.runId || runId || ""),
      "X-IdeaFlow-Spec-Id": binding.specId || "",
      "X-IdeaFlow-Spec-Version": binding.specVersion == null ? "" : String(binding.specVersion),
      "X-IdeaFlow-Spec-Hash": binding.specHash || "",
      "X-IdeaFlow-Plan-Attempt": binding.attempt || "",
    };
    if (binding.projectId) headers["X-IdeaFlow-Project"] = String(binding.projectId);
    const epoch = epochOverride != null ? epochOverride : binding.projectEpoch;
    if (epoch != null) headers["X-IdeaFlow-Epoch"] = String(epoch);
    return headers;
  };
  const url = `/api/start-from-run?run_id=${encodeURIComponent(runId)}&codegen=${useLiveModel ? "on" : "off"}`;
  try {
    return await api(url, { method: "GET", headers: buildHeaders() });
  } catch (error) {
    const msg = String(error?.message || "");
    const pid = binding.projectId || (S.progress && (S.progress.project_id || S.progress.active_project_id)) || "";
    if (pid && (error?.status === 409 || msg.includes("请先恢复工程")) && msg.includes("请先恢复工程")) {
      toast("工程重启后处于暂停状态，正在自动恢复并提交计划…", "ok");
      const resumed = await postJson(`/api/projects/${encodeURIComponent(pid)}/resume`, {});
      const nextEpoch = resumed && resumed.active_epoch != null ? resumed.active_epoch : binding.projectEpoch;
      return await api(url, { method: "GET", headers: buildHeaders(nextEpoch) });
    }
    throw error;
  }
}

function confirmSpecAndSubmit() {
  if (S.mode !== "live" || specHandoffBusy || !specHumanGate().ready) return;
  const runId = runIdOf();
  const spec = currentSpecOf();
  const generation = workspaceGeneration;
  const previousSignature = signatureOf(runId);
  openModal({
    title: "确认规格并提交编排器（签核）",
    hint: "请核对当前规格、验收项与未决事项。确认需要填写真实确认人姓名，签核时间与版本会记录在规格页。",
    requireText: true,
    textLabel: "确认人姓名（真实签字，必填）",
    textValue: previousSignature ? previousSignature.signer : "",
    requireReason: false,
    reasonLabel: "备注（可选）",
    onOk: async (reason, signerRaw) => {
      const signer = String(signerRaw || "").trim();
      if (!signer) throw new Error("请填写真实确认人姓名");
      if (specHandoffBusy || generation !== workspaceGeneration || runId !== runIdOf() ||
          S.mode !== "live" || !specHumanGate().ready || spec.hash !== currentSpecOf()?.hash)
        throw new Error("当前规格已变化，请重新核对");
      specHandoffBusy = true;
      S.handoffError = "";
      handoffTrack = {
        startedAt: Date.now(), stage: "confirm", done: false, error: "", errorCode: "",
        ...currentHandoffBinding(runId, spec, null),
        baseInstance: (S.progress && S.progress.instance_id) || "",
        basePlanId: (S.progress && S.progress.plan_id) || "",
      };
      render(true);
      /* 每秒刷新一次计时与分步状态（后端 start 是同步长调用，只能靠轮询看到阶段） */
      const ticker = setInterval(() => {
        if (!handoffTrack) return;
        const el = $("#handoffElapsed");
        if (el && handoffTrack.stage !== "error" && handoffTrack.stage !== "ready") {
          const sec = Math.max(0, Math.round((Date.now() - handoffTrack.startedAt) / 1000));
          el.textContent = `${sec}s${sec > 90 ? " · 较慢，请稍候" : ""}`;
        }
      }, 1000);
      try {
        const confirmed = await postJson("/api/spec/confirm", {
          run_id: runId, actor: `human:${signer}`, reason: reason || `人工核对确认（${signer}）`
        });
        rememberSignature({
          run_id: runId, signer,
          spec_id: confirmed.spec_id || (currentSpecOf() || {}).spec_id || "",
          version: confirmed.version, at: new Date().toISOString(),
        });
        if (generation !== workspaceGeneration || runId !== runIdOf())
          throw new Error("当前运行已切换，请重新核对");
        const edition = {status: confirmed.status, version: confirmed.version, hash: confirmed.hash || spec.hash};
        if (S.runDetail?.spec) Object.assign(S.runDetail.spec, edition);
        if (S.jobResult?.spec) Object.assign(S.jobResult.spec, edition);
        /* 规格确认已成事实：先关弹窗、就地渲染「已确认」，再等计划生成 */
        const binding = currentHandoffBinding(runId, currentSpecOf() || spec, {
          spec_id: confirmed.spec_id || spec.spec_id,
          version: confirmed.version,
          hash: confirmed.hash || spec.hash,
        });
        Object.assign(handoffTrack, binding, {stage: "start"});
        closeModal();
        render(true);
        toast("规格已确认，正在生成任务计划…", "ok");
        const useLiveModel = orchBackend === "cli" ||
          (S.job ? Boolean(S.job.live) : Number(S.runDetail?.flow?.ai_calls || 0) > 0);
        await requestPlanStart(binding, runId, useLiveModel);
        if (!handoffTrackCurrent(handoffTrack)) return;
        await pollProgress();
        if (!handoffTrackCurrent(handoffTrack)) return;
        handoffTrack.stage = "ready";
        render(true);
        selectStage("plan");
        toast("规格已确认，任务计划等待审批", "ok");
        const track = handoffTrack;
        setTimeout(() => { if (handoffTrack === track) { handoffTrack = null; render(true); } }, 6000);
      } catch (error) {
        specHandoffBusy = false;
        const track = handoffTrack;
        const current = track && handoffTrackCurrent(track);
        const code = errorCode(error) || (typeof error?.code === "string" ? error.code : "");
        if (current) {
          S.handoffError = code;
          track.error = handoffErrorText(error);
          track.errorCode = code;
          track.stage = "error";
        }
        if (current) {
          try { await pollProgress(); } catch { /* 保留本地错误，等待恢复 */ }
          if (handoffTrack === track && handoffTrackCurrent(track)) {
            const failure = planFailureInfo();
            if (failure.failed && failure.source === "backend" && failure.error) track.error = failure.error;
          }
        }
        render(true);
        throw error;
      } finally {
        clearInterval(ticker);
        specHandoffBusy = false;
      }
    }
  });
}

async function submitConfirmedSpecToOrchestrator(forceRecover = false) {
  const gate = specHumanGate();
  const failure = planFailureInfo();
  if (S.mode !== "live" || specHandoffBusy || (!gate.canSubmit && !(forceRecover && failure.failed))) return;
  const runId = runIdOf();
  if (!runId) return;
  const spec = currentSpecOf() || {};
  const generation = workspaceGeneration;
  const binding = currentHandoffBinding(runId, spec, spec.status === "confirmed" ? spec : null);
  specHandoffBusy = true;
  S.handoffError = "";
  handoffTrack = {
    startedAt: Date.now(), stage: "start", done: false, error: "", errorCode: "",
    ...binding,
    baseInstance: (S.progress && S.progress.instance_id) || "",
    basePlanId: (S.progress && S.progress.plan_id) || "",
  };
  render(true);
  toast("规格已确认，正在提交编排器并生成任务计划…", "ok");
  const ticker = setInterval(() => {
    if (!handoffTrack) return;
    const el = $("#handoffElapsed");
    if (el && handoffTrack.stage !== "error" && handoffTrack.stage !== "ready") {
      const sec = Math.max(0, Math.round((Date.now() - handoffTrack.startedAt) / 1000));
      el.textContent = `${sec}s${sec > 90 ? " · 较慢，请稍候" : ""}`;
    }
  }, 1000);
  try {
    const useLiveModel = orchBackend === "cli" ||
      (S.job ? Boolean(S.job.live) : Number(S.runDetail?.flow?.ai_calls || 0) > 0);
    await requestPlanStart(binding, runId, useLiveModel);
    if (generation !== workspaceGeneration || runId !== runIdOf() || !handoffTrackCurrent(handoffTrack)) return;
    await pollProgress();
    if (generation !== workspaceGeneration || runId !== runIdOf() || !handoffTrackCurrent(handoffTrack)) return;
    handoffTrack.stage = "ready";
    render(true);
    selectStage("plan");
    toast("已提交编排器，任务计划等待审批", "ok");
    const track = handoffTrack;
    setTimeout(() => { if (handoffTrack === track) { handoffTrack = null; render(true); } }, 6000);
  } catch (error) {
    specHandoffBusy = false;
    const track = handoffTrack;
    const current = track && handoffTrackCurrent(track);
    const code = errorCode(error) || (typeof error?.code === "string" ? error.code : "");
    if (current) {
      S.handoffError = code;
      track.error = handoffErrorText(error);
      track.errorCode = code;
      track.stage = "error";
    }
    if (current) {
      try { await pollProgress(); } catch { /* 保留本地错误，等待恢复 */ }
      if (handoffTrack === track && handoffTrackCurrent(track)) {
        const backend = planFailureInfo();
        if (backend.failed && backend.source === "backend" && backend.error) track.error = backend.error;
      }
      toast(handoffErrorText(error), "error");
    }
    render(true);
  } finally {
    clearInterval(ticker);
    specHandoffBusy = false;
  }
}

function recoverPlanGeneration() {
  if (S.mode !== "live" || specHandoffBusy) return;
  if (!currentSpecOf()) { toast("当前没有可恢复的已确认规格", "error"); return; }
  S.handoffError = "";
  return submitConfirmedSpecToOrchestrator(true);
}

/* 分步进度：需求已发布 → 规格已确认 → 计划生成 → 依赖分析 → 等待审批 */
function handoffSteps() {
  const p = viewState() || {};
  const failure = planFailureInfo();
  const pg = planGenerationOf();
  const track = handoffTrack && handoffTrackCurrent(handoffTrack) ? handoffTrack : null;
  /* 新实例或新计划才算「本轮进度」：编排器重启后实例号可能不变，需靠 plan_id 兜底 */
  const fresh = Boolean(
    (p.instance_id && p.instance_id !== track?.baseInstance)
    || (p.plan_id && p.plan_id !== track?.basePlanId));
  const spec = currentSpecOf() || {};
  const requirementPublished = Boolean(spec.spec_id || viewRunDetail()?.id
    || (S.job && S.job.state === "done") || p.spec?.spec_id);
  const specConfirmed = Boolean(spec.status === "confirmed" || p.spec?.status === "confirmed"
    || (track && ["start", "ready"].includes(track.stage)));
  const planGenerated = !failure.failed && fresh && Boolean(p.plan_id) && Number(p.total || 0) > 0;
  const planActive = !failure.failed && !planGenerated && Boolean(
    (track && track.stage === "start") || (pg && pg.status === "running"));
  const depsAnalyzed = !failure.failed && fresh && (Array.isArray(p.layers) ? p.layers.length > 0 : false);
  const awaiting = !failure.failed && fresh && p.waiting_on?.gate_type === "plan_approval";
  return [
    { key: "req", label: "需求已发布", done: requirementPublished,
      detail: requirementPublished ? "需求基线已发布" : "等待需求发布" },
    { key: "spec", label: "规格已确认", done: specConfirmed,
      detail: specConfirmed ? "规格终态已写回" : "正在确认规格" },
    { key: "plan", label: "计划生成", done: planGenerated, failed: failure.failed, active: planActive,
      detail: failure.failed ? `计划生成失败：${failure.error || "未知原因"}`
        : (planGenerated ? `${esc(p.plan_id)} · ${esc(p.total)} 个任务`
          : (planActive ? "正在生成任务计划" : "等待编排器生成任务计划")) },
    { key: "deps", label: "依赖分析", done: depsAnalyzed,
      detail: depsAnalyzed ? `${(p.layers || []).length} 个并行组 · ${(p.edges || []).length} 条依赖`
        : (failure.failed ? "等待计划恢复后分析" : "分析依赖与并行分组") },
    { key: "gate", label: "等待审批", done: awaiting,
      detail: awaiting ? "计划待人工批准，批准前不会派发任务"
        : (failure.failed ? "计划恢复后再进入审批" : "计划就绪后进入审批门禁") },
  ];
}

function handoffErrorText(error) {
  const code = errorCode(error) || (typeof error?.code === "string" ? error.code : error?.code?.code);
  const map = {
    SPEC_HUMAN_REQUIRED: "规格还有待人工确认的问题，请先在规格页处理",
    SPEC_AUDIT_MISMATCH: "规格审查与正文不一致，请重新核对后重试",
    SPEC_BLOCKED_NO_QUESTION: "规格自审查有阻断且没有人工问题可答，需要修订需求",
    SPEC_VERSION_STALE: "规格或运行已变化，请重新核对后恢复计划生成",
    PLAN_INVALID: "任务计划校验未通过，请检查计划评审问题",
    CLI_INVALID_PLAN: "任务计划校验未通过，请按字段错误恢复",
    UPSTREAM_UNAVAILABLE: "编排器不可用，请确认后端已启动",
    NOT_READY: "编排器尚未就绪，请稍后重试",
  };
  const message = error?.message || "";
  if (map[code]) return message && message !== code ? `${map[code]}：${message}` : map[code];
  return message || "提交失败，请重试";
}

/* 阶段头里的一行分步条：任何视图都能看到「需求已发布 → 规格已确认 → 计划生成 → 依赖分析 → 等待审批」 */
function handoffStrip() {
  if (S.mode === "replay") return "";
  const failure = planFailureInfo();
  const track = handoffTrack && handoffTrackCurrent(handoffTrack) ? handoffTrack : null;
  if (!track && !failure.failed) return "";
  const steps = handoffSteps();
  const elapsed = track ? Math.max(0, Math.round((Date.now() - track.startedAt) / 1000)) : null;
  const failed = failure.failed;
  const firstOpen = steps.findIndex((s) => !s.done);
  const chips = steps.map((step, i) => {
    const state = step.done ? "done"
      : (step.failed ? "failed"
        : (failed && i >= 2 ? "failed"
          : ((step.active || (i === firstOpen && (track?.stage === "start" || !failed))) ? "active" : "pending")));
    const mark = { done: "✓", active: "…", failed: "×", pending: "○" }[state];
    const color = { done: "#1F9D63", active: "#2F6FED", failed: "#D64545", pending: "#9AA4B2" }[state];
    return `<span style="color:${color};font-weight:600" title="${esc(step.detail)}">${mark} ${esc(step.label)}</span>`;
  }).join('<span style="color:#C9CED6"> → </span>');
  const elapsedLabel = failed
    ? (elapsed == null ? "已失败" : `已失败（${elapsed}s）`)
    : `${elapsed}s${elapsed > 90 ? " · 较慢，请稍候" : ""}`;
  return `<div class="gate-banner handoff-strip">
    <span>${chips}<span id="handoffElapsed" class="muted" style="margin-left:10px">${elapsedLabel}</span></span>
    ${failed ? `<span style="color:#D64545;font-weight:600">失败原因：${esc(failure.error || "提交失败")}</span>`
      + (S.mode === "live" ? `<button class="btn primary small" type="button" data-recover-plan="1">从计划生成恢复</button>` : "") : ""}</div>`;
}

async function loadHealth() {
  if (specHandoffBusy) return;
  const prevReqCli = reqHasCliConfig();
  try {
    S.health = await getJson("/api/agg/health");
    const mode = S.health.orchestrator?.payload?.backend;
    const modeChanged = !!(mode && mode !== orchBackend);
    if (modeChanged) orchBackend = mode;
    if (modeChanged || reqHasCliConfig() !== prevReqCli) updateModelSummary();
  } catch (error) {
    S.health = { ok: false };
    if (prevReqCli) updateModelSummary();
  }
  render();
}

let summaryRequestGeneration = null;
async function loadSummary() {
  const generation = workspaceGeneration;
  if (switchingSave || S.summary || summaryRequestGeneration === generation) return;
  summaryRequestGeneration = generation;
  try {
    const summary = await getJson("/api/summary");
    if (generation !== workspaceGeneration) return;
    S.summary = summary;
    S.summaryState = "";
    setError("summary", null);
  } catch (error) {
    if (generation !== workspaceGeneration) return;
    S.summary = null;
    const code = (error.body && error.body.error) || error.code;
    /* 未终态是正常状态，不是错误（409 NOT_TERMINAL） */
    S.summaryState = code === "NOT_TERMINAL" ? "pending" : "error";
    setError("summary", code === "NOT_TERMINAL" ? null : error);
  } finally {
    if (summaryRequestGeneration === generation) summaryRequestGeneration = null;
  }
  renderAuto();
}

async function enterReplay(seq = null, fallback = null) {
  const request = S.replayRequest = (S.replayRequest || 0) + 1;
  const generation = workspaceGeneration;
  const current = () => S.replayRequest === request && generation === workspaceGeneration;
  try {
    const previous = S.mode === "replay" ? S.replay : null;
    const runId = previous?.full ? previous.runId : (runIdOf() || S.job?.replay_run_id || "");
    const runQuery = runId ? "&run_id=" + encodeURIComponent(runId) : "";
    let index = previous?.index || null;
    if (!previous) {
      try {
        const candidate = await getJson("/api/full-replay/index" + (runQuery ? "?" + runQuery.slice(1) : ""));
        if (Array.isArray(candidate.frames) && candidate.total === candidate.frames.length && candidate.total) {
          index = candidate;
        }
      } catch (_) {
        // Older aggregate servers only expose the orchestrator replay.
      }
    }
    if (!current()) return;
    let data;
    if (index) {
      seq = seq ?? index.total - 1;
      if (!Number.isInteger(seq) || seq < 0 || seq >= index.total) throw new Error("回放序号超出范围");
      data = await getJson(`/api/full-replay?seq=${seq}${runQuery}`);
      if (!data.orch_state) throw new Error("统一回放帧缺少编排状态");
      const expected = index.frames[seq];
      if (expected.source && (expected.source !== data.source || expected.local_seq !== data.local_seq)) {
        throw new Error("回放时间轴已更新，请重新进入回放");
      }
      data = { ...data, full: true, index, runId, state: data.orch_state };
    } else {
      seq = seq ?? S.events.at(-1)?.seq ?? 0;
      data = await loadLegacyReplay(seq, fallback);
      seq = data.seq;
    }
    if (!current()) return;
    if (S.mode !== "replay") {
      S.replayPresentation = {stage: S.stage, view: S.view, selected: S.selected};
    }
    S.replay = { ...data, seq };
    S.mode = "replay";
    if (data.full && STAGE_INDEX[data.stage] != null) {
      S.stage = data.stage;
      S.selected = null;
    }
    document.body.dataset.mode = "replay";
    render(true);
  } catch (error) {
    if (current()) toast(`回放失败：${error.message}`, "error");
  }
}

async function loadLegacyReplay(seq, fallback) {
  let target = seq;
  for (let step = 0; step <= 8 && target >= 0; step += 1) {
    try {
      return { ...await getJson(`/api/replay?seq=${target}`), seq: target };
    } catch (error) {
      const code = error.body?.error || error.code;
      if (target === 0 && fallback === 1 && (error.status === 404 || code === "SEQ_OUT_OF_RANGE")) {
        target = fallback;
        fallback = null;
      } else {
        if (error.status !== 404 || step === 8) throw error;
        target -= 1;
      }
    }
  }
  throw new Error("没有可回放的状态");
}

function exitReplay() {
  S.replayRequest = (S.replayRequest || 0) + 1;
  if (S.replayPresentation) Object.assign(S, S.replayPresentation);
  S.replayPresentation = null;
  S.mode = "live";
  S.replay = null;
  delete document.body.dataset.mode;
  render(true);
}

const fullReplay = () => S.mode === "replay" && S.replay?.full ? S.replay : null;
const viewState = () => S.mode === "replay" && S.replay ? (S.replay.state || {}) : (S.progress || {});
const viewRunDetail = () => fullReplay() ? S.replay.req_state : S.runDetail;
const viewJobResult = () => fullReplay() ? null : S.jobResult;
const getResult = () => viewJobResult() || viewRunDetail() || null;
const mergedRunFiles = () => ({
  ...(((viewRunDetail() || {}).files) || {}),
  ...(((viewJobResult() || {}).files) || {}),
});
const viewJob = () => {
  if (!fullReplay()) return S.job;
  const req = S.replay.req_state;
  if (!req) return null;
  const stages = req.discussion?.stages || [];
  return {
    idea: req.idea,
    state: req.spec ? "done" : req.pending_questions?.length ? "awaiting_human" : "running",
    pending_questions: req.pending_questions,
    answered_questions: req.answered_questions,
    live_progress: {phase: req.stage, substage: req.substage, round: req.round,
      spec_step: req.stage === "draft" ? "drafts" : req.stage,
      completed_substages: stages.filter(row => row.done).map(row => row.key)},
  };
};
const viewEvents = () => fullReplay()
  ? S.replay.index.frames.slice(0, S.replay.seq + 1).map(row => ({
      ...row, seq: row.global_seq, detail: row.summary, object_type: row.object_type || row.stage,
    }))
  : S.mode === "replay" && S.replay ? S.events.filter(row => row.seq <= S.replay.seq) : S.events;
const replayMax = () => fullReplay() ? S.replay.index.total - 1 : (S.events.at(-1)?.seq ?? 0);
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

const EXECUTION_STALL_THRESHOLD_SEC = 180;

function parseTimestampMs(raw) {
  if (raw == null || raw === "") return null;
  if (typeof raw === "number") {
    if (!Number.isFinite(raw) || raw <= 0) return null;
    return raw < 1e12 ? raw * 1000 : raw;
  }
  const text = String(raw).trim();
  if (!text) return null;
  const ms = Date.parse(text);
  return Number.isFinite(ms) ? ms : null;
}

function computeExecutionStall(p = viewState(), nowMs = Date.now()) {
  if (S.mode === "replay" || fullReplay()) return null;
  if (!p || typeof p !== "object") return null;
  if (p.status !== "running") return null;
  if (p.global_paused || p.paused || p.execution_held || isPaused() || isPausing()) return null;
  if (p.waiting_on) return null;
  const pausedTaskIds = new Set(Array.isArray(p.paused_tasks) ? p.paused_tasks : []);
  const runningTasks = (Array.isArray(p.tasks) ? p.tasks : [])
    .filter((t) => t && t.status === "running" && !pausedTaskIds.has(t.task_id));
  if (!runningTasks.length) return null;

  const eventSources = Array.isArray(p.events)
    ? [p.events]
    : [p.event_log, S.events];
  let latestMs = null;
  for (const list of eventSources) {
    if (!Array.isArray(list)) continue;
    for (const ev of list) {
      const ms = parseTimestampMs(ev && (ev.ts ?? ev.at));
      if (ms != null && (latestMs == null || ms > latestMs)) latestMs = ms;
    }
  }
  for (const task of runningTasks) {
    const ms = parseTimestampMs(task && task.started_at);
    if (ms != null && (latestMs == null || ms > latestMs)) latestMs = ms;
  }
  if (latestMs == null || !Number.isFinite(nowMs)) return null;
  const silenceSec = Math.floor((nowMs - latestMs) / 1000);
  if (silenceSec <= EXECUTION_STALL_THRESHOLD_SEC) return null;
  const minutes = Math.floor(silenceSec / 60);
  const seconds = silenceSec % 60;
  return {
    stalled: true,
    silenceSec,
    minutes,
    seconds,
    lastTsMs: latestMs,
    taskIds: runningTasks.map((t) => t.task_id).filter(Boolean),
  };
}

function executionStallMessage(stall) {
  if (!stall) return "";
  const ids = stall.taskIds && stall.taskIds.length ? `（${stall.taskIds.join("、")}）` : "";
  return `⚠ 当前任务${ids}已超过 ${stall.minutes} 分 ${stall.seconds} 秒无新进展（疑似卡住），请检查执行日志，或使用「全局暂停 / 恢复」「检查点回滚」介入。`;
}

/* 阶段状态：需求侧取 job，编排侧取事件与快照（文档 3.4：由事件驱动，不猜状态） */
function isPlanReviewHandled(progress) {
  return progress.waiting_on?.gate_type !== "plan_approval" &&
    (["execution", "delivery"].includes(progress.phase) || !!progress.plan_id);
}

function planReviewText(progress, count) {
  return isPlanReviewHandled(progress) ? `已处理（${count} 项）` : `${count} 项待处理`;
}

const PAUSED_TEXT = "已暂停（可观察当前状态与产物）";
let pauseBusy = false;

const PROJECT_LIFECYCLE_LABEL = {
  idle: "空闲",
  running: "运行中",
  pausing: "暂停中",
  paused: "已暂停",
  switching: "切换中",
  interrupted: "上次中断",
  archived: "已归档",
};

const CHECKPOINT_STAGE_LABEL = {
  req_discussion_gate: "讨论待答复",
  req_discussion_done: "需求讨论完成",
  req_snapshot_ready: "需求快照就绪",
  req_drafts_ready: "草案评审完成",
  req_spec_ready: "需求规格就绪",
  spec_confirmed: "规格确认",
  plan_ready: "计划待审",
  pre_delivery: "交付验收前",
  manual: "手动存档",
  pre_rollback: "回退前保护点",
  pre_repair: "返修前保护点",
};

const CHECKPOINT_SCOPE_LABEL = {
  requirements: "需求阶段",
  combined: "全链路",
  orchestrator: "编排阶段",
};

const CHECKPOINT_KIND_LABEL = {
  auto: "自动节点",
  manual: "手动存档",
  pre_rollback: "保护点",
  pre_repair: "返修前保护",
};

function checkpointScopeOf(cp) {
  if (!cp) return "orchestrator";
  if (cp.scope && CHECKPOINT_SCOPE_LABEL[cp.scope]) return cp.scope;
  if (cp.source === "requirements" || String(cp.checkpoint_id || "").startsWith("rcp_")) return "requirements";
  if (cp.req_checkpoint_id) return "combined";
  return "orchestrator";
}

function checkpointSummaryText(cp) {
  const sum = cp && cp.summary;
  if (!sum || typeof sum !== "object") return "";
  const parts = [];
  if (sum.round != null && Number(sum.round) > 0) parts.push(`第 ${sum.round} 轮`);
  if (sum.answered_count != null && Number(sum.answered_count) > 0) parts.push(`已答 ${sum.answered_count} 项`);
  if (sum.spec_version != null && sum.spec_version !== "") parts.push(`规格 v${sum.spec_version}`);
  else if (sum.has_spec) parts.push("已生成规格");
  else if (sum.has_drafts) parts.push("已有草案");
  else if (sum.has_snapshot) parts.push("已有快照");
  return parts.join(" · ");
}

function filterCheckpointsByScope(checkpoints, filter = "all") {
  const rows = Array.isArray(checkpoints) ? checkpoints : [];
  if (filter === "requirements") {
    return rows.filter((cp) => checkpointScopeOf(cp) === "requirements");
  }
  if (filter === "orchestrator") {
    return rows.filter((cp) => {
      const scope = checkpointScopeOf(cp);
      return scope === "orchestrator" || scope === "combined";
    });
  }
  return rows;
}

function activeProject() {
  return (S.projects || []).find((p) => p.project_id === S.activeProjectId) || null;
}

function projectLifecycleOf() {
  if (S.mode === "replay") return viewState()?.paused ? "paused" : "idle";
  return (S.progress && S.progress.lifecycle) || activeProject()?.lifecycle || S.projectLifecycle || "idle";
}

function pauseTargets() {
  const p = viewState() || {};
  const j = viewJob();
  const lifecycle = projectLifecycleOf();
  return {
    project: S.activeProjectId && ["running", "pausing", "paused", "interrupted"].includes(lifecycle)
      ? S.activeProjectId : null,
    job: j && !j.detached && ["queued", "running", "awaiting_human"].includes(j.state) ? j : null,
    orch: p.total && !["completed", "blocked", "aborted", "error"].includes(p.status) ? p : null,
  };
}

function isPausing() {
  if (S.mode === "replay") return false;
  const j = viewJob();
  return projectLifecycleOf() === "pausing" || Boolean(j && j.pause_requested && j.quiescent === false);
}

function isPaused() {
  if (S.mode === "replay") return Boolean(viewState()?.paused);
  const lifecycle = projectLifecycleOf();
  if (lifecycle === "paused" || lifecycle === "interrupted") return true;
  const { job, orch } = pauseTargets();
  return Boolean(job?.paused || orch?.paused || (S.progress && S.progress.execution_held));
}

async function pollUntilPaused(projectId) {
  for (let i = 0; i < 15; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 600));
    if (S.activeProjectId !== projectId || S.mode !== "live") return;
    await pollProgress();
    await loadJob(false);
    if (projectLifecycleOf() === "paused" && !isPausing()) {
      await refreshProjects();
      render(true);
      toast("工程已安全暂停", "ok");
      return;
    }
  }
}

function isOrchestratorStarted(progress) {
  const p = progress || {};
  return Boolean(
    p.started
    || p.plan_id
    || (Number(p.total) > 0)
    || (Array.isArray(p.tasks) && p.tasks.length > 0)
  );
}

async function resumeProject() {
  if (pauseBusy || S.mode !== "live" || !S.activeProjectId) return null;
  pauseBusy = true;
  renderTopbar();
  try {
    const endpoint = `/api/projects/${encodeURIComponent(S.activeProjectId)}/resume`;
    const res = await postJson(endpoint, {});
    if (res && res.active_epoch != null) S.activeEpoch = res.active_epoch;
    if (res && res.lifecycle) S.projectLifecycle = res.lifecycle;
    if (res && res.progress) S.progress = res.progress;
    const cur = activeProject();
    if (cur && res && res.lifecycle) cur.lifecycle = res.lifecycle;
    if (cur && res && res.project && typeof res.project === "object") Object.assign(cur, res.project);
    const orchStarted = isOrchestratorStarted(res?.progress) || isOrchestratorStarted(S.progress);
    if (res && (res.req_job_id || res.resumed_from_disk)) {
      const nextJobId = res.req_job_id || res.project?.req_job_id || "";
      S.jobId = nextJobId;
      S.job = nextJobId ? { id: nextJobId, state: "running" } : null;
      S.jobResult = null;
      S.runDetail = null;
      S.jobLoadedAt = 0;
      if (nextJobId) {
        if (typeof location !== "undefined" && typeof history !== "undefined" && typeof history.replaceState === "function") {
          try {
            const url = new URL(location.href);
            url.searchParams.set("job", nextJobId);
            url.searchParams.delete("job_id");
            url.searchParams.delete("run");
            url.searchParams.delete("run_id");
            history.replaceState(null, "", url);
          } catch {}
        }
        if (typeof saveRunContext === "function") saveRunContext("idea");
      }
      if (!orchStarted && (S.view === "overview" || ["overview", "execution", "delivery"].includes(S.stage))) {
        if (typeof selectStage === "function") selectStage("discussion");
      }
      toast("已从检查点/缓存恢复需求任务并继续执行", "ok");
      await Promise.all([
        pollProgress(),
        loadJob(true),
        refreshProjects(),
        typeof refreshReqRuns === "function" ? refreshReqRuns() : Promise.resolve(),
      ]);
      return res;
    }
    if (res && res.already_done) {
      S.jobId = "";
      S.job = null;
      S.jobResult = null;
      const boundRunId = res.project?.req_run_id || res.run_id || cur?.req_run_id || "";
      if (boundRunId && typeof location !== "undefined" && typeof history !== "undefined" && typeof history.replaceState === "function") {
        try {
          const url = new URL(location.href);
          url.searchParams.delete("job");
          url.searchParams.delete("job_id");
          url.searchParams.set("run", boundRunId);
          history.replaceState(null, "", url);
        } catch {}
      }
      if (typeof saveRunContext === "function" && boundRunId) saveRunContext("idea");
      toast("该需求运行已完成，已加载最新规格产物", "ok");
      await Promise.all([
        pollProgress(),
        loadJob(true),
        refreshProjects(),
        typeof refreshReqRuns === "function" ? refreshReqRuns() : Promise.resolve(),
      ]);
      if (boundRunId && (!S.runDetail || S.runDetail.id !== boundRunId) && typeof getJson === "function") {
        try { S.runDetail = await getJson(`/api/run?id=${encodeURIComponent(boundRunId)}`); } catch {}
      }
      if (!orchStarted && typeof selectStage === "function" && (S.runDetail?.spec || (typeof currentSpecOf === "function" && currentSpecOf()))) {
        selectStage("spec");
      }
      return res;
    }
    if (res?.progress?.execution_held && !res.progress.waiting_on) {
      await postJson("/api/events", { type: "human_op", action: "resume_all", operator: "web" });
    }
    toast(res?.progress?.waiting_on ? "已恢复工程（等待人工门确认）" : "已继续运行", "ok");
    await Promise.all([pollProgress(), loadJob(false), refreshProjects()]);
    return res;
  } catch (error) {
    toast(errorMessage(error), "error");
    return null;
  } finally {
    pauseBusy = false;
    render(true);
  }
}

async function toggleGlobalPause() {
  if (pauseBusy || S.mode !== "live") return;
  const { project, job, orch } = pauseTargets();
  if (!project && !job && !orch) return;
  const resume = isPaused() && !isPausing();
  if (S.activeProjectId && resume) {
    await resumeProject();
    return;
  }
  pauseBusy = true;
  renderTopbar();
  try {
    if (S.activeProjectId) {
      const endpoint = `/api/projects/${encodeURIComponent(S.activeProjectId)}/pause`;
      const res = await postJson(endpoint, {});
      if (res && res.active_epoch != null) S.activeEpoch = res.active_epoch;
      if (res && res.lifecycle) S.projectLifecycle = res.lifecycle;
      if (res && res.progress) S.progress = res.progress;
      if (res && res.quiescent === false) {
        toast("正在等待当前步骤安全收尾后暂停…", "ok");
        void pollUntilPaused(S.activeProjectId);
      } else {
        toast("工程已安全暂停", "ok");
      }
      await Promise.all([pollProgress(), loadJob(false), refreshProjects()]);
      return;
    }
    const results = await Promise.allSettled([
      ...(job && Boolean(job.paused) === resume ? [
        postJson("/api/job/" + (resume ? "resume" : "pause"), { job_id: job.id })
      ] : []),
      ...(orch && Boolean(orch.paused) === resume ? [
        postJson("/api/events", { type: "human_op", action: resume ? "resume_all" : "pause_all", operator: "web" })
      ] : [])
    ]);
    for (const result of results) {
      if (result.status === "rejected") toast(result.reason.message, "error");
    }
    await Promise.all([pollProgress(), loadJob(false)]);
  } catch (error) {
    toast(errorMessage(error), "error");
  } finally {
    pauseBusy = false;
    render(true);
  }
}

function computeStages() {
  const result = getResult() || {};
  const jobState = viewJob() ? viewJob().state : (Object.keys(result).length ? "done" : "");
  const jobMissing = !viewJob() && !viewRunDetail();
  const events = viewEvents();
  const seen = (action) => events.some((e) => e.action === action);
  const firstAt = (action) => { const e = events.find((x) => x.action === action); return e ? e.ts : null; };
  const lastAt = (action) => { const list = events.filter((x) => x.action === action); return list.length ? list[list.length - 1].ts : null; };
  const progress = viewState() || {};
  const waiting = progress.waiting_on || null;
  const snapshotResult = result.snapshot || (viewRunDetail() && viewRunDetail().snapshot) || null;
  const counts = (snapshotResult && snapshotResult.counts) || {};
  const items = (snapshotResult && Array.isArray(snapshotResult.items)) ? snapshotResult.items : [];
  const drafts = Array.isArray(result.drafts) ? result.drafts : [];
  const spec = result.spec || null;
  const planReview = progress.plan_review || null;

  const stages = STAGES.map((stage) => ({
    ...stage, state: "pending", meta: "未开始", at: null, blocked: null, count: 0,
  }));
  const by = (key) => stages[STAGE_INDEX[key]];

  const hasOrchProgress = Boolean(progress.total || progress.spec || progress.plan_id
    || (Array.isArray(progress.tasks) && progress.tasks.length));
  const proj = typeof activeProject === "function" ? activeProject() : null;
  const explicitEntry2 = isExplicitEntry2Import(progress, proj);
  const persistedReqRun = !explicitEntry2 && Boolean(projectReqRunId(progress, proj));

  /* ---- 前五阶段：需求模块 ---- */
  if (!jobMissing) {
    const lp = (viewJob() && viewJob().live_progress) || null;
    const lpDoneSteps = new Set((lp && lp.completed_spec_steps) || []);
    const lpStep = (lp && lp.spec_step) || "";
    const lpActiveRoles = (lp && Array.isArray(lp.active_roles)) ? lp.active_roles : [];
    const lpRunning = jobState === "running";
    const runCompletedUpstream = !viewJob() && Boolean(spec || (hasOrchProgress && (snapshotResult || result.discussion || result.board || viewRunDetail()?.id)));
    const errStage = jobState === "error"
      ? (["snapshot", "features"].includes(lpStep) ? "snapshot"
        : (lpStep === "drafts" ? "draft"
          : (lpStep === "review" ? "review"
            : (["spec", "audit"].includes(lpStep) ? "spec" : "discussion"))))
      : "";
    const snapshotDone = !!snapshotResult || runCompletedUpstream;
    const snapConfirmed = seeAction("snapshot_confirmed") || (spec && spec.snapshot_confirmed);
    /* v2.4 返修：需求侧等待人工时，左栏不能显示「未开始」，要带待答/阻断数量 */
    const reqPending = (viewJob() && Array.isArray(viewJob().pending_questions))
      ? viewJob().pending_questions.filter((row) => row && row.id) : [];
    const reqBlocking = reqPending.filter((row) => row.blocking).length;
    const awaitingAnswer = ["awaiting_human", "waiting_answers"].includes(jobState) && reqPending.length > 0;
    const previewWaiting = jobState === "awaiting_human"
      && (viewJob()?.waiting_type === "change_preview");
    const snapshotWaiting = jobState === "awaiting_human"
      && (viewJob()?.waiting_type === "snapshot_confirmation");
    const discDone = snapshotDone || lpDoneSteps.has("discussion");
    const discRunning = !discDone && lpRunning && (lpStep === "discussion" || !lpStep || (lp && lp.phase === "discussion"));
    const discSubLabel = {
      clarify: "需求澄清", diverge: "独立发散", baseline: "需求初稿",
      critique: "审查需求稿", respond: "修订与复核", gate: "门禁与发布",
    };
    const discSub = lp && lp.substage ? (discSubLabel[lp.substage] || lp.substage) : "";
    const discMeta = discDone
      ? (previewWaiting ? "待确认修改预览" : (snapshotResult ? "已生成快照" : "已完成"))
      : (previewWaiting ? "待确认修改预览"
        : (errStage === "discussion" ? "失败"
          : (awaitingAnswer
            ? `待答 ${reqPending.length} 项（阻断 ${reqBlocking} 项）`
            : (discRunning
              ? (discSub
                ? discSub + "中"
                : ([lp && lp.substage, lpActiveRoles.length ? lpActiveRoles.join(",") : ""].filter(Boolean).join(" · ") || "进行中"))
              : "未开始"))));
    Object.assign(by("discussion"), {
      state: jobState === "error" && !discDone && errStage === "discussion" ? "failed"
        : (discDone ? "done" : (previewWaiting || awaitingAnswer ? "waiting" : (discRunning ? "running" : "pending"))),
      meta: discMeta,
      at: firstAt("snapshot_created"),
      blocked: previewWaiting
        ? (viewJob()?.waiting_message || "修改预览已生成，请确认、补充或撤回。")
        : (awaitingAnswer ? `等待人工处理：${reqPending.length} 项待答，阻断 ${reqBlocking} 项` : null),
    });
    /* 快照阶段先展示实际快照内容，再标记完成；后续步骤必须等待快照内容就绪。 */
    const snapStepDone = snapshotDone;
    const snapStepRunning = !snapStepDone && lpRunning
      && (lpStep === "snapshot" || lpStep === "features" || lpDoneSteps.has("snapshot")
          || (!lp && jobState === "running"));
    Object.assign(by("snapshot"), {
      state: snapshotWaiting ? "waiting" : (snapStepDone ? "done" : (errStage === "snapshot" ? "failed" : (snapStepRunning ? "running" : "pending"))),
      meta: snapshotWaiting ? "待人工确认" : (snapshotResult ? `${items.length} 条目` : (snapStepDone ? "已完成" : (errStage === "snapshot" ? "失败" : (snapStepRunning ? "解析中" : "未开始")))),
      blocked: snapshotWaiting
        ? (viewJob()?.waiting_message || "需求快照已生成，请确认后继续生成方案与规格。")
        : null,
      count: items.length, at: firstAt("snapshot_created"),
    });
    const draftDone = drafts.length >= 2 || (snapshotDone && lpDoneSteps.has("drafts")) || runCompletedUpstream;
    const draftRunning = !draftDone && snapshotDone && lpRunning
      && (lpStep === "drafts" || drafts.length > 0 || lpDoneSteps.has("drafts"));
    Object.assign(by("draft"), {
      state: draftDone ? "done" : (errStage === "draft" ? "failed" : (draftRunning ? "running" : "pending")),
      meta: drafts.length ? `${drafts.length} 组 · ${drafts.reduce((n, d) => n + (d.attempts || 0), 0)} 次重试` : (draftDone ? "已完成" : (errStage === "draft" ? "失败" : (draftRunning ? "出案中" : "未开始"))),
      at: null,
    });
    const reviewDone = hasContent(result.reviews) || hasContent(result.review)
      || (snapshotDone && lpDoneSteps.has("review")) || runCompletedUpstream;
    const reviewRunning = !reviewDone && snapshotDone && (lpStep === "review" || (drafts.length >= 2 && lpRunning));
    Object.assign(by("review"), {
      state: reviewDone ? "done" : (errStage === "review" ? "failed" : (reviewRunning ? "running" : "pending")),
      meta: reviewDone ? "已评审" : (errStage === "review" ? "失败" : (reviewRunning ? "评审中" : "未开始")),
    });
    /* 规格状态以 Progress.spec 为准（编排器按当前 spec.json 装配），缺失时才回落到需求模块 */
    const liveSpec = progress.spec || null;
    const specStatus = (liveSpec && liveSpec.status) || (spec && spec.status);
    const specVersion = (liveSpec && liveSpec.version != null) ? liveSpec.version
      : (spec ? spec.version : null);
    const specLabel = {
      confirmed: "已确认", awaiting_human: "待确认", blocked: "有阻断", draft: "草稿",
    }[specStatus] || specStatus;
    const specStepRunning = !specStatus && snapshotDone && lpRunning && (lpStep === "spec" || lpStep === "audit");
    Object.assign(by("spec"), {
      state: specStatus ? (specStatus === "awaiting_human" ? "waiting"
        : (specStatus === "confirmed" ? "done" : (specStatus === "blocked" ? "failed" : "running")))
        : (errStage === "spec" ? "failed" : (specStepRunning ? "running" : "pending")),
      meta: specVersion != null ? `v${specVersion} · ${specLabel || specStatus}` : (errStage === "spec" ? "失败" : (specStepRunning ? (lpStep === "audit" ? "自审查中" : "生成中") : "未开始")),
      at: firstAt("spec_generated"),
    });
  }

  const entry2Skipped = jobMissing && !fullReplay() && hasOrchProgress && !persistedReqRun;
  if (entry2Skipped) {
    ["discussion", "snapshot", "draft", "review"].forEach((key) => {
      Object.assign(by(key), { state: "skipped", meta: "入口 2 跳过", blocked: null });
    });
  } else if (jobMissing && !fullReplay() && hasOrchProgress && persistedReqRun) {
    ["discussion", "snapshot", "draft", "review"].forEach((key) => {
      Object.assign(by(key), { state: "done", meta: "已完成", blocked: null });
    });
  }

  const specGate = specHumanGate();
  if (progress.spec && by("spec").state === "pending") {
    const {status, version} = progress.spec;
    const state = {confirmed: "done", awaiting_human: "waiting", blocked: "failed"}[status] || "running";
    const label = {done: "已确认", waiting: "待确认", failed: "阻塞"}[state] || "处理中";
    const verText = version == null ? "" : `v${version}`;
    const meta = entry2Skipped
      ? ["入口 2 已导入", verText, label].filter(Boolean).join(" · ")
      : (verText ? `${verText} · ${label}` : label);
    Object.assign(by("spec"), {state, meta});
  }
  if (specGate.ready) Object.assign(by("spec"), {state: "waiting", meta: "待人工核对确认"});

  /* ---- 后四阶段：编排器 ---- */
  const status = progress.status;
  const term = tasks().length > 0 && tasks().every((t) => ["done", "skipped"].includes(t.status));
  const graphBuilt = seeAction("graph_built") || (!!progress.graph_id && tasks().length > 0 && seeAction("dependency_confirmed"));
  const planDone = isPlanReviewHandled(progress) || !!planReview || seeAction("plan_validated") || seeAction("plan_confirmed")
    || !!progress.plan_id;
  const planFailure = planFailureInfo();
  const planFailed = planFailure.failed;
  const planMeta = planFailed ? "计划生成失败"
    : (planDone
      ? ([progress.plan_version != null ? `v${progress.plan_version}` : null,
          waiting && waiting.gate_type === "plan_approval" ? "已生成 · 可审阅" : null].filter(Boolean).join(" · ") || "已生成")
      : "未开始");
  const discussionActive = !!(viewJob() && ["running", "queued", "awaiting_human"].includes(viewJob().state));
  const specStage = by("spec");
  const specConfirmed = specStage.state === "done"
    && specStage.meta !== "未开始" && !discussionActive;
  Object.assign(by("plan"), {
    state: planFailed ? "failed" : (waiting?.gate_type === "plan_approval" ? "running" : planDone ? "done"
      : (specConfirmed ? "running" : "pending")),
    meta: planFailed ? "计划生成失败" : (planDone ? planMeta : (specConfirmed ? "生成中" : "未开始")),
    at: lastAt("plan_validated"),
    blocked: planFailed ? `计划生成失败：${planFailure.error || "需从计划生成恢复"}`
      : (!isPlanReviewHandled(progress) && planReview?.issues?.length
        ? `计划评审 ${planReview.issues.length} 项待处理` : null),
  });
  if (!planDone && !planFailed && by("spec").state !== "done") by("plan").state = "pending";
  Object.assign(by("graph"), {
    state: graphBuilt ? "done" : (planFailed ? "blocked" : "pending"),
    meta: graphBuilt
      ? `${graphEdges().length} 边 · ${graphLayers().length} 层`
        + ` · 测试 ${tasks().filter(isTestTask).length}`
        + (tasks().filter(isReviewTask).length
          ? ` · 评审 ${tasks().filter(isReviewTask).length} 折叠` : "")
      : (planFailed ? "计划生成失败，等待恢复" : "未开始"),
    at: lastAt("graph_built"),
  });
  const started = waiting?.gate_type !== "plan_approval" &&
    (tasks().some(t => t.status !== "pending") || seen("plan_confirmed") || seen("task_dispatched")
      || waiting?.gate_type === "scaffold_failed" || String(waiting?.gate_type || "").startsWith("t_acc_")
      || (progress && progress.phase === "execution"));
  Object.assign(by("execution"), {
    state: planFailed && !started ? "blocked" : (started ? (term ? "done" : (waiting ? "waiting" : "running")) : "pending"),
    meta: planFailed && !started ? "计划未生成，尚未进入执行"
      : (waiting && ["task_execution", "task_failed"].includes(waiting.gate_type)
        ? `${tasks().filter((t) => t.status === "done").length}/${tasks().length} 完成`
        : (started ? `${tasks().filter((t) => t.status === "done").length}/${tasks().length} 完成` : "未开始")),
    at: firstAt("task_dispatched"),
    blocked: waiting && (["task_execution", "task_failed"].includes(waiting.gate_type) || isRecheckGateType(waiting.gate_type))
      ? `${GATE_LABEL[waiting.gate_type] || waiting.gate_type}：${waiting.object_id}` : null,
  });
  const iterStartSeq = Number(progress.iteration_start_seq || 0);
  const iterEvents = iterStartSeq > 1
    ? events.filter((e) => Number(e && e.seq || 0) >= iterStartSeq)
    : events;
  const iterSeen = (action) => iterEvents.some((e) => e.action === action);
  const iterLastAt = (action) => {
    const list = iterEvents.filter((x) => x.action === action);
    return list.length ? list[list.length - 1].ts : null;
  };
  const dlv = delivery();
  const dlvRejected = Boolean(dlv && dlv.status === "rejected");
  const deliveryDone = status === "completed" || Boolean(dlv && dlv.status === "confirmed");
  const hasTaccEvent = iterEvents.some((e) => [
    "t_acc_started", "t_acc_passed", "t_acc_failed",
    "t_acc_input_error", "t_acc_internal_error",
    "t_acc_baseline_frozen", "t_acc_repair_dispatched",
  ].includes(e.action));
  const hasFinalReviewEvent = iterEvents.some((e) => [
    "final_review_started", "final_review_passed", "final_review_failed",
  ].includes(e.action));
  const hasDeliveryEvidence = Boolean(progress.delivery_gate && progress.delivery_gate.evidence_ref);
  const deliveryWaiting = status === "delivery_pending" || isDeliveryWaitingOn(waiting);
  const deliveryPhase = ["acceptance", "final_review", "delivery"].includes(String(progress.phase || ""));
  const hasFinalReviewObj = Boolean(finalReviewOf());
  const deliveryStarted = Boolean(
    dlv
    || iterSeen("delivery_created")
    || ["delivery_pending", "completed"].includes(status)
    || hasTaccEvent
    || hasFinalReviewEvent
    || deliveryWaiting
    || hasDeliveryEvidence
    || deliveryPhase
    || hasFinalReviewObj
  );
  const deliveryState = deliveryDone ? "done"
    : (dlvRejected ? "blocked"
      : (deliveryWaiting ? "waiting"
        : (deliveryStarted ? "running" : "pending")));
  const deliveryMeta = dlv
    ? `${dlv.delivery_id} · ${dlv.status === "confirmed" ? "已确认" : (dlvRejected ? "已退回 · 待返修" : "待确认")}`
    : (deliveryDone
      ? "已确认交付"
      : (deliveryWaiting
        ? (status === "delivery_pending" || waiting?.gate_type === "delivery_confirm"
          ? "等待人工确认交付"
          : (waiting?.object_id ? `等待人工处理 · ${waiting.object_id}` : "等待人工处理"))
        : (deliveryStarted
          ? ((hasFinalReviewEvent || hasFinalReviewObj || progress.phase === "final_review")
            ? "最终评审中"
            : ((hasTaccEvent || hasDeliveryEvidence || progress.phase === "acceptance") ? "T-ACC 验收中" : "等待生成交付记录"))
          : "未开始")));
  const deliveryBlocked = (status === "delivery_pending" || waiting?.gate_type === "delivery_confirm")
    ? "等待人工确认交付"
    : (dlvRejected
      ? "交付已退回，待发起返修"
      : (isDeliveryWaitingOn(waiting)
        ? `${GATE_LABEL[waiting.gate_type] || waiting.gate_type || "交付验收人工门"}：${waiting.object_id || "待处理"}`
        : null));
  Object.assign(by("delivery"), {
    state: deliveryState,
    meta: deliveryMeta,
    at: iterLastAt("delivery_created") || iterLastAt("final_review_started") || iterLastAt("t_acc_passed") || iterLastAt("t_acc_started"),
    blocked: deliveryBlocked,
  });

  /* Progress.phase 优先（契约 6.1 / 文档 3.4）：取值 discussion…delivery，与九阶段 key 一一对应。
     只在事件还没把该阶段推起来时补一个 running，不覆盖 waiting / failed。 */
  const phase = progress.phase;
  if (phase && STAGE_INDEX[phase] != null) {
    const target = stages[STAGE_INDEX[phase]];
    if (target.state === "pending" && !["graph", "execution"].includes(phase)) target.state = "running";
    target.phaseHint = true;
  }
  const replay = fullReplay();
  if (replay?.source === "requirements") {
    const current = STAGE_INDEX[replay.stage];
    for (const [ordinal, stage] of stages.entries()) {
      if (ordinal > current) {
        Object.assign(stage, {state: "pending", meta: ordinal >= 5 ? "未移交" : "未开始", blocked: null});
      }
    }
    if (replay.stage === "discussion") {
      Object.assign(by("discussion"), {
        state: replay.req_state?.pending_questions?.length ? "waiting"
          : replay.action === "discussion_completed" ? "done" : "running",
        meta: replay.summary, at: replay.ts,
      });
    }
  } else if (replay && !replay.req_state) {
    stages.slice(0, progress.spec ? 4 : 5).forEach(stage => Object.assign(stage, {state: "skipped", meta: "入口 2 跳过"}));
  }
  if (replay) {
    const active = by(replay.stage);
    if (active) active.phaseHint = true;
  }
  function seeAction(action) { return seen(action); }
  return stages;
}

/* 质量门禁汇总（表 2 / 7.3）：契约、规格自审查、计划评审 */
function gateSummary() {
  const audit = specHumanGate().audit;
  const planReview = viewState().plan_review || null;
  const rows = [];
  rows.push({
    key: "contract", label: "契约",
    state: !fullReplay() && S.errors.progress ? "unknown" : "ok",
    detail: fullReplay() ? "已加载回放帧" : S.errors.progress ? "编排器不可用" : "已连接",
  });
  const liveSpec = viewState().spec || null;
  if (liveSpec && liveSpec.audit_counts) {
    /* 编排器按当前 spec.json 装配的审计结论，优先于需求模块生成时的快照 */
    const blocking = Number(liveSpec.audit_counts.blocking || 0);
    rows.push({ key: "audit", label: "自审查", state: blocking ? "warn" : "ok",
      detail: blocking ? `${blocking} 阻断` : "通过" });
  } else if (!audit) {
    rows.push({ key: "audit", label: "自审查", state: "unknown", detail: "未提供" });
  } else {
    const blocking = audit.counts?.blocking || 0;
    rows.push({ key: "audit", label: "自审查", state: blocking || audit.passed === false ? "warn" : "ok",
      detail: blocking ? `${blocking} 阻断` : (audit.passed === false ? "未通过" : "通过") });
  }
  if (!planReview) {
    rows.push({ key: "plan", label: "计划评审", state: "unknown", detail: "未提供" });
  } else {
    const n = (planReview.issues || []).length;
    const handled = isPlanReviewHandled(viewState() || {});
    rows.push({ key: "plan", label: "计划评审", state: n && !handled ? "warn" : "ok",
      detail: n ? (handled ? `已处理（${n} 项已放行）` : planReviewText(viewState(), n)) : "无问题" });
  }
  const finalReview = finalReviewOf();
  if (finalReview) {
    const status = String(finalReview.status || finalReview.verdict || "");
    const counts = finalReview.counts || {};
    const blocking = Number(counts.blocking || 0);
    const advisory = Number(counts.advisory || 0);
    const passed = status === "passed";
    rows.push({
      key: "final_review", label: "最终评审",
      state: passed ? "ok" : "warn",
      detail: passed
        ? `通过${advisory ? `（建议 ${advisory} 项）` : ""}`
        : (status === "manual_required" ? "需人工评审" : `未通过（阻断 ${blocking} 项）`),
    });
  } else if ((viewState() || {}).delivery) {
    rows.push({ key: "final_review", label: "最终评审", state: "unknown", detail: "未提供" });
  }
  return rows;
}

function finalReviewOf() {
  const p = viewState() || {};
  const review = (p.delivery && p.delivery.checks && p.delivery.checks.final_review) || p.final_review || null;
  return review && typeof review === "object" ? review : null;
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
function phaseTabs(activeStage, phaseKey) {
  const phase = BUSINESS_PHASES.find((item) => item.key === phaseKey) || phaseOfStage(activeStage);
  if (!phase || phase.stages.length < 2) return "";
  const stages = displayStages();
  const byKey = Object.fromEntries(stages.map((row) => [row.key, row]));
  const labels = { discussion: "讨论", snapshot: "需求快照", draft: "方案草案", review: "评审整合", spec: "设计规格", plan: "任务列表", graph: "依赖关系图" };
  const visible = phase.stages;
  return `<div class="view-switch phase-tabs" role="tablist" aria-label="${esc(phase.label)}子页">
    ${visible.map((key) => {
      const row = byKey[key] || {};
      return `<button type="button" class="view-switch-btn${key === activeStage ? " on" : ""}" role="tab"
        aria-selected="${key === activeStage}" data-stage="${key}">${esc(labels[key] || row.name || key)}
        <span class="tab-dot ${esc(row.state || "pending")}"></span></button>`;
    }).join("")}
  </div>`;
}
function nextActionInfo() {
  const p = viewState() || {};
  const job = viewJob();
  const pending = (job && Array.isArray(job.pending_questions) ? job.pending_questions : []).filter((row) => row && row.id);
  if (pending.length) return { label: `回答问题（${pending.length}）`, hint: "需求讨论正在等待你的答复", run: () => selectStage("discussion") };
  if (job && job.state === "awaiting_human" && job.waiting_type === "snapshot_confirmation") {
    return {
      label: "确认需求快照",
      hint: "需求快照已生成，确认后才会继续生成方案与规格",
      run: () => {
        if (S.stage === "snapshot") {
          const btn = document.querySelector("[data-confirm-snapshot]");
          if (btn) { btn.click(); return; }
        }
        selectStage("snapshot");
      },
    };
  }
  if (S.mode === "live" && specHumanGate().ready) return { label: "确认规格", hint: "设计规格已生成，等待人工核对签核", run: () => selectStage("spec") };
  const waiting = p.waiting_on || null;
  if (waiting) {
    const gt = String(waiting.gate_type || "");
    if (gt === "plan_approval") return { label: "批准计划", hint: `计划 ${waiting.object_id || ""} 等待审批`, run: () => planOp("approve") };
    if (gt === "baseline_approval") return { label: "审批测试基线", hint: `${humanGateTitle(gt)}：${waiting.object_id || ""}`, run: () => selectStage("delivery") };
    if (gt === "delivery_confirm" || (gt === "task_execution" && false)) return deliveryNextAction(p);
    return { label: "处理人工门", hint: `${humanGateTitle(gt)}：${waiting.object_id || ""}`, run: () => selectStage(gateStage(gt)) };
  }
  if (p.baseline_approval && p.baseline_approval.required) {
    return { label: "审批测试基线", hint: "测试基线升版等待人工审批", run: () => selectStage("delivery") };
  }
  if (p.status === "delivery_pending") return deliveryNextAction(p);
  if (p.status === "blocked" && p.delivery && p.delivery.status === "rejected") {
    return { label: "修改现有工程", hint: "交付已驳回：重新打开受影响任务进行返修（不会自动返修）", run: () => requestChange() };
  }
  if (["running", "waiting_human"].includes(p.status)) return { label: "查看执行监控", hint: "任务正在执行或等待处理", run: () => selectStage("execution") };
  if (p.status === "completed") {
    if (S.stage === "delivery" && S.view === "process" && S.deliveryTab === "files") {
      return { label: "返回验收结果", hint: "切回交付验收结果视图", run: () => { S.deliveryTab = "result"; render(true); } };
    }
    if (S.stage === "delivery" && S.view === "process") {
      return { label: "下载交付产物", hint: "打开交付产物与下载入口", run: () => { S.deliveryTab = "files"; render(true); } };
    }
    return { label: "查看交付结果", hint: "运行已完成，可查看验收与成品", run: () => { S.deliveryTab = "result"; S.view = "process"; selectStage("delivery"); } };
  }
  if (S.stage === "delivery") return { label: "下载交付产物", hint: "打开交付产物与下载入口", run: () => { S.deliveryTab = "files"; render(true); } };
  if (p.plan_id) return { label: "查看计划编排", hint: "进入任务列表与依赖图", run: () => selectStage("plan") };
  return { label: "查看运行总览", hint: "返回当前运行总览", run: () => selectView("overview") };
}
function runPrimaryAction() { const info = nextActionInfo(); if (info && info.run) info.run(); }
function taskStatusCounts() {
  const counts = { pending: 0, running: 0, review: 0, done: 0, failed: 0, blocked: 0, skipped: 0 };
  for (const t of tasks()) counts[t.status] = (counts[t.status] || 0) + 1;
  return counts;
}
function overviewAttentionItems() {
  const p = viewState() || {};
  const items = [];
  const job = viewJob();
  const pending = (job && Array.isArray(job.pending_questions) ? job.pending_questions : []).filter((row) => row && row.id);
  if (pending.length) items.push({ tone: "waiting", title: `需求澄清待回答 ${pending.length} 项`, detail: pending[0].text || "请回答需求澄清问题", action: { label: "去回答", stage: "discussion" } });
  if (S.mode === "live" && specHumanGate().ready) items.push({ tone: "waiting", title: "设计规格待确认", detail: "生成的设计规格需要人工核对签核后才能进入任务计划", action: { label: "查看规格", stage: "spec" } });
  const planFailure = planFailureInfo();
  if (planFailure.failed) items.push({ tone: "failed", title: "计划生成失败", detail: planFailure.error || "任务计划校验未通过", action: { label: "查看计划", stage: "plan" } });
  const waiting = p.waiting_on || null;
  if (waiting) {
    const gt = String(waiting.gate_type || "");
    items.push({ tone: "waiting", title: `${humanGateTitle(gt)} · ${waiting.object_id || ""}`, detail: waiting.reason || waiting.detail || "运行停在人工门，等待处理", action: { label: "去处理", stage: gateStage(gt) } });
  }
  const failed = tasks().filter((t) => ["failed", "blocked"].includes(t.status));
  if (failed.length) items.push({ tone: "failed", title: `失败或阻塞任务 ${failed.length} 个`, detail: failed.slice(0, 3).map((t) => `${t.task_id} ${t.name}`).join("、"), action: { label: "查看执行", stage: "execution" } });
  const review = p.plan_review;
  const issues = review && Array.isArray(review.issues) ? review.issues : [];
  if (issues.length && !isPlanReviewHandled(p)) items.push({ tone: "failed", title: `计划评审待处理 ${issues.length} 项`, detail: issues[0].message || issues[0].code || "", action: { label: "查看计划", stage: "plan" } });
  const gate = p.delivery_gate;
  if (gate && gate.technical_verified === false) items.push({ tone: "failed", title: "当前工程尚未获得有效验收", detail: (gate.reasons || []).slice(0, 2).join("；") || "请查看交付验收页", action: { label: "查看验收", stage: "delivery" } });
  return items.slice(0, 5);
}
function phaseProgressHtml() {
  const stages = displayStages();
  const byKey = Object.fromEntries(stages.map((row) => [row.key, row]));
  const labels = { done: "已完成", running: "进行中", waiting: "待处理", failed: "失败", blocked: "阻塞", pending: "待开始", skipped: "已跳过" };
  return `<div class="phase-progress">${BUSINESS_PHASES.map((phase, index) => {
    const rows = phase.stages.map((key) => byKey[key]).filter(Boolean);
    const state = combineStageState(rows.map((row) => row.state));
    const current = rows.some((row) => row.key === S.stage) && ["process", "graph", "board"].includes(S.view);
    return `${index ? `<span class="phase-arrow">${icon("chevron-right")}</span>` : ""}
      <button type="button" class="phase-card ${esc(state)}${current ? " current" : ""}" data-nav-phase="${esc(phase.key)}" title="${esc(phase.hint)}">
        <span class="phase-card-icon">${state === "done" ? icon("check") : state === "skipped" ? icon("circle") : icon(phase.icon)}</span>
        <span class="phase-card-copy"><b>${esc(phase.label)}</b><small>${esc(labels[state] || state)}</small></span>
      </button>`;
  }).join("")}</div>`;
}
function canResumeRequirementRun() {
  if (S.mode === "replay" || fullReplay()) return false;
  const p = viewState() || {};
  if (isOrchestratorStarted(p) || isOrchestratorStarted(S.progress)) return false;
  const proj = activeProject();
  if (!proj || !proj.req_run_id) return false;
  const lifecycle = projectLifecycleOf();
  if (lifecycle === "interrupted") return true;
  if (lifecycle === "paused" && !S.jobId
      && !(S.job && !S.job.detached && ["queued", "running", "awaiting_human"].includes(S.job.state))) {
    return true;
  }
  return false;
}

function reqResumeBanner() {
  if (!canResumeRequirementRun()) return "";
  const proj = activeProject();
  const lifecycle = projectLifecycleOf();
  const isInterrupted = lifecycle === "interrupted";
  const title = isInterrupted
    ? "需求阶段任务上次中断，可从断点继续运行"
    : "当前已停留在需求阶段检查点，可从断点继续运行";
  const detail = isInterrupted
    ? `已保留需求运行 ${proj.req_run_id} 的已落盘缓存（讨论/快照/草案进度不会丢失），点击「从断点继续运行」即可续跑，或打开检查点选择历史回退点。`
    : `已恢复需求运行 ${proj.req_run_id} 的历史检查点状态并保持暂停；可先核对当前内容，再点击「从断点继续运行」继续执行后续阶段。`;
  return `<section class="req-resume-banner" role="region" aria-label="需求断点恢复提示">
    <div class="req-resume-copy">
      <span class="badge ${isInterrupted ? "blocked" : "review"}">${isInterrupted ? "上次中断" : "需求断点"}</span>
      <div>
        <strong>${esc(title)}</strong>
        <p class="muted">${esc(detail)}</p>
      </div>
    </div>
    <div class="req-resume-actions">
      <button class="btn primary small" type="button" data-resume-project="1" ${pauseBusy ? "disabled" : ""}>从断点继续运行</button>
      <button class="btn ghost small" type="button" data-open-checkpoints="1">查看检查点</button>
    </div>
  </section>`;
}

function pageOverview() {
  const p = viewState() || {};
  const resumeBanner = reqResumeBanner();
  const stages = displayStages();
  const skippedStages = stages.filter((row) => row.state === "skipped").length;
  const doneStages = stages.filter((row) => row.state === "done").length;
  const applicableStages = Math.max(0, stages.length - skippedStages);
  const percent = applicableStages ? Math.round((doneStages / applicableStages) * 100) : 0;
  const hasAny = Boolean(S.progress?.total || p.plan_id || S.job || S.runDetail || p.spec);
  if (!hasAny) {
    return `<div class="page overview-page">
      ${resumeBanner}
      <section class="card empty-note">${icon("flag")}<b>还没有运行数据</b>
        <p>从需求文本或已审定的规格开始，工作台会按流程展示进度、阻塞与下一步操作。</p>
        <div class="row-actions"><button class="btn primary" data-nr="idea">用需求文本运行</button><button class="btn ghost" data-nr="spec">导入规格</button></div>
      </section>
    </div>`;
  }
  const action = nextActionInfo();
  const counts = taskStatusCounts();
  const totalTasks = tasks().length;
  const attention = overviewAttentionItems();
  const events = viewEvents().slice(-5).reverse();
  const distribution = [
    ["done", "已完成"], ["running", "执行中"], ["review", "待复核"], ["pending", "待执行"], ["failed", "失败"], ["blocked", "阻塞"], ["skipped", "已跳过"],
  ].filter(([key]) => counts[key]).map(([key, label]) => {
    const n = counts[key]; const width = totalTasks ? Math.round(n / totalTasks * 100) : 0;
    return `<div class="dist-row"><span class="dist-label">${esc(label)}</span><div class="dist-track"><i class="dist-${esc(key)}" style="width:${width}%"></i></div><b>${n}</b></div>`;
  }).join("");
  return `<div class="page overview-page">
    ${resumeBanner}
    <section class="focus-card overview-hero">
      <div class="focus-head">
        <div><p class="focus-eyebrow">当前运行</p>
          <h3>${esc((p.spec?.spec_id || p.plan_id || S.job?.idea || S.runDetail?.id || "当前运行"))} <span class="badge ${p.status === "completed" ? "done" : p.status ? "running" : "pending"}">${esc(INSTANCE_LABEL[p.status] || p.status || "未开始")}</span></h3>
          <p class="overview-next"><b>下一步：</b>${esc(action.label)} · ${esc(action.hint || "")}</p>
        </div>
        <button class="btn primary" data-run-primary="1">${esc(action.label)}</button>
      </div>
      <div class="form-row" style="display:flex;gap:12px;align-items:center">
        <div class="overview-progress-bar"><i style="width:${percent}%"></i></div>
        <span class="overview-progress-text"><b>${percent}%</b> · ${doneStages}/${applicableStages} 阶段${skippedStages ? ` · ${skippedStages} 已跳过` : ""}</span>
      </div>
      ${phaseProgressHtml()}
    </section>
    <div class="overview-grid">
      <div class="overview-main">
        <section class="card"><h4>${icon("activity")}任务状态分布<span class="count">${totalTasks} 个任务</span></h4>
          ${totalTasks ? `<div class="dist-chart">${distribution}</div>` : `<p class="muted">当前还没有任务计划。</p>`}
        </section>
        <section class="card"><h4>${icon("alert")}需要关注<span class="count">${attention.length} 项</span></h4>
          ${attention.length ? `<ul class="attention-list">${attention.map((item) => `<li class="attention-item ${esc(item.tone)}">
            <div><b>${esc(item.title)}</b><p>${esc(item.detail)}</p></div>
            ${item.action ? `<button class="btn ghost small" data-stage="${esc(item.action.stage)}">${esc(item.action.label)}</button>` : ""}</li>`).join("")}</ul>`
            : `<p class="muted">当前没有需要处理的问题。</p>`}
        </section>
        <section class="card"><h4>${icon("clock")}最近动态<span class="count">${viewEvents().length} 条事件</span></h4>
          ${events.length ? `<ul class="claim-list">${events.map((e) => `<li><span class="mono">#${esc(e.seq ?? "—")}</span><span>${esc(formatEventAction(e.action || e.type || ""))} · ${esc(e.detail || e.summary || "")}</span></li>`).join("")}</ul>`
            : `<p class="muted">暂无事件记录。</p>`}
        </section>
      </div>
      <aside class="overview-side">
        <section class="card"><h4>${icon("flag")}快捷入口</h4>
          <div class="quick-grid">
            <button class="quick-link" data-stage="spec">${icon("file")}<span><b>设计规格</b><small>${esc((currentSpecOf()?.spec_id || "查看规格"))}</small></span></button>
            <button class="quick-link" data-stage="execution">${icon("play")}<span><b>执行监控</b><small>${counts.running || 0} 执行中 · ${counts.failed || 0} 失败</small></span></button>
            <button class="quick-link" data-stage="delivery">${icon("check-circle")}<span><b>交付验收</b><small>${esc(p.delivery_gate?.technical_verified ? "已通过独立验收" : "查看验收结果")}</small></span></button>
            <button class="quick-link" data-nav="records">${icon("list")}<span><b>运行记录</b><small>历史运行与存档</small></span></button>
            <button class="quick-link" data-view-panorama="1">${icon("layers")}<span><b>全景流程图</b><small>九阶段总览</small></span></button>
          </div>
        </section>
        <section class="card"><h4>${icon("prd")}运行信息</h4>
          <dl class="insp-kv">
            <dt>项目</dt><dd>${esc(p.spec?.spec_id || p.plan_id || "未提供")}</dd>
            <dt>运行</dt><dd class="mono">${esc(p.instance_id || S.runDetail?.id || "—")}</dd>
            <dt>计划</dt><dd class="mono">${esc(p.plan_id || "未提供")}${p.plan_version != null ? " v" + esc(p.plan_version) : ""}</dd>
            <dt>规格</dt><dd class="mono">${esc(p.spec?.spec_id || p.spec_version || "未提供")}</dd>
            <dt>模式</dt><dd>${esc(p.mode || S.mode || "—")}</dd>
          </dl>
        </section>
      </aside>
    </div>
  </div>`;
}
async function loadRecords(force = false) {
  if (S.recordsLoading || (S.records && !force)) return;
  S.recordsLoading = true; S.recordsError = "";
  let changed = false;
  try {
    const [runsBody, savesBody] = await Promise.all([
      getJson("/api/runs").catch((error) => ({ error })),
      getJson("/api/saves").catch((error) => ({ error })),
    ]);
    const next = { runs: Array.isArray(runsBody?.runs) ? runsBody.runs : [], saves: Array.isArray(savesBody?.saves) ? savesBody.saves : [],
      runsError: runsBody?.error ? errorMessage(runsBody.error) : "", savesError: savesBody?.error ? errorMessage(savesBody.error) : "" };
    changed = JSON.stringify(next) !== JSON.stringify(S.records);
    S.records = next;
    S.recordsAt = Date.now();
  } catch (error) {
    S.recordsError = errorMessage(error);
    changed = true;
  } finally {
    S.recordsLoading = false;
    if (changed) {
      S.recordsVersion = (S.recordsVersion || 0) + 1;
      if (S.view === "records") renderAuto();
    }
  }
}
function pageRecords() {
  if (!S.records && !S.recordsLoading) void loadRecords(true);
  const data = S.records || { runs: [], saves: [] };
  const job = viewJob();
  const currentRunId = job ? (job.replay_run_id || (job.result && job.result.run_id) || "") : "";
  const hasCurrent = job && currentRunId && !(data.runs || []).some((row) => row.id === currentRunId);
  const currentStatus = job ? (job.state === "running" ? "进行中" : job.state === "awaiting_human" ? "等待人工" : job.state === "error" ? "失败" : job.state === "done" ? "已完成" : job.state) : "";
  const currentRow = hasCurrent ? `<li class="record-row current-run">
      <div><b>${esc(job.idea || "当前需求分析")}</b>
        <p class="muted">${esc(currentRunId || job.id || "")} · 当前需求任务 · ${esc(currentStatus)}${job.live_progress?.phase ? ` · ${esc(job.live_progress.phase)}` : ""}</p></div>
      <div class="row-actions"><button class="btn ghost small" data-stage="discussion">查看讨论</button></div>
    </li>` : "";
  const runRows = currentRow + (data.runs || []).map((row) => `<li class="record-row">
      <div><b>${esc(row.idea || row.id || "需求运行")}</b>
        <p class="muted">${esc(row.id || "")} · ${esc(row.flow || "")} · ${esc(row.status || "")} · ${esc(row.updated ? fmtClock(row.updated) : "")}</p></div>
      <div class="row-actions">
        <button class="btn ghost small" data-open-record-run="${esc(row.id || "")}">打开运行</button>
        <button class="btn ghost small danger" data-delete-record-run="${esc(row.id || "")}" ${S.mode === "replay" ? "disabled" : ""}>删除</button>
      </div>
    </li>`).join("");
  const saveRows = (data.saves || []).map((meta) => `<li class="record-row">
      <div><b>${esc(meta.name || "未命名存档")}</b>
        <p class="muted">${esc(String(meta.saved_at || "").slice(0, 19).replace("T", " "))} · ${esc(saveStatus(meta))} · ${meta.done ?? 0}/${meta.total ?? 0}</p></div>
      <div class="row-actions">
        <button class="btn ghost small" data-load-record-save="${esc(meta.save_id || "")}">读取存档</button>
        <button class="btn ghost small danger" data-delete-record-save="${esc(meta.save_id || "")}">删除</button>
      </div>
    </li>`).join("");
  const runCount = ((data.runs || []).length + (hasCurrent ? 1 : 0));
  const workflow = viewState() || {};
  return `<div class="page records-page">
    ${pageHero("运行记录", "需求模块历史运行与当前需求任务、工作流存档分开列出；每次打开自动刷新。")}
    <div class="records-grid">
      <section class="card"><h4>${icon("message")}需求模块历史运行<span class="count">${runCount} 条</span>
        ${data.runsError ? `<p class="muted">读取失败：${esc(data.runsError)}</p>` : ""}
        ${runRows ? `<ul class="record-list">${runRows}</ul>` : `<p class="muted">${S.recordsLoading ? "正在读取…" : "没有需求模块历史运行记录。"}</p>`}
      </section>
      <section class="card"><h4>${icon("book")}工作流存档<span class="count">${(data.saves || []).length} 份</span>
        <span class="grow"></span><button class="btn primary small" data-open-saves="1">保存当前进度</button></h4>
        <p class="muted records-hint">工作流存档是手动保存的完整运行快照（通过右上角「存档 / 读档」创建），可用于读档恢复，不等同于历史运行列表。</p>
        ${data.savesError ? `<p class="muted">读取失败：${esc(data.savesError)}</p>` : ""}
        ${saveRows ? `<ul class="record-list">${saveRows}</ul>` : `<p class="muted">${S.recordsLoading ? "正在读取…" : "还没有手动保存的存档。点击「保存当前进度」即可保存当前运行。"}</p>`}
      </section>
    </div>
    <p class="muted">当前完整工作流状态：<b>${esc(workflow.instance_id || S.runDetail?.id || "未绑定运行")}</b> · 阶段 ${esc(INSTANCE_LABEL[workflow.status] || workflow.status || "未开始")} · 进度 ${esc(workflow.done ?? 0)}/${esc(workflow.total ?? 0)}<span class="muted">${S.recordsAt ? ` · 刷新于 ${esc(fmtClock(new Date(S.recordsAt).toISOString()))}` : ""}</span></p>
  </div>`;
}

function renderTopbar() {
  const targets = pauseTargets();
  const lifecycle = projectLifecycleOf();
  const pausing = isPausing();
  const paused = isPaused();
  const button = $("#btnGlobalPause");
  button.disabled = pauseBusy || pausing || S.mode !== "live" || (!targets.project && !targets.job && !targets.orch);
  button.textContent = pausing ? "暂停中…" : (paused ? "继续运行" : "全局暂停");
  const pauseText = pausing
    ? "暂停中（等待当前步骤收尾…）"
    : lifecycle === "interrupted"
      ? "上次中断（可继续或回退检查点）"
      : "已暂停（可观察当前状态与产物）";
  const pauseState = pausing ? "pausing" : (lifecycle === "interrupted" ? "interrupted" : "paused");
  for (const el of [$("#topPaused"), $("#statusPaused")]) {
    if (!el) continue;
    el.hidden = !pausing && !paused;
    el.textContent = pauseText;
    el.dataset.state = pauseState;
  }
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

  badgeEl.title = badgeEl.textContent;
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
  const curRunId = runIdFromUrl() || S.runDetail?.id || S.job?.run_id || "";
  const proj = activeProject();
  const boundRunIds = Array.isArray(proj?.req_run_ids) ? proj.req_run_ids : [];
  const allRuns = Array.isArray(S.reqRuns) ? S.reqRuns : [];
  const runOptions = [];
  if (instance) {
    runOptions.push({
      value: `orch:${instance}`,
      label: `编排 · ${instance}${p.plan_id ? " · " + p.plan_id : ""}`,
    });
  }
  const seenRuns = new Set();
  for (const row of allRuns) {
    const rid = row && (row.id || row.run_id);
    if (!rid || seenRuns.has(rid)) continue;
    seenRuns.add(rid);
    const isBound = boundRunIds.includes(rid);
    const ideaShort = String(row.idea || "").replace(/\s+/g, " ").trim().slice(0, 18);
    runOptions.push({
      value: `run:${rid}`,
      label: `${isBound ? "★ " : ""}需求 · ${rid.slice(0, 16)}${ideaShort ? " · " + ideaShort : ""}`,
    });
  }
  if (curRunId && !seenRuns.has(curRunId)) {
    runOptions.push({ value: `run:${curRunId}`, label: `需求 · ${curRunId}` });
  }
  const selectedRunVal = curRunId ? `run:${curRunId}` : (instance ? `orch:${instance}` : "");
  const runSig = runOptions.map((o) => `${o.value}=${o.label}`).join("|") + "::" + selectedRunVal;
  if (runSel) {
    runSel.title = [curRunId, instance, p.plan_id].filter(Boolean).join(" · ") || "当前运行";
    if (runSel.dataset.sig !== runSig) {
      runSel.dataset.sig = runSig;
      runSel.innerHTML = runOptions.length
        ? runOptions.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join("")
        : '<option value="">—</option>';
      if (selectedRunVal && runOptions.some((o) => o.value === selectedRunVal)) {
        runSel.value = selectedRunVal;
      }
    }
  }
  const waiting = stageWaitingGate();
  const todo = $("#todoChip");
  if (todo) {
    const reqPending = (viewJob() && viewJob().state !== "error" && Array.isArray(viewJob().pending_questions))
      ? viewJob().pending_questions.filter((row) => row && row.id) : [];
    const reqBlocking = reqPending.filter((row) => row.blocking).length;
    const jobNow = viewJob();
    if (S.mode === "live" && jobNow && jobNow.state === "awaiting_human"
        && jobNow.waiting_type === "snapshot_confirmation") {
      todo.textContent = "待处理：确认需求快照";
      todo.title = "需求快照已生成，确认后才会继续生成方案与规格";
      todo.hidden = false;
    } else if (S.mode === "live" && specHumanGate().ready) {
      todo.textContent = "待处理：规格待确认";
      todo.title = todo.textContent;
      todo.hidden = false;
    } else if (reqPending.length) {
      todo.textContent = `待处理：需求待答 ${reqPending.length}（阻断 ${reqBlocking}）`;
      todo.title = `待处理：需求待答 ${reqPending.length} 项（阻断 ${reqBlocking} 项）`;
      todo.hidden = false;
    } else if (waiting) {
      const label = { plan_approval: "执行前待审批", task_failed: "任务失败待处理",
        task_execution: "人工节点待处理", delivery_confirm: "交付待确认",
        baseline_approval: "测试基线升版审批" }[waiting.gate_type] || waiting.gate_type;
      const pendingGates = progressStats().pendingGates;
      const queueText = pendingGates != null && pendingGates > 1 ? ` · 共 ${pendingGates} 项排队` : "";
      todo.textContent = `待处理：${label} · ${waiting.object_id}${queueText}`;
      todo.title = todo.textContent;
      todo.hidden = false;
    } else if ((progressStats().pendingGates || 0) > 0) {
      todo.textContent = `待处理 ${progressStats().pendingGates} 项（处理完当前项自动切到下一项）`;
      todo.title = todo.textContent;
      todo.hidden = false;
    } else {
      todo.hidden = true;
      todo.title = "";
    }
  }

  const projectSel = $("#projectSel");
  const visibleProjects = (S.projects || []).filter((row) => !row.archived || row.project_id === S.activeProjectId);
  if (projectSel) {
    if (visibleProjects.length) {
      const projSig = visibleProjects.map((row) => `${row.project_id}:${row.name}:${row.lifecycle}`).join("|")
        + "::" + S.activeProjectId;
      const cur = activeProject();
      projectSel.title = cur ? `${cur.name}（${PROJECT_LIFECYCLE_LABEL[cur.lifecycle] || cur.lifecycle}）` : "选择隔离工程";
      if (projectSel.dataset.sig !== projSig) {
        projectSel.dataset.sig = projSig;
        projectSel.innerHTML = visibleProjects.map((row) => {
          const lc = PROJECT_LIFECYCLE_LABEL[row.lifecycle] || row.lifecycle || "空闲";
          return `<option value="${esc(row.project_id)}">${esc(row.name)} · ${esc(lc)}</option>`;
        }).join("");
      }
      if (S.activeProjectId && projectSel.value !== S.activeProjectId) {
        projectSel.value = S.activeProjectId;
      }
    } else {
      const jobId = jobIdFromUrl();
      const projectLabel = (p.spec && p.spec.spec_id ? `${p.spec.spec_id}${p.spec.version != null ? " v" + p.spec.version : ""}` : "")
        || p.spec_version || p.plan_id || (jobId ? "需求模块 job" : "当前工程");
      projectSel.title = jobId ? `${projectLabel} · job ${jobId}` : projectLabel;
      if (projectSel.dataset.sig !== `fallback:${projectLabel}`) {
        projectSel.dataset.sig = `fallback:${projectLabel}`;
        projectSel.innerHTML = `<option value="">${esc(projectLabel)}</option>`;
      }
    }
  }
  const currentStage = (displayStages().find((row) => row.key === S.stage) || {});
  const stageEl = $("#topStage");
  if (stageEl) {
    const viewLabel = S.view === "overview" ? "运行总览" : S.view === "records" ? "运行记录" : (currentStage.name || S.stage || "工作台");
    const statusLabel = S.view === "overview" || S.view === "records" ? (INSTANCE_LABEL[p.status] || p.status || "未开始") : (STAGE_STATE_LABEL[currentStage.state] || currentStage.state || "");
    setHTMLIfChanged(stageEl, `<span class="ts-name">${esc(viewLabel)}</span><span class="ts-status">${esc(statusLabel)}</span>`);
  }
  const primary = $("#primaryAction");
  if (primary) {
    const info = nextActionInfo();
    primary.textContent = info.label;
    primary.title = info.hint || "";
  }
}

function forcePlanIdleUntilSpec(stages) {
  const spec = stages.find((row) => row.key === "spec");
  const plan = stages.find((row) => row.key === "plan");
  if (spec && plan && !["done", "skipped"].includes(spec.state)) {
    plan.state = "pending";
    plan.meta = "未开始";
    plan.blocked = null;
  }
}

function displayStages() {
  const stages = computeStages();
  const p = viewState();
  const hasDeliveryProgress = Boolean(
    p.delivery_gate?.evidence_ref
    || isDeliveryWaitingOn(p.waiting_on)
    || ["delivery_pending", "completed"].includes(p.status)
    || stages.some((row) => row.key === "delivery" && row.state !== "pending")
  );
  if (!fullReplay() && !viewJob() && !viewRunDetail() && !p.spec && !p.total && !p.plan_id) {
    if (!hasDeliveryProgress) stages.forEach((stage) => {
      stage.state = "pending";
      stage.meta = "未开始";
      stage.blocked = null;
    });
  }
  forcePlanIdleUntilSpec(stages);
  return stages;
}

function renderRail() {
  const stages = displayStages();
  const byKey = Object.fromEntries(stages.map((s) => [s.key, s]));
  const skippedCount = stages.filter((s) => s.state === "skipped").length;
  const doneCount = stages.filter((s) => s.state === "done").length;
  const applicableCount = Math.max(0, stages.length - skippedCount);
  const activeCount = stages.filter((s) => ["running", "waiting", "failed", "blocked"].includes(s.state)).length;
  const percent = applicableCount ? Math.round((doneCount / applicableCount) * 100) : 0;
  const rp = $("#railProgress");
  if (rp) {
    rp.hidden = true;
    rp.innerHTML = "";
  }
  const overviewBtn = $("#navOverview");
  if (overviewBtn) overviewBtn.setAttribute("aria-current", S.view === "overview" ? "true" : "false");
  const recordsBtn = $("#navRecords");
  if (recordsBtn) recordsBtn.setAttribute("aria-current", S.view === "records" ? "true" : "false");
  const list = $("#stageList");
  const currentPhase = S.view === "overview" || S.view === "records" || S.view === "panorama" ? null : phaseOfStage(S.stage);
  const labels = { done: "已完成", running: "进行中", waiting: "待处理", failed: "失败", blocked: "阻塞", pending: "待开始", skipped: "已跳过" };
  setHTMLIfChanged(list, BUSINESS_PHASES.map((phase) => {
    const rows = phase.stages.map((key) => byKey[key]).filter(Boolean);
    if (!rows.length) return "";
    const state = combineStageState(rows.map((row) => row.state));
    const active = currentPhase && currentPhase.key === phase.key;
    let target = rows.find((row) => ["running", "waiting", "failed", "blocked"].includes(row.state))?.key;
    if (!target) target = [...rows].reverse().find((row) => !["pending", "skipped"].includes(row.state))?.key || rows[0].key;
    const detail = rows.map((row) => `${row.name}：${labels[row.state] || row.state}`).join(" · ");
    return `<li><button class="stage-item phase-item" data-stage="${target}" data-state="${esc(state)}" aria-current="${active ? "true" : "false"}" title="${esc(detail)}">
      <span class="stage-icon">${state === "done" ? icon("check") : state === "skipped" ? icon("circle") : icon(phase.icon)}</span>
      <span class="stage-main"><span class="stage-name">${esc(phase.label)}</span></span>
      <span class="phase-state ${esc(state)}">${esc(labels[state] || state)}</span>
    </button></li>`;
  }).join(""));

  const gates = gateSummary();
  const pending = gates.filter((g) => g.state === "warn").length + gates.filter((g) => g.state === "unknown").length;
  $("#gateCount").textContent = pending ? `${pending} 项待处理` : "全部通过";
  const replaySub = $("#replaySub");
  replaySub.textContent = S.mode === "replay" ? `seq ${S.replay ? S.replay.seq : "—"}` : "只读";
}

/* ---------------------------------------------------------------- 6. 渲染：主区 */
function combineStageState(states) {
  const active = states.filter((state) => state !== "skipped");
  if (!active.length) return states.includes("skipped") ? "skipped" : "pending";
  for (const key of ["failed", "blocked", "waiting", "running", "done"]) {
    if (active.includes(key)) return key;
  }
  return "pending";
}
function renderFlowBar() {
  const host = $("#flowBar");
  if (!host) return;
  const stages = displayStages();
  const byKey = Object.fromEntries(stages.map((row) => [row.key, row]));
  const skippedCount = stages.filter((row) => row.state === "skipped").length;
  const doneCount = stages.filter((row) => row.state === "done").length;
  const applicableCount = Math.max(0, stages.length - skippedCount);
  const percent = applicableCount ? Math.round((doneCount / applicableCount) * 100) : 0;
  const activePhase = FLOW_PHASES.find((phase) => phase.stages.includes(S.stage));
  const labels = { done: "已完成", running: "进行中", waiting: "待处理", failed: "失败", blocked: "阻塞", pending: "待开始", skipped: "已跳过" };
  setHTMLIfChanged(host, `<div class="flow-steps" role="tablist" aria-label="流程阶段">
    ${FLOW_PHASES.map((phase, index) => {
      const state = combineStageState(phase.stages.map((key) => (byKey[key] || {}).state || "pending"));
      const current = activePhase && activePhase.key === phase.key && S.view !== "panorama";
      const meta = phase.stages.map((key) => byKey[key]).filter(Boolean)
        .map((row) => `${row.name}：${labels[row.state] || row.state}`).join(" · ");
      return `${index ? `<span class="flow-connector ${state === "done" ? "done" : ""}" aria-hidden="true">${icon("chevron-right")}</span>` : ""}
        <button type="button" class="flow-phase ${state}${current ? " current" : ""}" data-flow-target="${esc(phase.target)}"
          role="tab" aria-selected="${current ? "true" : "false"}" title="${esc(phase.hint)} · ${esc(meta)}">
          <span class="flow-phase-icon">${state === "done" ? icon("check") : state === "skipped" ? icon("circle") : icon(phase.icon)}</span>
          <span class="flow-phase-copy"><b>${esc(phase.label)}</b><small>${esc(labels[state] || state)}</small></span>
        </button>`;
    }).join("")}
  </div>
  <div class="flow-overall" title="整体流程完成度">
    <div class="flow-overall-bar"><i style="width:${percent}%"></i></div>
    <span><b>${percent}%</b><small>${doneCount}/${applicableCount} 阶段${skippedCount ? ` · ${skippedCount} 跳过` : ""}</small></span>
  </div>`);
}
function renderMainHead() {
  renderFlowBar();
  $("#btnLive").classList.toggle("on", S.mode === "live");
  $("#btnReplayMode").classList.toggle("on", S.mode === "replay");
  const gates = gateSummary();
  const gatesEl = $("#gatesMini");
  if (gatesEl) {
    gatesEl.hidden = ["discussion", "snapshot", "draft", "review"].includes(S.stage);
  }
  setHTMLIfChanged($("#gatesMini"), `<span>${icon("shield")} 质量门禁</span>` + gates.map((g) => {
    const cls = g.state === "ok" ? "ok" : (g.state === "warn" ? "warn" : "");
    const mark = g.state === "ok" ? "✓" : (g.state === "warn" ? "△" : "?");
    return `<span class="gate-pill ${cls}" title="${esc(g.detail)}">${esc(g.label)} ${mark}${g.state === "warn" ? " " + esc(g.detail) : ""}</span>`;
  }).join(""));
}

function renderSignature() {
  const p = viewState() || {};
  const rows = (p.tasks || []).map((t) => `${t.task_id}:${t.status}:${(t.evidence || []).length}`).join(",");
  const logs = viewJob() && Array.isArray(viewJob().logs) ? viewJob().logs : [];
  const lastLog = logs.length ? logs[logs.length - 1] : null;
  const lp = viewJob() && viewJob().live_progress;
  const lpSig = lp
    ? [
        lp.phase || "", lp.substage || "",
        (lp.completed_substages || []).join(","),
        (lp.active_roles || []).join(","),
        (lp.done_roles || []).join(","),
        (lp.failed_roles || []).join(","),
        lp.round || 0, lp.spec_step || "",
        (lp.completed_spec_steps || []).join(","),
        lp.current_action || "", lp.output_repair || "",
        ((lp.batches || {}).total || 0), ((lp.batches || {}).done || []).join(","),
        (lp.batches || {}).current || "", (lp.batches || {}).failed || "",
      ].join(";")
    : "";
  const jobSig = viewJob()
    ? `${viewJob().id || ""}:${viewJob().state || ""}:${viewJob().state_version || 0}:`
      + `${(viewJob().pending_questions || []).map((row) => row.id).join(",")}:`
      + `${(viewJob().answered_questions || []).length}:`
      + `${logs.length}:${lastLog ? (lastLog.at + ":" + (lastLog.text || "").slice(0, 40)) : ""}:`
      + `${viewJob().error ? (viewJob().error.code || viewJob().error.message || "") : ""}:${lpSig}`
    : "";
  const sigOf = (obj) => obj ? [
    obj.run_id || obj.id || "",
    obj.snapshot ? `${obj.snapshot.version || ""}:${(obj.snapshot.items || []).length}` : "",
    obj.spec ? `${obj.spec.version || ""}:${obj.spec.status || ""}:${obj.spec.escalation ? obj.spec.escalation.id : ""}` : "",
    obj.discussion?.feed_seq || "",
    Array.isArray(obj.events) ? obj.events.length : "",
  ].join(":") : "";
  const resSig = `${sigOf(viewJobResult())}/${sigOf(viewRunDetail())}`;
  const wsSig = `${S.workspace && Array.isArray(S.workspace.files) ? S.workspace.files.length : ""}:${S.workspaceRoot || (S.workspace && S.workspace.root_dir) || ""}:${S.beta && S.beta.manifest ? 1 : 0}`;
  const errSig = `${S.errors.progress ? S.errors.progress.message : ""}:${S.errors.job ? S.errors.job.message : ""}`;
  const healthSig = `${S.health && S.health.orchestrator ? (S.health.orchestrator.ok ? 1 : 0) : ""}:${S.health && S.health.requirements ? (S.health.requirements.ok ? 1 : 0) : ""}`;
  const stall = computeExecutionStall(p);
  const stallSig = stall ? `1:${Math.floor(stall.silenceSec / 10)}:${stall.taskIds.join(",")}` : "0";
  return [S.stage, S.view, p.paused, p.paused_tasks?.join(","), viewJob()?.paused, S.overviewMode, S.panZoom, S.handoffError,
    handoffTrack ? `${handoffTrack.stage}:${handoffTrack.done}:${handoffTrack.error || ""}` : "",
    JSON.stringify(models), S.mode, S.replay ? S.replay.seq : "",
    p.status, p.waiting_on ? `${p.waiting_on.gate_type || ""}:${p.waiting_on.object_id || ""}` : "",
    p.baseline_approval ? `${p.baseline_approval.required ? 1 : 0}:${p.baseline_approval.status || ""}:${p.baseline_approval.reason || ""}` : "",
    p.delivery ? `${p.delivery.delivery_id || ""}:${p.delivery.status || ""}` : "",
    p.delivery_gate ? (p.delivery_gate.evidence_hash || "") : "",
    p.feedback_revision ?? "", p.active_feedback_id || "", p.feedback_status || "",
    p.iteration_id || "", p.iteration_phase || "",
    rows,
    S.editing ? S.editing.mode : "", S.onlyCritical, S.statusFilter, S.zoom,
    S.selected ? `${S.selected.type}:${S.selected.id}` : "", S.events.length,
    jobSig, resSig, wsSig, errSig, healthSig, stallSig, S.summary ? "1" : "0",
    S.recordsVersion || 0].join("|");
}

function _cssEscape(value) {
  if (typeof CSS !== "undefined" && CSS.escape) return CSS.escape(String(value));
  return String(value).replace(/[^a-zA-Z0-9_-]/g, (ch) => `\\${ch}`);
}

function _elementKey(el) {
  if (!el || el.nodeType !== 1) return "";
  if (el.id) return `#${_cssEscape(el.id)}`;
  const parts = [];
  let node = el;
  while (node && node.nodeType === 1 && node !== document.body && node !== document.documentElement) {
    if (node.id) { parts.unshift(`#${_cssEscape(node.id)}`); break; }
    let index = 1;
    let sib = node;
    while ((sib = sib.previousElementSibling)) index += 1;
    const cls = node.classList && node.classList.length
      ? "." + Array.from(node.classList).map(_cssEscape).join(".") : "";
    const detail = node.dataset && node.dataset.detailKey
      ? `[data-detail-key="${_cssEscape(node.dataset.detailKey)}"]` : "";
    parts.unshift(`${node.tagName.toLowerCase()}${cls}${detail}:nth-child(${index})`);
    node = node.parentElement;
  }
  return parts.join(" > ");
}

function captureUiState() {
  const scrolls = [];
  document.querySelectorAll("body *").forEach((el) => {
    if (el === document.documentElement || el === document.body) return;
    if (!el.scrollTop && !el.scrollLeft) return;
    const key = _elementKey(el);
    if (key) scrolls.push({ key, top: el.scrollTop, left: el.scrollLeft });
  });
  const active = document.activeElement;
  let focus = null;
  if (active && active !== document.body && active.matches
      && active.matches("button,a,input,select,textarea,[tabindex]")) {
    focus = { key: _elementKey(active), start: null, end: null };
    if (typeof active.selectionStart === "number") {
      focus.start = active.selectionStart;
      focus.end = active.selectionEnd;
    }
  }
  return {
    winX: typeof window.scrollX === "number" ? window.scrollX : 0,
    winY: typeof window.scrollY === "number" ? window.scrollY : 0,
    scrolls, focus,
  };
}

function restoreUiState(state) {
  if (!state) return;
  uiStateRestoring = true;
  try {
    for (const row of state.scrolls) {
      let el = null;
      try { el = document.querySelector(row.key); } catch { el = null; }
      if (!el) continue;
      if (row.top) el.scrollTop = row.top;
      if (row.left) el.scrollLeft = row.left;
    }
    if ((state.winX || state.winY) && typeof window.scrollTo === "function") {
      window.scrollTo(state.winX, state.winY);
    }
    if (state.focus) {
      try {
        const el = document.querySelector(state.focus.key);
        const current = document.activeElement;
        if (el && (!current || current === document.body)) {
          el.focus({ preventScroll: true });
          if (state.focus.start != null && typeof el.setSelectionRange === "function") {
            el.setSelectionRange(state.focus.start, state.focus.end ?? state.focus.start);
          }
        }
      } catch { /* 目标元素已不存在时忽略焦点恢复 */ }
    }
  } finally {
    uiStateRestoring = false;
  }
}

function setHTMLIfChanged(el, html) {
  if (!el) return false;
  if (el.__lastRenderedHTML === html) return false;
  el.innerHTML = html;
  el.__lastRenderedHTML = html;
  return true;
}

const INTERACTION_QUIET_MS = 400;
let uiStateRestoring = false;
function markUserInteraction(ev) {
  if (uiStateRestoring) return;
  if (ev && ev.isTrusted === false) return;
  S.interactingUntil = Date.now() + INTERACTION_QUIET_MS;
}

/* 轮询触发的渲染不能打断点击、滚轮或输入：交互期间只记录待刷新，交互结束后合并渲染一次。 */
function renderAuto() {
  S.autoRenderPending = true;
  if (S.autoRenderTimer) return;
  const schedule = () => {
    const wait = Math.max(60, (S.interactingUntil || 0) - Date.now() + 60);
    S.autoRenderTimer = setTimeout(() => {
      S.autoRenderTimer = null;
      if ((S.interactingUntil || 0) > Date.now()) { schedule(); return; }
      if (!S.autoRenderPending) return;
      S.autoRenderPending = false;
      S.lastAutoRender = Date.now();
      render();
    }, wait);
  };
  schedule();
}

function bindInteractionGuards() {
  if (typeof window === "undefined" || !window.addEventListener) return;
  ["pointerdown", "mousedown", "touchstart", "touchmove", "keydown", "wheel"].forEach((type) => {
    window.addEventListener(type, markUserInteraction, { capture: true, passive: true });
  });
  window.addEventListener("scroll", markUserInteraction, { capture: true, passive: true });
}

function render(force) {
  const active = document.activeElement;
  if (!force && active && ["SELECT", "INPUT", "TEXTAREA"].includes(active.tagName)) return;
  const signature = renderSignature();
  if (!force && signature === S.lastRenderSig) return;
  const pageKey = [S.mode, S.view, S.stage].join(":");
  const samePage = S.lastRenderedPage === pageKey;
  const uiState = samePage ? captureUiState() : null;
  S.lastRenderSig = signature;
  S.lastRenderedPage = pageKey;
  renderTopbar();
  renderRail();
  renderMainHead();
  renderGenerationAndRecoveryBars();
  renderStageHead();
  renderView();
  renderInspector();
  renderStatusbar();
  renderReplayBar();
  if (samePage) restoreUiState(uiState);
  else {
    ["#view-process", "#view-board", "#view-graph", "#inspector"].forEach((selector) => {
      const host = document.querySelector(selector);
      if (host) host.scrollTop = 0;
    });
    if (typeof window.scrollTo === "function") window.scrollTo(0, 0);
  }
}

/* ---------- 图标（内联 SVG，页面保持自包含） ---------- */
const ICONS = {
  chat: '<path d="M21 12a8 8 0 0 1-8 8H7l-4 3v-6a8 8 0 1 1 18-5Z"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5 9-5ZM3 13l9 5 9-5M3 17l9 5 9-5"/>',
  check: '<path d="m20 6-11 11-5-5"/>',
  "check-circle": '<circle cx="12" cy="12" r="9"/><path d="m8.5 12 2.5 2.5 4.5-5"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/>',
  code: '<path d="m8 6-6 6 6 6M16 6l6 6-6 6"/>',
  play: '<path d="m6 3 14 9-14 9V3Z"/>',
  pause: '<path d="M9 5v14M15 5v14"/>',
  box: '<path d="M21 8 12 3 3 8v8l9 5 9-5V8Z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
  package: '<path d="M21 8 12 3 3 8v8l9 5 9-5V8Z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
  flag: '<path d="M4 22V3h12l-2 4 2 4H4"/>',
  users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.9"/>',
  user: '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  alert: '<path d="M12 3 2 21h20L12 3Z"/><path d="M12 10v5M12 18h.01"/>',
  download: '<path d="M12 3v12m0 0 4-4m-4 4-4-4"/><path d="M4 21h16"/>',
  prd: '<path d="M6 3h9l3 3v15H6V3Z"/><path d="M9 9h6M9 13h6M9 17h4"/>',
  sparkles: '<path d="m12 3 1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8L12 3Z"/><path d="m19 15 .9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15ZM5 3l.6 1.4L7 5l-1.4.6L5 7l-.6-1.4L3 5l1.4-.6L5 3Z"/>',
  target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  shield: '<path d="M12 3 4 6v6c0 5 3.4 8 8 9 4.6-1 8-4 8-9V6l-8-3Z"/><path d="m9 12 2 2 4-4"/>',
  activity: '<path d="M3 12h4l2.5-7 5 14L17 12h4"/>',
  inbox: '<path d="M4 4h16v16H4z"/><path d="M4 13h5l2 3h2l2-3h5"/>',
  book: '<path d="M4 5a2 2 0 0 1 2-2h14v18H6a2 2 0 0 1-2-2V5Z"/><path d="M8 7h8M8 11h6"/>',
  rocket: '<path d="M5 15c-1 2-1 5-1 5s3 0 5-1"/><path d="M9 15c-1-3 0-7 3-10 2.5-2.5 6-3 8-3 0 2-.5 5.5-3 8-3 3-7 4-10 3Z"/><circle cx="14" cy="9" r="1.5"/><path d="M7 12c-2 .5-3 2-3 4 1 0 3 0 4-1"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  "git-branch": '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="7" r="2"/><path d="M6 7v10M6 12c0-3 6-5 10-5"/>',
  message: '<path d="M21 12a8 8 0 0 1-8 8H7l-4 3v-6a8 8 0 1 1 18-5Z"/>',
  "message-circle": '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H7l-4 3v-6A8.5 8.5 0 1 1 21 11.5Z"/><path d="M8 10h8M8 14h5"/>',
  edit: '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4Z"/>',
  "chevron-right": '<path d="m9 6 6 6-6 6"/>',
  circle: '<circle cx="12" cy="12" r="8"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14-4L4 9"/><path d="M4 4v5h5"/><path d="M4 13a8 8 0 0 0 14 4l2-2"/><path d="M20 20v-5h-5"/>',
  terminal: '<path d="m5 7 5 5-5 5M12 17h7"/>',
  'external-link': '<path d="M14 4h6v6M20 4l-9 9M10 5H5v14h14v-5"/>',
  filter: '<path d="M3 5h18l-7 8v6l-4 2v-8Z"/>',
  zap: '<path d="M13 2 4 14h7l-1 8 9-12h-7l1-8Z"/>',
};
function icon(name, cls) {
  const path = ICONS[name] || ICONS.file;
  return `<svg class="icon${cls ? " " + cls : ""}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
}
const STAGE_ICON = { discussion: "chat", snapshot: "list", draft: "layers", review: "shield",
  spec: "file", plan: "flag", graph: "git-branch", execution: "play", delivery: "check-circle" };
const STAGE_GROUPS = [
  { title: "需求洞察", keys: ["discussion", "snapshot", "draft", "review", "spec"] },
  { title: "任务编排", keys: ["plan", "graph"] },
  { title: "执行交付", keys: ["execution", "delivery"] },
];
const HERO_ICON = {
  "六角色讨论": "chat", "需求输入": "message", "需求快照": "list", "方案草案": "layers",
  "评审整合": "shield", "设计规格": "file", "任务计划": "flag", "依赖编排": "git-branch",
  "执行": "play", "执行与产物": "play", "交付": "check-circle",
  "交付确认": "check-circle", "成品交付与验收": "check-circle",
};
const BUSINESS_PHASES = [
  { key: "requirements", label: "需求澄清", icon: "chat", hint: "讨论与需求快照", stages: ["discussion", "snapshot"] },
  { key: "solution", label: "方案与规格", icon: "file", hint: "方案草案、评审与设计规格", stages: ["draft", "review", "spec"] },
  { key: "plan", label: "计划编排", icon: "git-branch", hint: "任务列表、依赖图与需求覆盖", stages: ["plan", "graph"] },
  { key: "execution", label: "执行监控", icon: "play", hint: "任务看板、列表与事件日志", stages: ["execution"] },
  { key: "delivery", label: "交付验收", icon: "check-circle", hint: "验收结果、交付产物与验收证据", stages: ["delivery"] },
];
function phaseOfStage(key) {
  return BUSINESS_PHASES.find((phase) => phase.stages.includes(key)) || BUSINESS_PHASES[0];
}
const AVATAR_COLORS = ["#E0E7FF", "#D1FAE5", "#FEF3C7", "#EDE9FE", "#CFFAFE", "#FFE4E6"];
const AVATAR_INK = ["#3730A3", "#047857", "#B45309", "#6D28D9", "#0E7490", "#BE123C"];
const ROLE_META = {
  ba: { icon: "target", color: 0 },
  user: { icon: "user", color: 1 },
  tech: { icon: "code", color: 4 },
  innovation: { icon: "sparkles", color: 3 },
  risk: { icon: "alert", color: 5 },
  skeptic: { icon: "search", color: 2 },
  synthesizer: { icon: "layers", color: 3 },
  host: { icon: "flag", color: 0 },
  human: { icon: "user", color: 4 },
};
function roleAvatar(roleId, name, cls = "") {
  const meta = ROLE_META[roleId] || { color: 0 };
  const idx = meta.color % AVATAR_COLORS.length;
  const label = String(name || roleId || "?").trim().slice(0, 1) || "?";
  return `<span class="avatar${cls ? " " + cls : ""}" style="background:${AVATAR_COLORS[idx]};color:${AVATAR_INK[idx]}">${esc(label)}</span>`;
}
function roleDisplayName(id, data) {
  if (id === "synthesizer") return "综合者";
  if (id === "human") return "人工";
  if (id === "system") return "系统";
  return (data && data.disc && data.disc.roles || []).find((r) => r.id === id)?.name
    || (data && data.matrix && data.matrix.roles || []).find((r) => r.id === id)?.name
    || ({ ba: "需求分析", user: "用户视角", tech: "技术专家", innovation: "创新顾问",
      risk: "风险评估", skeptic: "质疑者", host: "主持人" }[id]) || id || "未知角色";
}

/* ---------- 阶段页：每页只放该阶段的内容 ---------- */
function renderView() {
  if (S.view === "overview" || S.view === "records") {
    $("#view-graph").hidden = $("#view-board").hidden = true;
    const host = $("#view-process");
    host.hidden = false;
    setHTMLIfChanged(host, S.view === "overview" ? pageOverview() : pageRecords());
    if (S.importing && S.mode === "live") renderOverlay();
    else $("#overlay").hidden = true;
    return;
  }
  if (S.view === "panorama") {
    $("#view-graph").hidden = $("#view-board").hidden = $("#overlay").hidden = true;
    const host = $("#view-process");
    host.hidden = false;
    capturePanScroll(host);
    if (setHTMLIfChanged(host, panorama())) bindPanorama(host);
    return;
  }
  if (S.stage === "execution" && (!S.execView || S.execView === "board")) {
    $("#view-graph").hidden = true;
    $("#view-process").hidden = true;
    const boardHost = $("#view-board");
    boardHost.hidden = false;
    renderExecutionBoard();
    renderOverlay();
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
    const opened = new Set(Array.from(stageHost.querySelectorAll("details[open][data-detail-key]"),
      el => el.dataset.detailKey));
    if (setHTMLIfChanged(stageHost, stagePage(S.stage))) {
      stageHost.querySelectorAll("details[data-detail-key]").forEach(el => { el.open = opened.has(el.dataset.detailKey); });
    }
    if (S.stage === "spec" || S.stage === "snapshot") {
      const feedbackRunId = stageHost.querySelector?.("[data-feedback-run]")?.dataset?.feedbackRun;
      if (feedbackRunId) void loadFeedback(feedbackRunId);
    }
    if (S.stage === "discussion" && !fullReplay()) {
      const feedbackRunId = runIdOf();
      if (feedbackRunId) void loadFeedback(feedbackRunId);
    }
  }
  renderOverlay();
}

function gateStage(type) {
  return {plan_approval: "graph", task_execution: "execution", task_failed: "execution",
    scaffold_failed: "execution", delivery_confirm: "delivery",
    baseline_approval: "delivery"}[type]
    || (String(type || "").startsWith("t_acc_") ? "execution" : "plan");
}

/* scaffold_failed（重试检查）与 t_acc_*（重新验收）人工门：后端要求发 human_op + action:"approve" 触发重检，禁止发 retry */
function isRecheckGateType(gateType) {
  const gt = String(gateType || "");
  return gt === "scaffold_failed" || gt.startsWith("t_acc_");
}

function isTaskExecutionGate(wait, taskId = null) {
  return Boolean(wait && wait.gate_type === "task_execution"
    && (taskId == null || wait.object_id === taskId));
}

function recheckGateButtons(wait, small = false) {
  if (!wait || S.mode !== "live" || !isRecheckGateType(wait.gate_type)) return "";
  const gt = String(wait.gate_type || "");
  const isTacc = gt.startsWith("t_acc_");
  const approveLabel = isTacc ? "重新验收" : "重新检查";
  const cls = small ? " small" : "";
  const id = esc(wait.object_id || "");
  const gateAttr = esc(gt);
  return `<button class="btn primary${cls}" data-gate-op="approve" data-gate-type="${gateAttr}" data-gate-object="${id}">${approveLabel}</button>`
    + `<button class="btn ghost${cls}" data-gate-op="reject" data-gate-type="${gateAttr}" data-gate-object="${id}">驳回 / 中止</button>`;
}

function gateBanner(wait) {
  if (!wait) return "";
  const waitStage = gateStage(wait.gate_type);
  const waitName = STAGES[STAGE_INDEX[waitStage]].name;
  const gotoBtn = waitStage !== S.stage || S.view === "panorama"
    ? `<button class="btn primary small" data-goto-wait="${waitStage}">去「${esc(waitName)}」处理</button>` : "";
  const taskExecBtn = S.mode === "live" && isTaskExecutionGate(wait) && wait.object_id
    ? `<button class="btn primary small" data-task-op="approve" data-task-id="${esc(wait.object_id)}">批准放行</button>`
      + `<button class="btn ghost small" data-task-op="return" data-task-id="${esc(wait.object_id)}">退回</button>`
      + `<button class="btn ghost small" data-task-op="skip" data-task-id="${esc(wait.object_id)}">跳过</button>`
    : "";
  const taskFailedChangeBtn = S.mode === "live" && wait.gate_type === "task_failed"
    ? `<button class="btn ghost small" data-change="1" title="按受影响模块重新打开源码任务进行定向修改并重跑验收">修改现有工程</button>`
    : "";
  const gateActions = (recheckGateButtons(wait, true) || taskExecBtn) + taskFailedChangeBtn;
  const actionWrap = (gateActions || gotoBtn)
    ? `<div class="gate-banner-actions">${gateActions}${gotoBtn}</div>` : "";
  const reasons = new Set([wait.detail, wait.reason].map(value => String(value || "").trim()).filter(Boolean));
  if (wait.gate_type === "task_failed" && (!reasons.size || [...reasons].every(text => GENERIC_FAILURE.test(text)))) {
    reasons.add(failureReasonOf(wait, taskById(wait.object_id)));
  } else if (wait.gate_type === "scaffold_failed" && !reasons.size) {
    const scEv = [...viewEvents()].reverse().find(
      (e) => (e.action === "scaffold_failed" || e.action === "profile_validation_failed") && e.detail
    );
    if (scEv && scEv.detail) reasons.add(String(scEv.detail).trim());
  }
  const isTaccGate = String(wait.object_id || "").startsWith("T-ACC") || isRecheckGateType(wait.gate_type);
  const taccFailures = isTaccGate && Array.isArray(S.beta?.report?.failures) ? S.beta.report.failures : [];
  const taccDetailHtml = taccFailures.length
    ? `<span class="fail-reason">T-ACC 阻断明细：${esc(taccFailures.slice(0, 4).map((row) => {
        const code = row.code || "FAILED";
        const target = row.target || row.module_id || row.file || "";
        const actual = row.detail || row.message || row.actual || "";
        return `${code}${target ? ` (${target})` : ""}${actual ? `：${actual}` : ""}`;
      }).join("；"))}</span>`
    : "";
  const hintHtml = wait.gate_type === "task_failed" && String(wait.object_id || "").startsWith("T-ACC")
    ? `<span class="muted" style="display:block;margin-top:4px">处理指引：点击「修改现有工程」可按上述阻断模块勾选重开对应源码任务并附修改说明，完成后自动重跑验收。</span>`
    : "";
  return `<div class="gate-banner">${icon("alert")}
    <span>流程停在人工门：<b>${esc(humanGateTitle(wait.gate_type))}</b>（${esc(wait.object_id || "")}），系统不会自己继续。
      ${reasons.size ? `<span class="fail-reason">具体原因：${esc([...reasons].join("\n"))}</span>` : ""}${taccDetailHtml}${hintHtml}</span>
    ${actionWrap}</div>`;
}

function isRecoveryBlocked(state) {
  const s = state || viewState() || {};
  const rs = String(s.recovery_state || "").toLowerCase();
  return rs === "recovery_required" || rs === "db_recovery_required" || Boolean(s.recovery_blocker);
}

function renderGenerationAndRecoveryBars() {
  const state = viewState() || {};
  const recHost = $("#recoveryBanner");
  if (recHost) {
    const blocked = isRecoveryBlocked(state);
    recHost.hidden = !blocked;
    if (blocked) {
      const rs = String(state.recovery_state || "recovery_required").toUpperCase();
      const reason = String(state.recovery_reason || state.recovery_blocker?.reason || "检测到未完成或冲突的持久化事务现场，已阻断全部写入与交付。");
      const artifact = String(state.recovery_blocker?.journal_path || state.recovery_blocker?.backup_path || "");
      const html = `<div>
        <strong>${icon("alert")} 恢复阻断（${esc(rs)}）</strong>
        <span style="margin-left:8px">${esc(reason)}</span>
        ${artifact ? `<div class="recovery-meta">现场保留路径：${esc(artifact)}</div>` : ""}
      </div>
      <span class="badge failed">全写与交付已锁定</span>`;
      setHTMLIfChanged(recHost, html);
    } else {
      setHTMLIfChanged(recHost, "");
    }
  }

  const genHost = $("#generationBar");
  if (genHost) {
    const gens = (state.generations && typeof state.generations === "object") ? state.generations : {};
    const delivered = state.last_delivered_generation || gens.last_delivered_generation || null;
    const active = state.active_generation || gens.active_generation || null;
    const pending = state.pending_generation || gens.pending_generation || null;
    const repairOrigin = state.repair_origin || state.active_repair_intent?.repair_origin || "";
    const hasGenInfo = Boolean(delivered || active || pending || repairOrigin);
    genHost.hidden = !hasGenInfo;
    if (hasGenInfo) {
      const labelOf = (g) => {
        if (!g) return "";
        if (typeof g === "string") return g;
        const id = g.generation_id || g.id || g.version || "";
        const st = g.status || g.phase || "";
        return st ? `${id} (${st})` : String(id);
      };
      const pills = [];
      if (delivered) pills.push(`<span class="gen-pill delivered" data-gen-delivered>已交付代：${esc(labelOf(delivered))}</span>`);
      if (active) pills.push(`<span class="gen-pill" data-gen-active>活动代：${esc(labelOf(active))}</span>`);
      if (pending) pills.push(`<span class="gen-pill pending" data-gen-pending>待审/升级代：${esc(labelOf(pending))}</span>`);
      if (repairOrigin) pills.push(`<span class="gen-pill pending" data-repair-origin="${esc(repairOrigin)}">返修来源：${esc(repairOrigin === "t_acc_failed" ? "首次 T-ACC 失败 (draft)" : (repairOrigin === "final_review_issues" ? "最终评审阻塞 (verified)" : repairOrigin))}</span>`);
      const switcher = pending ? `<div class="gen-switcher">
        <button type="button" class="chip ${S.generationView !== "pending" ? "on" : ""}" data-gen-view="active">查看活动代</button>
        <button type="button" class="chip ${S.generationView === "pending" ? "on" : ""}" data-gen-view="pending">查看待审代</button>
      </div>` : "";
      const html = `<div class="gen-pills">${pills.join("")}</div>${switcher}`;
      setHTMLIfChanged(genHost, html);
    } else {
      setHTMLIfChanged(genHost, "");
    }
  }
}

function renderStageHead() {
  const host = $("#stageHead");
  let html = "";
  if (S.view === "overview" || S.view === "records") {
    const title = S.view === "overview" ? "运行总览" : "运行记录";
    const lead = S.view === "overview" ? "先看当前进度、阻塞、下一步和需要处理的问题；完整明细进入各业务页面。" : "需求模块历史运行与工作流存档分开列出，当前运行状态单独显示。";
    html = `<div class="sh-main"><span class="sh-icon">${icon(S.view === "overview" ? "flag" : "list")}</span>
      <div class="sh-text"><h2>${esc(title)}</h2><p>${esc(lead)}</p></div></div>
      <div class="sh-actions"><button class="btn ghost small" data-refresh-records="1" ${S.view === "records" ? "" : "hidden"}>刷新</button></div>`;
  } else if (S.view === "panorama") {
    const modeLabel = S.overviewMode === "expanded"
      ? "全部展开 · 9 阶段子图同屏"
      : (S.overviewMode.startsWith("drill:")
        ? `阶段子图 · ${(STAGES.find((s) => s.key === S.overviewMode.slice(6)) || {}).name || S.overviewMode.slice(6)}`
        : "精简总览 · 双泳道全景与人工门");
    const banner = gateBanner(stageWaitingGate());
    html = `
      <div class="sh-main">
        <span class="sh-icon">${icon("layers")}</span>
        <div class="sh-text"><h2>全景流程图</h2><p>${esc(modeLabel)}${S.mode === "replay" && S.replay ? ` · 回放 seq ${S.replay.seq}` : ""}</p></div>
      </div>
      ${handoffStrip()}
      ${banner || specGateBanner(true)}`;
  } else {
    const stages = displayStages();
    const stage = stages.find((row) => row.key === S.stage) || stages[0];
    const labels = { done: "已完成", running: "进行中", waiting: "等待人工",
      failed: "失败", blocked: "阻塞", pending: "未开始", skipped: "跳过" };
    const banner = gateBanner(stageWaitingGate());
    const execStall = stage.key === "execution" ? computeExecutionStall(viewState()) : null;
    const stallPill = execStall
      ? `<span class="pill blocked stall-pill" data-stall-pill title="${esc(executionStallMessage(execStall))}">疑似卡住 · ${execStall.minutes}分${execStall.seconds}秒</span>`
      : "";
    html = `
      <div class="sh-main">
        <span class="sh-icon">${icon(STAGE_ICON[stage.key] || "file")}</span>
        <div class="sh-text"><h2>${esc(stage.name)}</h2><p>${esc(stage.meta || "")}${S.editing ? " · 编辑中：只能改未开始的任务，已开始的任务请用变更重新入队" : ""}</p></div>
        <span class="pill ${stage.state}">${labels[stage.state] || stage.state}</span>
        ${stallPill}
      </div>
      <div class="sh-actions">${stageActions(stage.key)}</div>
      ${handoffStrip()}
      ${banner || specGateBanner()}`;
  }
  if (!setHTMLIfChanged(host, html)) return;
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
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  const dlv = delivery();
  const isDeliveryRejected = Boolean(dlv && dlv.status === "rejected");
  if (isDeliveryRejected) {
    const reopenable = tasks().filter((t) => t && ["done", "failed", "blocked", "skipped"].includes(t.status));
    const reopenContent = reopenable.length
      ? `<section class="change-reopen-box">
          <h4>选择需要返修重开的任务（可选）</h4>
          <div class="change-reopen-list">${reopenable.map((t) => {
            const checked = ["failed", "blocked"].includes(t.status) ? " checked" : "";
            return `<label class="change-reopen-item">
              <input type="checkbox" data-change-reopen value="${esc(t.task_id)}"${checked} />
              <span class="mono">${esc(t.task_id)}</span>
              <span class="change-reopen-name">${esc(t.name || "")}</span>
              ${badge(t.status)}
            </label>`;
          }).join("")}</div>
        </section>`
      : "";
    openModal({
      title: "发起返修 / 变更",
      hint: "交付已退回，实例处于「阻塞（待返修）」状态。可勾选需要重新打开的目标任务进行返修（或留空按说明做影响分析），后端会自动保存返修前检查点并重新执行以生成新交付。",
      content: reopenContent,
      confirmLabel: "提交返修 / 变更",
      needReason: true,
      requireText: true,
      reasonLabel: "返修 / 变更说明（必填）",
      onOk: async (reason) => {
        const reopenIds = Array.from(document.querySelectorAll?.("#modalPreview input[data-change-reopen]:checked") || [])
          .map((el) => el.value)
          .filter(Boolean);
        const payload = {
          type: "change", change_id: `CR-${Date.now()}`,
          change_type: "task", summary: reason,
        };
        if (reopenIds.length) payload.reopen = reopenIds;
        await postJson("/api/events", payload);
        toast(reopenIds.length
          ? `返修已提交，已重新打开 ${reopenIds.length} 个任务进入调度`
          : "变更已提交，相关任务重新进入调度", "ok");
        await pollProgress();
      },
    });
    return;
  }
  const allTasks = tasks().filter((t) => t && t.task_id && !/^T-ACC-R\d+$/i.test(String(t.task_id)));
  const preselected = new Set();
  if (S.selected?.type === "task" && S.selected.id) {
    preselected.add(S.selected.id);
  } else {
    const taccFails = Array.isArray(S.beta?.report?.failures) ? S.beta.report.failures : [];
    const failTokens = new Set();
    for (const row of taccFails) {
      for (const raw of [row?.target, row?.module_id, row?.actual, row?.file]) {
        const s = String(raw || "").trim();
        if (s) {
          failTokens.add(s);
          if (s.startsWith("MOD-")) failTokens.add(s.slice(4));
        }
      }
    }
    for (const t of allTasks) {
      if (t.kind !== "code") continue;
      const refs = [...(t.design_refs || []), ...(t.write_paths || []), t.deliverable || ""].map(String);
      if (refs.some((r) => failTokens.has(r) || [...failTokens].some((tok) => tok && r.includes(tok)))) {
        preselected.add(t.task_id);
      }
    }
    if (!preselected.size) {
      allTasks.filter((t) => ["failed", "blocked"].includes(t.status)).forEach((t) => preselected.add(t.task_id));
    }
  }
  const codeTasks = allTasks.filter((t) => (t.kind || "code") === "code");
  const otherTasks = allTasks.filter((t) => (t.kind || "code") !== "code");
  const orderedTasks = [...codeTasks, ...otherTasks];
  const renderTaskRow = (t) => {
    const checked = preselected.has(t.task_id) ? " checked" : "";
    const fileHint = (Array.isArray(t.write_paths) && t.write_paths.length ? t.write_paths[0] : (t.deliverable || ""));
    return `<label class="change-reopen-item">
      <input type="checkbox" data-change-target value="${esc(t.task_id)}"${checked} />
      <span class="mono">${esc(t.task_id)}</span>
      <span class="change-reopen-name">${esc(t.name || "")}${fileHint ? ` <small class="muted mono">(${esc(fileHint)})</small>` : ""}</span>
      ${badge(t.status)}
    </label>`;
  };
  const selectContent = orderedTasks.length
    ? `<section class="change-reopen-box">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
          <h4 style="margin:0">勾选需要修改并重开的目标任务（建议只选对应源码任务）</h4>
          <span style="display:flex;gap:6px">
            <button type="button" class="btn ghost small" onclick="document.querySelectorAll('#modalPreview input[data-change-target]').forEach(el=>{el.checked=true;})">全选</button>
            <button type="button" class="btn ghost small" onclick="document.querySelectorAll('#modalPreview input[data-change-target]').forEach(el=>{el.checked=false;})">清空</button>
          </span>
        </div>
        <div class="change-reopen-list" style="max-height:240px;overflow:auto">${orderedTasks.map(renderTaskRow).join("")}</div>
      </section>`
    : "";
  openModal({
    title: "预览修改范围",
    hint: "勾选要修改的任务并填写说明，先查看影响范围，确认后才重开任务；新增功能请使用「修订规格」。",
    content: selectContent,
    needReason: true,
    requireText: true,
    reasonLabel: "变更内容（必填）",
    onOk: async (reason) => {
      const ids = Array.from(document.querySelectorAll?.("#modalPreview input[data-change-target]:checked") || [])
        .map((el) => el.value)
        .filter(Boolean);
      if (!ids.length) {
        toast("请至少勾选一个目标任务", "error");
        throw new Error("请至少勾选一个目标任务");
      }
      const preview = await postJson("/api/change/preview", {
        summary: reason, task_ids: ids, signals: {local_fix: ids.length === 1, modules_touched: ids.length},
      });
      setTimeout(() => confirmChangePreview(preview), 0);
    },
  });
}

function confirmChangePreview(preview) {
  const names = ids => ids.map(id => taskById(id)?.name || id).join("、") || "无";
  openModal({
    title: `确认变更 · ${preview.classification.tier}`,
    hint: `${preview.classification.reason}。重新执行：${names(preview.impacted_task_ids)}。保留：${names(preview.retained_task_ids)}。${preview.proposed_spec ? "修订规格还需确认新计划。" : "旧证据保留为历史，新版本需要复验。"}`,
    needReason: false,
    onOk: async () => {
      await postJson("/api/change/confirm", {change_id: preview.change_id, expected_baseline: preview.baseline_hash});
      S.workspaceLoaded = false;
      await pollProgress();
      toast("已确认变更", "ok");
    },
  });
}

function requestSpecRevision() {
  openModal({
    title: "修订当前工程规格",
    hint: "粘贴同一项目已签核的下一版规格。系统先比较模块与依赖，保留无关源码，并重新验证最终工程。",
    needReason: true, reasonLabel: "修改目的", requireText: true,
    textLabel: "已签核的下一版规格 JSON", textValue: "",
    onOk: async (reason, text) => {
      let spec;
      try { spec = JSON.parse(text); } catch { throw new Error("规格不是有效的 JSON"); }
      const preview = await postJson("/api/change/preview", {summary: reason, spec});
      setTimeout(() => confirmChangePreview(preview), 0);
    },
  });
}

/* ---------------------------------------------------------------- A1 局部返修反馈抽屉 */
const FEEDBACK_STATUS_LABEL = {
  planning: "AI 规划中",
  ready: "变更计划待批准",
  awaiting_plan_approval: "待新计划审批",
  executing: "局部返修执行中",
  verifying: "独立验收复核中",
  awaiting_user: "待确认新交付",
  completed: "迭代已完成",
  failed: "规划失败",
  discarded: "已放弃",
  superseded_by_next_feedback: "已被新反馈替代",
};
const TXN_STATUS_LABEL = {
  preparing: "准备中",
  prepared: "事务已准备",
  checkpoint_created: "已建快照",
  applying: "应用变更中",
  applied: "变更已应用",
  execution_started: "已启动执行",
  aborted: "已中止",
};
const FEEDBACK_ERROR_LABEL = {
  PREVIEW_STOP_FAILED: "停止旧预览进程失败（原交付未被修改，请关闭占用端口后重试）",
  CHANGE_VERSION_STALE: "工程或草案版本已变化，请刷新后重新规划",
  CHANGE_WRITER_ACTIVE: "当前工程正在执行或锁定中，暂不能提交或确认反馈",
  FROZEN_FILE_TAMPERED: "规划或修改触及冻结保护路径，已拦截",
  SPEC_APPROVAL_REQUIRED: "规格升版未通过独立复审或需要规格审批",
  UNSUPPORTED_CHANGE_SCOPE: "受影响范围没有可安全修改的产品文件路径",
  PROVIDER_UNAVAILABLE: "模型服务不可用或调用预算已耗尽",
  INVALID_FEEDBACK: "反馈内容不完整，请补充标题与描述",
};
let fbPollTimer = null;

function newBlankFeedbackItem() {
  return { kind: "bug_fix", title: "", description: "", page_or_route: "", expected_behavior: "", error_log: "" };
}

function canOpenFeedbackDrawer(p, dlv) {
  if (!p || S.mode !== "live") return false;
  const d = dlv || p.delivery || null;
  return p.status === "delivery_pending"
    || p.status === "completed"
    || (p.status === "blocked" && Boolean(d && d.status === "rejected"))
    || Boolean(p.active_feedback_id);
}

function feedbackErrorText(code, fallback) {
  const c = String(code || "").trim();
  if (c && FEEDBACK_ERROR_LABEL[c]) {
    return fallback && fallback !== c ? `${FEEDBACK_ERROR_LABEL[c]}（${c}：${fallback}）` : `${FEEDBACK_ERROR_LABEL[c]}（${c}）`;
  }
  return c && fallback && fallback !== c ? `${c}：${fallback}` : (fallback || c || "操作失败");
}

function stopFeedbackPoll() {
  if (fbPollTimer) {
    clearTimeout(fbPollTimer);
    fbPollTimer = null;
  }
}

function setFeedbackDrawerError(msg) {
  S.feedbackForm.error = msg || "";
  const el = $("#fbError");
  if (!el) return;
  el.textContent = S.feedbackForm.error;
  el.hidden = !S.feedbackForm.error;
}

function switchFeedbackMode(mode) {
  S.feedbackForm.mode = mode === "manual" ? "manual" : "natural";
  const isNatural = S.feedbackForm.mode === "natural";
  const tabN = $("#fbTabNatural");
  const tabM = $("#fbTabManual");
  const paneN = $("#fbPaneNatural");
  const paneM = $("#fbPaneManual");
  if (tabN) { tabN.classList.toggle("on", isNatural); tabN.setAttribute("aria-selected", isNatural ? "true" : "false"); }
  if (tabM) { tabM.classList.toggle("on", !isNatural); tabM.setAttribute("aria-selected", !isNatural ? "true" : "false"); }
  if (paneN) paneN.hidden = !isNatural;
  if (paneM) paneM.hidden = isNatural;
}

function renderFeedbackFormItems() {
  const host = $("#fbItemsList");
  if (!host) return;
  if (!Array.isArray(S.feedbackForm.items) || !S.feedbackForm.items.length) {
    S.feedbackForm.items = [newBlankFeedbackItem()];
  }
  const items = S.feedbackForm.items;
  host.innerHTML = items.map((item, idx) => `
    <div class="fb-item-card" data-fb-item-idx="${idx}">
      <div class="fb-item-head">
        <strong>意见 #${idx + 1}</strong>
        ${items.length > 1 ? `<button class="btn ghost small" type="button" data-fb-remove-item="${idx}">移除</button>` : ""}
      </div>
      <div class="fb-item-grid">
        <label class="field">
          <span>类型</span>
          <select data-fb-field="kind" data-fb-idx="${idx}">
            <option value="bug_fix"${item.kind !== "enhancement" && item.kind !== "new_feature" ? " selected" : ""}>缺陷修复 (bug_fix)</option>
            <option value="enhancement"${item.kind === "enhancement" ? " selected" : ""}>功能优化 (enhancement)</option>
            <option value="new_feature"${item.kind === "new_feature" ? " selected" : ""}>新增功能（合规规格升版）</option>
          </select>
        </label>
        <label class="field">
          <span>标题（必填）</span>
          <input type="text" data-fb-field="title" data-fb-idx="${idx}" maxlength="160" value="${esc(item.title || "")}" placeholder="例如：选课页面筛选按钮无响应" />
        </label>
      </div>
      <label class="field" style="margin-top:8px">
        <span>问题描述 / 预期改进（必填）</span>
        <textarea rows="3" data-fb-field="description" data-fb-idx="${idx}" placeholder="描述现象、复现步骤或期望的页面/接口行为">${esc(item.description || "")}</textarea>
      </label>
      <div class="fb-item-opt">
        <label class="field">
          <span>页面 / 路由（可选）</span>
          <input type="text" data-fb-field="page_or_route" data-fb-idx="${idx}" value="${esc(item.page_or_route || "")}" placeholder="例如：/courses 或 登录页" />
        </label>
        <label class="field">
          <span>期望行为（可选）</span>
          <input type="text" data-fb-field="expected_behavior" data-fb-idx="${idx}" value="${esc(item.expected_behavior || "")}" placeholder="例如：点击后按院系过滤课程列表" />
        </label>
      </div>
      <label class="field" style="margin-top:8px">
        <span>报错信息 / 日志（可选）</span>
        <textarea rows="2" data-fb-field="error_log" data-fb-idx="${idx}" placeholder="如有控制台报错或接口响应，可粘贴于此">${esc(item.error_log || "")}</textarea>
      </label>
    </div>`).join("");
}

function renderFeedbackManualTasks() {
  const host = $("#fbManualTasks");
  if (!host) return;
  const reopenable = tasks().filter((t) => t && ["done", "failed", "blocked", "skipped"].includes(t.status));
  const selectedSet = new Set(S.feedbackForm.manualSelectedIds || []);
  if (!reopenable.length) {
    host.innerHTML = `<p class="muted">当前没有可重新打开的任务。</p>`;
  } else {
    host.innerHTML = `<div class="change-reopen-list">${reopenable.map((t) => {
      const checked = selectedSet.has(t.task_id) ? " checked" : "";
      return `<label class="change-reopen-item">
        <input type="checkbox" data-fb-manual-task value="${esc(t.task_id)}"${checked} />
        <span class="mono">${esc(t.task_id)}</span>
        <span class="change-reopen-name">${esc(t.name || "")}</span>
        ${badge(t.status)}
      </label>`;
    }).join("")}</div>`;
  }
  const reasonEl = $("#fbManualReason");
  if (reasonEl && reasonEl.value !== (S.feedbackForm.manualReason || "")) {
    reasonEl.value = S.feedbackForm.manualReason || "";
  }
}

function renderFeedbackDetailAndHistory() {
  const detailHost = $("#fbActiveDetail");
  const bannerHost = $("#fbStatusBanner");
  const historyHost = $("#fbHistoryWrap");
  const submitBtn = $("#fbSubmitPlan");
  if (!detailHost || !bannerHost || !historyHost) return;

  const listData = S.feedbackForm.listData;
  const detail = S.feedbackForm.detailData;
  const iterPayload = S.feedbackForm.iterationData;
  const fb = detail && detail.feedback ? detail.feedback : null;
  const draft = detail && detail.draft ? detail.draft : null;
  const txn = (detail && detail.transaction) || (iterPayload && iterPayload.transaction) || null;
  const iteration = iterPayload && iterPayload.iteration ? iterPayload.iteration : null;
  const p = viewState() || {};

  const canStart = listData ? Boolean(listData.can_start_feedback) : canOpenFeedbackDrawer(p);
  if (submitBtn) {
    submitBtn.disabled = Boolean(S.feedbackForm.submitting || !canStart || (fb && fb.status === "planning"));
    submitBtn.textContent = S.feedbackForm.submitting ? "提交中…" : "提交意见并生成变更计划";
  }

  const bannerParts = [];
  if (p.iteration_id) bannerParts.push(`当前迭代：<span class="mono">${esc(p.iteration_id)}</span>${p.iteration_phase ? `（${esc(p.iteration_phase)}）` : ""}`);
  if (p.rollback_required) bannerParts.push(`<span class="pill blocked">检测到未完成返修状态，建议回滚到迭代前快照</span>`);
  if (listData && listData.model_usage) {
    bannerParts.push(`模型预算：${esc(listData.model_usage.calls)} / ${esc(listData.model_usage.budget)}`);
  }
  if (!canStart && listData) {
    bannerParts.push(`<span class="muted">当前状态暂不可发起新反馈（需处于待确认交付 / 已完成 / 已退回阻塞且无进行中任务）</span>`);
  }
  bannerHost.hidden = !bannerParts.length;
  bannerHost.innerHTML = bannerParts.length
    ? `<div class="gate-banner" style="margin-bottom:10px"><span>${bannerParts.join(" · ")}</span></div>`
    : "";

  const preCpId = (txn && txn.pre_checkpoint_id)
    || (fb && fb.pre_checkpoint_id)
    || (iteration && iteration.pre_checkpoint_id)
    || "";

  if (!fb) {
    detailHost.hidden = true;
    detailHost.innerHTML = "";
  } else {
    detailHost.hidden = false;
    const statusLabel = FEEDBACK_STATUS_LABEL[fb.status] || fb.status || "未知";
    const isFeatureMode = Boolean(draft && draft.mode === "feature");
    const tier = draft && draft.classification ? (draft.classification.tier || (isFeatureMode ? "feature" : "repair")) : "";
    const tierReason = draft && draft.classification
      ? (draft.classification.reason
        || (Array.isArray(draft.classification.reasons) ? draft.classification.reasons.join("；") : ""))
      : "";
    const requiredApprovals = (draft && draft.classification && Array.isArray(draft.classification.required_approvals) && draft.classification.required_approvals.length)
      ? draft.classification.required_approvals
      : (isFeatureMode ? ["spec_review", "plan_approval", "baseline_approval"] : []);
    const specDiff = (draft && draft.spec_diff && typeof draft.spec_diff === "object") ? draft.spec_diff : null;
    const addedModules = (specDiff && Array.isArray(specDiff.added_modules)) ? specDiff.added_modules : [];
    const modifiedModules = (specDiff && Array.isArray(specDiff.modified_modules)) ? specDiff.modified_modules : [];
    const addedAcceptanceIds = (specDiff && Array.isArray(specDiff.added_acceptance_ids)) ? specDiff.added_acceptance_ids : [];
    const preservedAcceptanceIds = (specDiff && Array.isArray(specDiff.preserved_acceptance_ids)) ? specDiff.preserved_acceptance_ids : [];
    const addedTaskIds = (draft && draft.impact && Array.isArray(draft.impact.added_task_ids)) ? draft.impact.added_task_ids : [];
    const reopened = (draft && draft.impact && Array.isArray(draft.impact.reopened_task_ids)) ? draft.impact.reopened_task_ids : [];
    const retained = (draft && draft.impact && Array.isArray(draft.impact.retained_task_ids)) ? draft.impact.retained_task_ids : [];
    const renumbered = (draft && draft.impact) ? draft.impact.renumbered : null;
    const renumberedText = (() => {
      if (!renumbered) return "";
      if (Array.isArray(renumbered)) {
        if (!renumbered.length) return "";
        return renumbered.map((item) => (typeof item === "string" ? item
          : (item && item.from && item.to ? `${item.from} → ${item.to}` : JSON.stringify(item)))).join("，");
      }
      if (typeof renumbered === "object") {
        const entries = Object.entries(renumbered);
        if (!entries.length) return "";
        return entries.map(([k, v]) => `${k} → ${v}`).join("，");
      }
      return renumbered === true ? "新增任务将按现有最大编号顺移分配" : String(renumbered);
    })();
    const allowedPaths = (draft && Array.isArray(draft.allowed_write_paths)) ? draft.allowed_write_paths : [];
    const protectedPaths = (draft && Array.isArray(draft.protected_paths)) ? draft.protected_paths : [];
    const risks = (draft && Array.isArray(draft.risks)) ? draft.risks : [];
    const instructions = (draft && Array.isArray(draft.repair_instructions)) ? draft.repair_instructions : [];
    const checks = (iteration && iteration.verification && Array.isArray(iteration.verification.feedback_checks))
      ? iteration.verification.feedback_checks : [];

    const txnHtml = txn ? `
      <div class="fb-meta-box" style="margin-top:8px">
        <div><strong>变更事务：</strong><span class="mono">${esc(txn.txn_id || "")}</span> · <span class="badge ${txn.status === "aborted" ? "failed" : (["execution_started", "committed"].includes(txn.status) ? "done" : "running")}">${esc(TXN_STATUS_LABEL[txn.status] || txn.status)}</span>
        ${txn.iteration_id ? ` · 迭代 <span class="mono">${esc(txn.iteration_id)}</span>` : ""}</div>
        ${txn.error_code ? `<div class="fb-txn-err"><strong>事务错误（${esc(txn.error_code)}）：</strong>${esc(feedbackErrorText(txn.error_code, txn.detail))}</div>` : ""}
      </div>` : "";

    const featureBannerHtml = isFeatureMode ? `
      <div class="fb-feature-banner" data-fb-feature-banner>
        <div><span class="badge running">新增功能 · 规格升版</span> 确认后将先进入新计划审批（<code>awaiting_plan_approval</code>），批准新计划后再增量执行。</div>
        <div class="fb-approval-chain">审批链：${esc(requiredApprovals.join(" → "))}</div>
      </div>` : "";

    const specDiffHtml = isFeatureMode && specDiff ? `
      <div class="fb-meta-grid" data-fb-spec-diff>
        <div class="fb-meta-box"><strong>新增模块 (${addedModules.length})</strong>
          <div class="mono">${addedModules.length ? addedModules.map((m) => esc(typeof m === "string" ? m : (m.name || m.id || JSON.stringify(m)))).join(", ") : "无"}</div>
          ${modifiedModules.length ? `<div class="muted" style="margin-top:4px">修改模块 (${modifiedModules.length})：${modifiedModules.map((m) => esc(typeof m === "string" ? m : (m.name || m.id || JSON.stringify(m)))).join(", ")}</div>` : ""}
        </div>
        <div class="fb-meta-box"><strong>新增验收项 (${addedAcceptanceIds.length})</strong>
          <div class="mono">${addedAcceptanceIds.length ? addedAcceptanceIds.map((id) => esc(id)).join(", ") : "无"}</div>
        </div>
        <div class="fb-meta-box"><strong>保留旧验收项</strong>
          <div><strong>${preservedAcceptanceIds.length}</strong> 项旧验收标准保持不变</div>
        </div>
      </div>` : "";

    const featureChangeManifest = (draft && draft.feature_change_manifest && typeof draft.feature_change_manifest === "object")
      ? draft.feature_change_manifest
      : ((p.feature_change_manifest && typeof p.feature_change_manifest === "object") ? p.feature_change_manifest : null);
    const authorizationDiff = (draft && draft.authorization_diff && typeof draft.authorization_diff === "object")
      ? draft.authorization_diff
      : ((p.authorization_diff && typeof p.authorization_diff === "object") ? p.authorization_diff : null);
    const activeRepairOrigin = (txn && txn.repair_origin) || p.repair_origin || "";

    const featureManifestHtml = featureChangeManifest ? `
      <div class="fb-meta-box" style="margin-top:8px" data-feature-change-manifest>
        <strong>特性变更清单（feature_change_manifest）</strong>
        <div class="fb-meta-grid" style="margin-top:6px">
          ${featureChangeManifest.scope_kind ? `<div class="fb-meta-box"><strong>作用域类型</strong><div><span class="scope-chip ${esc(featureChangeManifest.scope_kind)}">${esc(featureChangeManifest.scope_kind)}</span></div></div>` : ""}
          ${featureChangeManifest.data_layer_owner ? `<div class="fb-meta-box"><strong>共享数据层 Owner</strong><div class="mono">${esc(featureChangeManifest.data_layer_owner)}</div></div>` : ""}
          ${Array.isArray(featureChangeManifest.owned_paths) && featureChangeManifest.owned_paths.length ? `<div class="fb-meta-box"><strong>声明路径 (${featureChangeManifest.owned_paths.length})</strong><div class="mono">${featureChangeManifest.owned_paths.map(esc).join(", ")}</div></div>` : ""}
          ${Array.isArray(featureChangeManifest.shared_modules) && featureChangeManifest.shared_modules.length ? `<div class="fb-meta-box"><strong>共享依赖层</strong><div class="mono">${featureChangeManifest.shared_modules.map((m) => esc(typeof m === "string" ? m : (m.id || JSON.stringify(m)))).join(", ")}</div></div>` : ""}
        </div>
      </div>` : "";

    const authDiffHtml = authorizationDiff ? `
      <div class="fb-meta-box" style="margin-top:8px" data-authorization-diff>
        <strong>无循环授权摘要（authorization_diff）</strong>
        <div class="fb-meta-grid" style="margin-top:6px">
          ${authorizationDiff.authorization_hash ? `<div class="fb-meta-box"><strong>authorization_hash</strong><div class="mono" title="${esc(authorizationDiff.authorization_hash)}">${esc(String(authorizationDiff.authorization_hash).slice(0, 16))}…</div></div>` : ""}
          ${authorizationDiff.plan_core_hash ? `<div class="fb-meta-box"><strong>plan_core_hash</strong><div class="mono" title="${esc(authorizationDiff.plan_core_hash)}">${esc(String(authorizationDiff.plan_core_hash).slice(0, 16))}…</div></div>` : ""}
          ${authorizationDiff.pin_version != null ? `<div class="fb-meta-box"><strong>execution_input_pin</strong><div class="mono">v${esc(authorizationDiff.pin_version)}</div></div>` : ""}
          ${activeRepairOrigin ? `<div class="fb-meta-box"><strong>返修来源</strong><div class="mono">${esc(activeRepairOrigin)}</div></div>` : ""}
        </div>
      </div>` : "";

    const draftHtml = draft ? `
      <div style="margin-top:8px">
        ${featureBannerHtml}
        <p style="margin:0 0 6px"><strong>变更摘要：</strong>${esc(draft.summary || "—")}</p>
        ${specDiffHtml}
        ${featureManifestHtml}
        ${authDiffHtml}
        <div class="fb-meta-grid">
          <div class="fb-meta-box"><strong>风险分级 / 模式</strong><div>${esc(tier || "—")} · ${esc(draft.mode || "repair")}</div>${tierReason ? `<div class="muted">${esc(tierReason)}</div>` : ""}</div>
          ${isFeatureMode ? `<div class="fb-meta-box"><strong>新增任务 (${addedTaskIds.length})</strong><div class="mono">${addedTaskIds.length ? addedTaskIds.map((id) => esc(id)).join(", ") : "无"}</div>${renumberedText ? `<div class="muted" style="margin-top:4px">顺移编号：${esc(renumberedText)}</div>` : ""}</div>` : ""}
          <div class="fb-meta-box"><strong>受影响重开任务 (${reopened.length})</strong><div class="mono">${reopened.length ? reopened.map((id) => esc(id)).join(", ") : "无"}</div></div>
          <div class="fb-meta-box"><strong>保留任务 (${retained.length})</strong><div class="mono">${retained.length ? retained.map((id) => esc(id)).join(", ") : "无"}</div></div>
        </div>
        ${!isFeatureMode && renumberedText ? `<div class="fb-meta-box" style="margin-top:8px"><strong>顺移编号提示：</strong>${esc(renumberedText)}</div>` : ""}
        <div class="fb-meta-grid">
          <div class="fb-meta-box"><strong>允许修改路径 (${allowedPaths.length})</strong>
            <ul class="fb-path-list">${allowedPaths.length ? allowedPaths.map((pth) => `<li>${esc(pth)}</li>`).join("") : "<li>—</li>"}</ul>
          </div>
          <div class="fb-meta-box"><strong>冻结保护路径 (${protectedPaths.length})</strong>
            <ul class="fb-path-list">${protectedPaths.length ? protectedPaths.map((pth) => `<li>${esc(pth)}</li>`).join("") : "<li>—</li>"}</ul>
          </div>
        </div>
        ${instructions.length ? `<div class="fb-meta-box" style="margin-top:8px"><strong>修复指令</strong><ul class="fb-path-list">${instructions.map((ins) => {
          const text = typeof ins === "string"
            ? ins
            : (Array.isArray(ins && ins.instructions) ? ins.instructions.join("；") : ((ins && (ins.instruction || ins.summary)) || ""));
          const prefix = ins && typeof ins === "object" && ins.task_id ? `[${ins.task_id}] ` : "";
          return `<li>${esc((prefix + text) || "—")}</li>`;
        }).join("")}</ul></div>` : ""}
        ${risks.length ? `<div class="fb-meta-box" style="margin-top:8px"><strong>风险提示</strong><ul class="fb-path-list">${risks.map((r) => `<li>${esc(typeof r === "string" ? r : JSON.stringify(r))}</li>`).join("")}</ul></div>` : ""}
      </div>` : (fb.status === "planning"
        ? `<p class="muted" style="margin:8px 0 0">AI 正在分析工作区与任务依赖，生成局部返修计划，请稍候（自动轮询中）…</p>`
        : "");

    const fbErrorHtml = fb.status === "failed"
      ? `<div class="fb-txn-err"><strong>规划失败${fb.error_code ? `（${esc(fb.error_code)}）` : ""}：</strong>${esc(feedbackErrorText(fb.error_code, fb.error_message))}</div>`
      : "";

    const checklistRows = checks.length
      ? checks.map((c, i) => {
          const label = c.title || c.feedback_item_id || c.item_id || "反馈项";
          const detailText = c.evidence || c.note || c.reason || "";
          const exitText = (c.exit_code !== undefined && c.exit_code !== null) ? `（exit_code=${c.exit_code}）` : "";
          return `
          <li class="fb-check-item">
            <div><strong>#${i + 1} ${esc(label)}</strong>${detailText || exitText ? `<div class="muted">${esc(detailText)}${esc(exitText)}</div>` : ""}</div>
            ${enumBadge(c.status || c.verdict || "unverified")}
          </li>`;
        }).join("")
      : (Array.isArray(fb.items) && fb.items.length
        ? fb.items.map((it, i) => `
            <li class="fb-check-item">
              <div><strong>#${i + 1} ${esc(it.title || "")}</strong> <span class="badge tone-slate">${esc(it.kind === "new_feature" ? "新增功能" : (it.kind === "enhancement" ? "优化" : "缺陷"))}</span>
              ${it.page_or_route ? `<span class="mono muted"> ${esc(it.page_or_route)}</span>` : ""}
              <div class="muted">${esc(it.description || "")}</div></div>
              <span class="badge unverified">${fb.status === "completed" ? "已交付" : "待验收核对"}</span>
            </li>`).join("")
        : "");

    const confirmBtnText = isFeatureMode
      ? (S.feedbackForm.confirming ? "正在提交规格升版…" : "确认规格升版（随后进入新计划审批）")
      : (S.feedbackForm.confirming ? "正在启动迭代…" : "批准并开始迭代（自动创建快照）");

    const actionBtns = [];
    if (fb.status === "ready" && draft) {
      actionBtns.push(
        `<button class="btn primary" type="button" data-fb-confirm="1" ${S.feedbackForm.confirming ? "disabled" : ""}>${confirmBtnText}</button>`,
        `<button class="btn ghost" type="button" data-fb-discard="1" ${S.feedbackForm.discarding ? "disabled" : ""}>放弃草案</button>`,
      );
    } else if (fb.status === "planning") {
      actionBtns.push(`<button class="btn ghost small" type="button" data-fb-discard="1" ${S.feedbackForm.discarding ? "disabled" : ""}>取消本次规划</button>`);
    }
    if (preCpId && S.activeProjectId) {
      actionBtns.push(`<button class="btn danger" type="button" data-fb-rollback="${esc(preCpId)}">一键回滚到迭代前快照</button>`);
    }

    detailHost.innerHTML = `
      <section class="fb-plan-card" data-fb-plan-card>
        <div class="fb-plan-head">
          <div>
            <strong>反馈单 <span class="mono">${esc(fb.feedback_id)}</span></strong>
            <span class="badge ${fb.status === "failed" ? "failed" : (fb.status === "ready" ? "review" : (fb.status === "completed" ? "done" : "running"))}">${esc(statusLabel)}</span>
            ${fb.revision != null ? `<span class="muted">rev ${esc(fb.revision)}</span>` : ""}
          </div>
          <span class="muted">${fb.updated_at ? fmtClock(fb.updated_at) : ""}</span>
        </div>
        ${fbErrorHtml}
        ${draftHtml}
        ${txnHtml}
        ${checklistRows ? `<div style="margin-top:10px"><strong>意见核对清单</strong><ul class="fb-check-list">${checklistRows}</ul></div>` : ""}
        ${actionBtns.length ? `<div class="fb-plan-actions">${actionBtns.join("")}</div>` : ""}
      </section>`;
  }

  const historyItems = (listData && Array.isArray(listData.items)) ? listData.items : [];
  if (!historyItems.length) {
    historyHost.hidden = true;
    historyHost.innerHTML = "";
  } else {
    historyHost.hidden = false;
    historyHost.innerHTML = `
      <details style="margin-top:12px"${!fb ? " open" : ""}>
        <summary class="muted" style="cursor:pointer">历史反馈记录（${historyItems.length}）</summary>
        ${historyItems.slice(0, 10).map((row) => {
          const title = (Array.isArray(row.items) && row.items[0] && row.items[0].title) || row.feedback_id;
          const activeMark = fb && fb.feedback_id === row.feedback_id ? ' <span class="pill done">当前查看</span>' : "";
          return `<div class="fb-history-row">
            <div><span class="mono">${esc(row.feedback_id)}</span> · <strong>${esc(title)}</strong>${activeMark}
              <span class="badge tone-slate">${esc(FEEDBACK_STATUS_LABEL[row.status] || row.status)}</span></div>
            <button class="btn ghost small" type="button" data-fb-select="${esc(row.feedback_id)}">查看详情</button>
          </div>`;
        }).join("")}
      </details>`;
  }
}

async function refreshFeedbackDrawer() {
  stopFeedbackPoll();
  if (!S.feedbackForm.open) return;
  try {
    const listData = await getJson("/api/feedback");
    S.feedbackForm.listData = listData;
    const p = viewState() || {};
    let targetId = S.feedbackForm.activeFeedbackId
      || (listData && listData.active_feedback && listData.active_feedback.feedback_id)
      || p.active_feedback_id
      || "";
    if (targetId) {
      S.feedbackForm.activeFeedbackId = targetId;
      try {
        S.feedbackForm.detailData = await getJson(`/api/feedback/${encodeURIComponent(targetId)}`);
      } catch {
        S.feedbackForm.detailData = null;
      }
    } else {
      S.feedbackForm.detailData = null;
    }
    const detail = S.feedbackForm.detailData;
    const iterId = (detail && detail.transaction && detail.transaction.iteration_id)
      || (detail && detail.feedback && detail.feedback.iteration_id)
      || (p.iteration_id && p.iteration_id !== "IT-0001" ? p.iteration_id : "")
      || "";
    if (iterId) {
      try {
        S.feedbackForm.iterationData = await getJson(`/api/iterations/${encodeURIComponent(iterId)}`);
      } catch {
        S.feedbackForm.iterationData = null;
      }
    } else {
      S.feedbackForm.iterationData = null;
    }
    renderFeedbackDetailAndHistory();
    const fbStatus = detail && detail.feedback ? detail.feedback.status : "";
    const txnStatus = (detail && detail.transaction ? detail.transaction.status : "")
      || (S.feedbackForm.iterationData && S.feedbackForm.iterationData.transaction ? S.feedbackForm.iterationData.transaction.status : "");
    if (
      S.feedbackForm.open
      && (["planning", "executing", "verifying"].includes(fbStatus)
        || ["preparing", "prepared", "checkpoint_created", "applying", "applied"].includes(txnStatus))
    ) {
      fbPollTimer = setTimeout(() => { void refreshFeedbackDrawer(); }, 1500);
    }
  } catch (error) {
    setFeedbackDrawerError(feedbackErrorText(errorCode(error), errorMessage(error)));
    renderFeedbackDetailAndHistory();
  }
}

function openFeedbackDrawer(initialMode) {
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  if (S.feedbackForm.projectId && S.activeProjectId && S.feedbackForm.projectId !== S.activeProjectId) {
    S.feedbackForm.activeFeedbackId = "";
    S.feedbackForm.listData = null;
    S.feedbackForm.detailData = null;
    S.feedbackForm.iterationData = null;
    S.feedbackForm.idempotencyKey = "";
    S.feedbackForm.idempotencyChangeId = "";
  }
  S.feedbackForm.projectId = S.activeProjectId || "";
  S.feedbackForm.open = true;
  setFeedbackDrawerError("");
  switchFeedbackMode(initialMode || S.feedbackForm.mode || "natural");
  renderFeedbackFormItems();
  renderFeedbackManualTasks();
  renderFeedbackDetailAndHistory();
  const modal = $("#feedbackModal");
  if (modal) modal.hidden = false;
  void refreshFeedbackDrawer();
}

function closeFeedbackDrawer() {
  S.feedbackForm.open = false;
  stopFeedbackPoll();
  const modal = $("#feedbackModal");
  if (modal) modal.hidden = true;
}

async function submitFeedbackPlan() {
  if (S.feedbackForm.submitting) return;
  setFeedbackDrawerError("");
  const cleaned = (S.feedbackForm.items || []).map((it) => {
    const row = {
      kind: ["enhancement", "new_feature"].includes(it.kind) ? it.kind : "bug_fix",
      title: String(it.title || "").trim(),
      description: String(it.description || "").trim(),
    };
    if (String(it.page_or_route || "").trim()) row.page_or_route = String(it.page_or_route).trim();
    if (String(it.expected_behavior || "").trim()) row.expected_behavior = String(it.expected_behavior).trim();
    if (String(it.error_log || "").trim()) row.error_log = String(it.error_log).trim();
    return row;
  }).filter((it) => it.title || it.description);

  if (!cleaned.length || cleaned.some((it) => !it.title || !it.description)) {
    setFeedbackDrawerError("请至少填写 1 条完整意见（标题和描述均为必填）。");
    return;
  }
  S.feedbackForm.submitting = true;
  renderFeedbackDetailAndHistory();
  try {
    const res = await postJson("/api/feedback/plan", { items: cleaned });
    S.feedbackForm.activeFeedbackId = res.feedback_id || "";
    S.feedbackForm.idempotencyKey = "";
    S.feedbackForm.idempotencyChangeId = "";
    S.feedbackForm.items = [newBlankFeedbackItem()];
    renderFeedbackFormItems();
    toast("意见已提交，AI 正在规划变更方案…", "ok");
    await refreshFeedbackDrawer();
    void pollProgress();
  } catch (error) {
    setFeedbackDrawerError(feedbackErrorText(errorCode(error), errorMessage(error)));
  } finally {
    S.feedbackForm.submitting = false;
    renderFeedbackDetailAndHistory();
  }
}

async function confirmActiveFeedback() {
  if (S.feedbackForm.confirming) return;
  const detail = S.feedbackForm.detailData;
  const fb = detail && detail.feedback;
  const draft = detail && detail.draft;
  if (!fb || !draft) return;
  setFeedbackDrawerError("");
  if (S.feedbackForm.idempotencyChangeId !== draft.change_id || !S.feedbackForm.idempotencyKey) {
    S.feedbackForm.idempotencyChangeId = draft.change_id;
    S.feedbackForm.idempotencyKey = `idem_${draft.change_id}_${Date.now()}`;
  }
  const payload = {
    change_id: draft.change_id,
    expected_feedback_revision: fb.revision,
    expected_draft_hash: draft.draft_hash,
    expected_workspace_hash: (draft.base_revision && draft.base_revision.workspace_hash) || "",
    expected_delivery_id: (draft.base_revision && draft.base_revision.delivery_id) || "",
    idempotency_key: S.feedbackForm.idempotencyKey,
  };
  S.feedbackForm.confirming = true;
  renderFeedbackDetailAndHistory();
  try {
    await postJson(`/api/feedback/${encodeURIComponent(fb.feedback_id)}/confirm`, payload);
    toast(
      draft.mode === "feature"
        ? "已确认规格升版，正在生成新计划，请随后完成新计划审批…"
        : "已批准变更计划，正在自动创建保护快照并启动迭代…",
      "ok",
    );
    await refreshFeedbackDrawer();
    void pollProgress();
  } catch (error) {
    setFeedbackDrawerError(feedbackErrorText(errorCode(error), errorMessage(error)));
  } finally {
    S.feedbackForm.confirming = false;
    renderFeedbackDetailAndHistory();
  }
}

async function discardActiveFeedback() {
  if (S.feedbackForm.discarding) return;
  const fb = S.feedbackForm.detailData && S.feedbackForm.detailData.feedback;
  if (!fb) return;
  setFeedbackDrawerError("");
  S.feedbackForm.discarding = true;
  renderFeedbackDetailAndHistory();
  try {
    await postJson(`/api/feedback/${encodeURIComponent(fb.feedback_id)}/discard`, {});
    toast("已放弃变更草案", "ok");
    S.feedbackForm.activeFeedbackId = "";
    S.feedbackForm.detailData = null;
    S.feedbackForm.idempotencyKey = "";
    S.feedbackForm.idempotencyChangeId = "";
    await refreshFeedbackDrawer();
    void pollProgress();
  } catch (error) {
    setFeedbackDrawerError(feedbackErrorText(errorCode(error), errorMessage(error)));
  } finally {
    S.feedbackForm.discarding = false;
    renderFeedbackDetailAndHistory();
  }
}

async function rollbackFromFeedback(checkpointId) {
  if (!checkpointId || !S.activeProjectId) return;
  setFeedbackDrawerError("");
  try {
    await rollbackToCheckpoint(S.activeProjectId, checkpointId);
    await refreshFeedbackDrawer();
  } catch (error) {
    setFeedbackDrawerError(feedbackErrorText(errorCode(error), errorMessage(error)));
  }
}

async function submitManualFeedbackRepair() {
  setFeedbackDrawerError("");
  const reason = String(S.feedbackForm.manualReason || "").trim();
  if (!reason) {
    setFeedbackDrawerError("请填写返修 / 变更说明。");
    return;
  }
  const reopenIds = Array.isArray(S.feedbackForm.manualSelectedIds)
    ? S.feedbackForm.manualSelectedIds.filter(Boolean)
    : [];
  const payload = {
    type: "change",
    change_id: `CR-${Date.now()}`,
    change_type: "task",
    summary: reason,
  };
  if (reopenIds.length) payload.reopen = reopenIds;
  try {
    await postJson("/api/events", payload);
    S.feedbackForm.manualReason = "";
    S.feedbackForm.manualSelectedIds = [];
    toast(reopenIds.length
      ? `手动返修已提交，已重新打开 ${reopenIds.length} 个任务进入调度`
      : "手动返修已提交，相关任务重新进入调度", "ok");
    closeFeedbackDrawer();
    await pollProgress();
  } catch (error) {
    setFeedbackDrawerError(feedbackErrorText(errorCode(error), errorMessage(error)));
  }
}

function isBaselineApprovalPending(p) {
  const state = p || viewState() || {};
  return Boolean(
    state.waiting_on?.gate_type === "baseline_approval"
    || state.baseline_approval?.required
  );
}

function baselineApprovalCard(p) {
  const state = p || viewState() || {};
  if (!isBaselineApprovalPending(state)) return "";
  const wait = state.waiting_on?.gate_type === "baseline_approval" ? state.waiting_on : null;
  const ba = (state.baseline_approval && typeof state.baseline_approval === "object") ? state.baseline_approval : {};
  const iterId = state.iteration_id || ba.iteration_id || wait?.object_id || "";
  const reasons = [wait?.reason, wait?.detail, ba.reason, ba.summary, ba.diff_summary]
    .map((v) => String(v || "").trim())
    .filter((v, idx, arr) => v && arr.indexOf(v) === idx);
  const changedFiles = Array.isArray(ba.changed_files) ? ba.changed_files
    : (Array.isArray(ba.changed_test_files) ? ba.changed_test_files : []);
  const addedTests = Array.isArray(ba.added_tests) ? ba.added_tests : [];
  const modifiedTests = Array.isArray(ba.modified_tests) ? ba.modified_tests : [];
  const form = S.baselineApprovalForm || { approvedBy: "human:成员6", approverToken: "", reason: "", submitting: false, error: "" };
  const readOnly = S.mode !== "live" || isRecoveryBlocked(state);
  const candidateHash = String(ba.candidate_hash || "").trim();
  const policyMigrationHash = String(ba.policy_migration_hash || "").trim();
  const testSourceDiff = ba.test_source_diff;
  const testSourceDiffText = typeof testSourceDiff === "string"
    ? testSourceDiff
    : (testSourceDiff && typeof testSourceDiff === "object" ? JSON.stringify(testSourceDiff, null, 2) : "");
  return `<section class="card baseline-approval-card" data-baseline-approval-card>
    <h4>${icon("shield")}测试基线升版审批 <span class="badge blocked">待审批</span>${iterId ? ` <span class="mono muted">${esc(iterId)}</span>` : ""}${policyMigrationHash ? ' <span class="scope-chip feature">政策迁移 v2→v3</span>' : ""}</h4>
    <p style="margin:6px 0 0">${reasons.length ? esc(reasons.join("；")) : "新功能迭代新增或修改了测试文件，需要人工确认后冻结新测试基线并重新验收。"}</p>
    ${(changedFiles.length || addedTests.length || modifiedTests.length || ba.baseline_version != null || candidateHash) ? `<div class="baseline-meta">
      ${changedFiles.length ? `<div class="baseline-box"><strong>变更测试文件 (${changedFiles.length})</strong><div class="mono">${changedFiles.map(esc).join(", ")}</div></div>` : ""}
      ${addedTests.length ? `<div class="baseline-box"><strong>新增冻结测试 (${addedTests.length})</strong><div class="mono">${addedTests.map(esc).join(", ")}</div></div>` : ""}
      ${modifiedTests.length ? `<div class="baseline-box"><strong>修改测试 (${modifiedTests.length})</strong><div class="mono">${modifiedTests.map(esc).join(", ")}</div></div>` : ""}
      ${ba.baseline_version != null ? `<div class="baseline-box"><strong>基线版本</strong><div class="mono">v${esc(ba.baseline_version)}</div></div>` : ""}
      ${candidateHash ? `<div class="baseline-box"><strong>候选核心摘要（candidate_hash）</strong><div class="mono" title="${esc(candidateHash)}">${esc(candidateHash.slice(0, 16))}…</div></div>` : ""}
    </div>` : ""}
    ${testSourceDiffText ? `<div class="baseline-box" style="margin-top:8px" data-test-source-diff><strong>测试源码差异（test_source_diff · 父基线只读保护）</strong><pre class="test-diff-pre">${esc(testSourceDiffText)}</pre></div>` : ""}
    <div class="baseline-form">
      <label class="field">
        <span>审批人（approved_by）</span>
        <input type="text" id="baselineApprovedBy" data-baseline-approved-by value="${esc(form.approvedBy || "human:成员6")}" ${readOnly || form.submitting ? "disabled" : ""} />
      </label>
      <label class="field">
        <span>成员 6 服务端审批凭据（X-IdeaFlow-Approver-Token）</span>
        <input type="password" id="baselineApproverToken" data-baseline-approver-token value="${esc(form.approverToken || "")}" placeholder="输入服务端配置的成员6审批令牌（可选/生产必填）" autocomplete="off" ${readOnly || form.submitting ? "disabled" : ""} />
      </label>
      <label class="field">
        <span>审批理由（必填）</span>
        <textarea id="baselineApprovalReason" data-baseline-reason rows="2" placeholder="写明核对测试变更后的批准理由（必填）" ${readOnly || form.submitting ? "disabled" : ""}>${esc(form.reason || "")}</textarea>
      </label>
      ${form.error ? `<p class="modal-error" data-baseline-error>${esc(form.error)}</p>` : ""}
      <div class="baseline-actions">
        <button type="button" class="btn primary" data-approve-baseline="1" ${readOnly || form.submitting ? "disabled" : ""}>${form.submitting ? "正在提交审批…" : "批准测试基线升版并重新验收"}</button>
        ${S.mode !== "live" ? '<span class="muted">回放只读模式下不可审批</span>' : (isRecoveryBlocked(state) ? '<span class="muted">恢复阻断中，已锁定审批</span>' : "")}
      </div>
    </div>
  </section>`;
}

async function submitBaselineApproval() {
  if (S.mode !== "live") { toast("回放只读", "error"); return; }
  const p = viewState() || {};
  if (isRecoveryBlocked(p)) { toast("当前处于恢复阻断状态，禁止提交基线审批", "error"); return; }
  const form = S.baselineApprovalForm;
  if (form.submitting) return;
  const iterId = String(p.iteration_id || p.baseline_approval?.iteration_id || p.waiting_on?.object_id || "").trim();
  const approvedByEl = $("#baselineApprovedBy");
  const tokenEl = $("#baselineApproverToken");
  const reasonEl = $("#baselineApprovalReason");
  const approvedBy = String((approvedByEl ? approvedByEl.value : form.approvedBy) || "human:成员6").trim() || "human:成员6";
  const approverToken = String((tokenEl ? tokenEl.value : form.approverToken) || "").trim();
  const reason = String((reasonEl ? reasonEl.value : form.reason) || "").trim();
  form.approvedBy = approvedBy;
  form.approverToken = approverToken;
  form.reason = reason;
  if (!reason) {
    form.error = "请填写批准测试基线升版的审批理由（必填）。";
    toast(form.error, "warn");
    render(true);
    return;
  }
  if (!iterId) {
    form.error = "缺少 iteration_id，无法提交测试基线升版审批。";
    toast(form.error, "error");
    render(true);
    return;
  }
  form.error = "";
  form.submitting = true;
  render(true);
  try {
    const reqHeaders = { "Content-Type": "application/json" };
    if (approverToken) reqHeaders["X-IdeaFlow-Approver-Token"] = approverToken;
    const payload = { approved_by: approvedBy, reason };
    if (p.baseline_approval?.candidate_hash) payload.candidate_hash = p.baseline_approval.candidate_hash;
    await api(`/api/iterations/${encodeURIComponent(iterId)}/approve-baseline`, {
      method: "POST",
      headers: reqHeaders,
      body: JSON.stringify(payload),
    });
    form.reason = "";
    form.error = "";
    S.betaLoaded = false;
    toast("已批准测试基线升版，正在冻结新基线并重新验收…", "ok");
    await pollProgress();
    if (S.feedbackForm.open) void refreshFeedbackDrawer();
  } catch (error) {
    const status = error && error.status;
    if (status === 403) {
      form.error = `审批鉴权失败（403）：请提供有效的成员 6 审批凭据（X-IdeaFlow-Approver-Token）。${errorMessage(error)}`;
    } else if (status === 409) {
      form.error = `审批冲突（409）：工程上下文或审批五元组已变化，请刷新后核对。${errorMessage(error)}`;
    } else {
      form.error = errorMessage(error);
    }
    toast(`测试基线升版审批失败：${form.error}`, "error");
  } finally {
    form.submitting = false;
    render(true);
  }
}

function isReviewDefectsPendingJob(job) {
  if (!job || job.state !== "error") return false;
  const info = jobFailureInfo(job);
  return info && info.stopReason === "review_defects_pending";
}

function reviewDefectsBannerHtml(job) {
  if (!isReviewDefectsPendingJob(job)) return "";
  const info = jobFailureInfo(job);
  const summary = info.remaining.length
    ? `剩余核心问题 ${info.remaining.length} 项：${info.remaining.slice(0, 3).map((row) => row.text).join("；")}`
    : (info.message || "审查发现待修订缺陷，请查看具体问题并修订后重试。");
  return `<div class="gate-banner" data-review-defects-banner="1" role="alert" style="margin-bottom:12px">
    <div>
      <strong>${esc(info.title || "审查发现新缺陷，待修订")}</strong>
      <p style="margin:4px 0 0">${esc(summary)}</p>
      <p class="muted" style="margin:4px 0 0">停止原因：${esc(info.stopReason)} · 当前动作：${esc(info.action || "—")} · 可直接操作下方页面按钮进行修订或查看</p>
    </div>
  </div>`;
}

function deliveryGateCard() {
  const p = viewState() || {}, gate = p.delivery_gate;
  if (!gate) return `<div class="card"><p>当前服务未提供版本验收状态，请刷新或更新服务。</p></div>`;
  const reason = (gate.reasons || []).map(esc).join("；");
  const finalReview = (typeof finalReviewOf === "function" ? finalReviewOf() : null)
    || p.delivery_checks?.final_review || p.final_review || null;
  const frStatus = String(finalReview?.status || finalReview?.verdict || "");
  const frBlocking = Number((finalReview?.counts || {}).blocking || 0);
  const manualGuide = (frStatus === "manual_required" && frBlocking === 0)
    ? `<div class="gate-banner" data-manual-review-guide="1" style="margin:10px 0 6px">
        <div>
          <strong>最终语义评审需人工复核（manual_required，blocking 0）</strong>
          <p style="margin:4px 0 0">${esc(finalReview?.summary || "自动评审未产出自动放行结论，当前交付门禁保持锁定，不会自动放行。")}</p>
          ${Array.isArray(finalReview?.errors) && finalReview.errors.length
            ? `<p class="muted" style="margin:4px 0 0">异常详情：${esc(finalReview.errors.slice(0, 2).join("；"))}</p>` : ""}
          <p class="muted" style="margin:4px 0 0">指引：请先切换到「验收证据」查看评审报告，确认环境/模型恢复后点击「重新验收当前版本」重评；若需修改代码，请点击「退回交付」后发起返修。</p>
          <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" class="btn ghost small" data-delivery-tab="evidence">查看评审报告与证据</button>
            ${S.mode === "live" ? '<button type="button" class="btn primary small" data-delivery-recheck="1">重新运行最终评审</button>' : ""}
          </div>
        </div>
      </div>`
    : "";
  return `<div class="card workflow-quality" role="status">
    <h4>${gate.technical_verified ? "当前工程已通过独立验收" : "当前工程尚未获得有效验收"}</h4>
    <p>${reason || "报告与当前规格、工程、测试基线一致。"}</p>
    ${manualGuide}
    ${S.mode === "live" && tasks().length && tasks().every(t => ["done", "skipped"].includes(t.status))
      ? '<button class="btn ghost" data-delivery-recheck="1">重新验收当前版本</button>' : ""}
    ${p.model_usage ? `<p class="muted">模型调用 ${esc(p.model_usage.calls)} / ${esc(p.model_usage.budget)} · Token 与费用以实际提供的数据为准</p>` : ""}
  </div>`;
}
function stageActions(key) {
  const p = viewState() || {};
  const waiting = p.waiting_on || null;
  const instanceDone = ["completed", "blocked", "aborted"].includes(p.status || "");
  const hasRun = !!(p && p.total);
  const buttons = [];
  if (key === "spec" && S.mode === "live") {
    const gate = specHumanGate();
    if (gate.planFailed) buttons.push('<button class="btn primary small" type="button" data-recover-plan="1">从计划生成恢复</button>');
    else if (gate.ready) buttons.push(specHandoffButton());
    else if (gate.canSubmit) buttons.push(specSubmitOnlyButton());
  }
  if (key === "plan" && S.mode === "live" && planFailureInfo().failed) {
    buttons.push('<button class="btn primary small" type="button" data-recover-plan="1">从计划生成恢复</button>');
  }
  if (["plan", "graph"].includes(key) && S.mode === "live" && waiting?.gate_type === "plan_approval") {
    buttons.push(`<button class="btn primary" data-plan-op="approve">批准并开始执行</button>`,
      `<button class="btn ghost" data-plan-op="plan">退回计划</button>`);
  }
  if (key === "delivery") {
    const dlv = delivery();
    if (dlv && dlv.status === "draft" && p.status === "delivery_pending") {
      buttons.push(`<button class="btn primary" data-deliver="ok" ${p.delivery_gate?.can_confirm ? "" : "disabled"}>确认交付</button>`,
        `<button class="btn danger" data-deliver="no" title="退回会把实例置为「阻塞（待返修）」，不会自动返修；如需返修请使用「发起返修 / 变更」">退回交付</button>`);
    } else if (dlv && dlv.status === "rejected" && S.mode !== "replay") {
      buttons.push(`<span class="pill blocked">交付已退回 · 待返修</span>`,
        `<button type="button" class="btn primary" data-change="1">发起返修 / 变更</button>`);
    }
    if (canOpenFeedbackDrawer(p, dlv)) {
      buttons.push(`<button type="button" class="btn ${p.status === "delivery_pending" ? "subtle" : "primary"}" data-open-feedback="1">提意见 / 迭代优化</button>`);
    }
  }
  if (key === "execution" && waiting && waiting.gate_type === "task_failed") {
    const id = esc(waiting.object_id);
    buttons.push(`<button class="btn primary" data-task-op="approve" data-task-id="${id}">放行</button>`,
      `<button class="btn ghost" data-task-op="retry" data-task-id="${id}">重试</button>`,
      `<button class="btn ghost" data-task-op="skip" data-task-id="${id}">跳过</button>`,
      `<button class="btn ghost" data-change="1" title="按受影响模块重新打开源码任务进行定向修改并重跑验收">修改现有工程</button>`);
  }
  if (key === "execution" && S.mode === "live" && isTaskExecutionGate(waiting) && waiting.object_id) {
    const id = esc(waiting.object_id);
    buttons.push(`<button class="btn primary" data-task-op="approve" data-task-id="${id}">批准放行</button>`,
      `<button class="btn ghost" data-task-op="return" data-task-id="${id}">退回</button>`,
      `<button class="btn ghost" data-task-op="skip" data-task-id="${id}">跳过</button>`);
  }
  if (key === "execution" && S.mode === "live" && waiting && isRecheckGateType(waiting.gate_type)) {
    buttons.push(recheckGateButtons(waiting, false));
  }
  if (["plan", "execution", "delivery"].includes(key) && hasRun && !["running", "waiting_human"].includes(p.status) && S.mode === "live") {
    const rework = p.status === "blocked" && p.delivery && p.delivery.status === "rejected";
    if (!(key === "delivery" && rework)) {
      buttons.push(`<button class="btn ${rework ? "primary" : "ghost"}" data-change="1"${rework ? ' title="交付已退回：重新打开受影响任务进行返修"' : ""}>${rework ? "发起返修 / 变更" : "修改现有工程"}</button>`);
    }
    if (p.spec) buttons.push(`<button class="btn ghost" data-spec-revision="1">修订规格</button>`);
  }
  return buttons.join("");
}

function stagePage(key) {
  let html = "";
  switch (key) {
    case "discussion": html = pageDiscussion(); break;
    case "snapshot": html = pageSnapshot(); break;
    case "draft": html = pageDraft(); break;
    case "review": html = pageReview(); break;
    case "spec": html = pageSpec(); break;
    case "plan": html = pagePlan(); break;
    case "execution": html = pageExecution(); break;
    case "delivery": html = pageDelivery(); break;
    default: html = pageDiscussion();
  }
  const defectBanner = reviewDefectsBannerHtml(viewJob());
  if (defectBanner) {
    if (html.includes('<div class="page">')) {
      html = html.replace('<div class="page">', `<div class="page">${defectBanner}`);
    } else if (/<div class="page"[^>]*>/.test(html)) {
      html = html.replace(/<div class="page"[^>]*>/, (tag) => `${tag}${defectBanner}`);
    } else {
      html = `${defectBanner}${html}`;
    }
  }
  const phaseKey = ["discussion", "snapshot"].includes(key)
    ? "requirements" : (["draft", "review", "spec"].includes(key) ? "solution" : "");
  if (!phaseKey) return html;
  const tabs = phaseTabs(key, phaseKey);
  if (!tabs) return html;
  if (html.includes('<div class="page">')) {
    return html.replace('<div class="page">', `<div class="page">${tabs}`);
  }
  if (/<div class="page"[^>]*>/.test(html)) {
    return html.replace(/<div class="page"[^>]*>/, (tag) => `${tag}${tabs}`);
  }
  return `<div class="page">${tabs}${html}</div>`;
}

const HERO_EYEBROW = {
  "六角色讨论": "STAGE 01 · DISCUSSION", "需求输入": "STAGE 01 · INPUT",
  "需求快照": "STAGE 02 · SNAPSHOT", "方案草案": "STAGE 03 · DRAFTS",
  "评审整合": "STAGE 04 · REVIEW", "设计规格": "STAGE 05 · SPEC",
  "任务计划": "STAGE 06 · PLAN", "依赖编排": "STAGE 07 · GRAPH",
  "执行": "STAGE 08 · EXECUTION", "执行与产物": "STAGE 08 · EXECUTION",
  "交付": "STAGE 09 · DELIVERY", "交付确认": "STAGE 09 · DELIVERY", "成品交付与验收": "STAGE 09 · DELIVERY",
};
function pageHero(title, lead, extra) {
  const leadText = lead == null ? "" : String(lead).trim();
  const extraHtml = extra == null ? "" : String(extra).trim();
  if (!leadText && !extraHtml) return "";
  return `<div class="page-bar">
    <div class="page-bar-lead">${esc(leadText)}</div>
    ${extraHtml ? `<div class="page-bar-actions">${extraHtml}</div>` : ""}
  </div>`;
}

const STAGE_LOGIC = {
  discussion: { input: "一句想法 / 需求文本", process: "六角色独立发散 → 交叉质疑 → 回应 → 方案综合 → 签署", output: "主张、异议、候选方案与讨论纪要" },
  snapshot: { input: "原始需求与澄清答复", process: "抽取 R / C / OQ 条目并确认范围", output: "CONFIRMED 需求快照 + 功能清单" },
  draft: { input: "需求快照与约束", process: "A / B 两组独立出案，互不可见", output: "两份方案草案、决策与舍弃项" },
  review: { input: "A / B 方案草案", process: "多角色按维度评分并标注分歧", output: "推荐基线与评审记录" },
  spec: { input: "推荐方案与需求快照", process: "生成设计规格 → 自审查 → 人工签核", output: "CONFIRMED 规格（JSON / Markdown / PRD）" },
  plan: { input: "已确认设计规格", process: "拆解任务、估时、验收项与依赖计划", output: "可审批的任务计划 PLAN-*" },
  graph: { input: "任务计划", process: "建立依赖边、拓扑分层与并行组", output: "可调度的 DAG 依赖图" },
  execution: { input: "已批准的任务计划", process: "按依赖调度执行、生成产物并记录证据", output: "代码产物、任务证据与 T-ACC 验收结果" },
  delivery: { input: "全部任务终态 + 验收结果", process: "汇总交付清单并由人工确认交付", output: "可下载成品 ZIP、预览文件与验收报告" },
};
function emptyPlaceholder(iconName, heading, hint, extra = "") {
  return `<section class="card placeholder-card">${icon(iconName)}<b>${esc(heading)}</b><p>${esc(hint)}</p>${extra || ""}</section>`;
}
function stageEmpty(title, text, actionsHtml) {
  const key = S.stage || "discussion";
  const actions = actionsHtml ? `<div class="row-actions">${actionsHtml}</div>` : "";
  const head = `<section class="card empty-stage-card"><div class="empty-stage-copy"><span class="hero-icon">${icon(STAGE_ICON[key] || "flag")}</span><div><h3>${esc(title)}</h3><p>${esc(text || "")}</p>${actions}</div></div></section>`;
  let body = `<div class="placeholder-grid">${emptyPlaceholder("list", "等待运行数据", "产生数据后，这里会展示任务、证据和结论。")}${emptyPlaceholder("activity", "最近动态", "运行开始后会出现事件记录。")}</div>`;
  if (key === "discussion") {
    body = `<div class="stage-layout"><div class="stage-main">${emptyPlaceholder("message-circle", "讨论现场", "需求讨论开始后，这里会按角色实时显示发言、结论与待确认事项。")}</div><aside class="stage-side"><div class="role-grid">${["需求分析", "用户视角", "技术专家", "创新顾问", "风险评估", "质疑者"].map((name) => `<div class="role-card placeholder-role"><span class="avatar" style="background:#EEF2FF;color:#6366F1">?</span><div class="role-main"><b>${name}</b><p>等待参与讨论</p></div></div>`).join("")}</div></aside></div>`;
  } else if (key === "snapshot") {
    body = `<div class="stat-strip">${["快照版本 —", "明确要求 0", "约束 0", "待澄清 0", "功能清单 0"].map((label) => `<span class="stat-chip">${label}</span>`).join("")}</div>
      <div class="stage-layout"><div class="stage-main">
        ${emptyPlaceholder("prd", "需求文档 PRD", "生成需求快照后，正式需求 PRD 会直接显示在这里，可切换讨论纪要并下载。")}
        <div class="snap-group-grid">${emptyPlaceholder("target", "明确要求", "需求条目会出现在这里。")}${emptyPlaceholder("shield", "约束", "约束条目会出现在这里。")}${emptyPlaceholder("alert", "待澄清", "待确认问题会出现在这里。")}</div>
      </div><aside class="stage-side">
        ${emptyPlaceholder("package", "需求三件套", "讨论纪要、正式需求 PRD、需求快照 JSON 生成后可预览与下载。")}
      </aside></div>`;
  } else if (key === "draft") {
    body = `<div class="draft-grid">${emptyPlaceholder("layers", "方案 A", "独立出案后显示目标、范围、决策与舍弃项。")}${emptyPlaceholder("layers", "方案 B", "独立出案后显示目标、范围、决策与舍弃项。")}</div>`;
  } else if (key === "review") {
    body = `<div class="review-grid">${emptyPlaceholder("shield", "评审结论", "方案评审完成后，显示推荐基线与分歧摘要。")}${emptyPlaceholder("check-circle", "评分明细", "显示各维度评分、权重与理由。")}</div>`;
  } else if (key === "spec") {
    body = `<div class="stage-layout"><div class="stage-main">${emptyPlaceholder("prd", "设计规格正文", "规格生成后显示整体架构、模块清单、自审查与关键决策。")}${emptyPlaceholder("shield", "自审查明细", "显示覆盖审查、冲突审查与阻断项。")}</div><aside class="stage-side">${emptyPlaceholder("package", "规格导出与追溯", "确认后可导出 Markdown / JSON，并按需求反向追溯。")}</aside></div>`;
  } else if (key === "plan" || key === "graph") {
    body = `<div class="stage-layout"><div class="stage-main">${emptyPlaceholder("flag", "任务清单", "设计规格确认并生成计划后，这里显示任务、状态、依赖、估时与验收项。")}</div><aside class="stage-side">${emptyPlaceholder("git-branch", "依赖与评审", "这里显示 AI 拆解说明、依赖关系与计划评审问题。")}</aside></div>`;
  } else if (key === "execution") {
    body = `<div class="task-board placeholder-board">${["待执行", "执行中", "需要处理", "已完成"].map((title) => `<section class="board-column"><header><b>${title}</b><span class="count">0</span></header><div class="board-column-body"><p class="muted board-empty">暂无任务</p></div></section>`).join("")}</div>`;
  } else if (key === "delivery") {
    body = `<div class="stage-layout"><div class="stage-main">${emptyPlaceholder("play", "运行与实测", "成品生成后可直接运行程序或启动 Web 页面进行实测。")}${emptyPlaceholder("download", "获取与运行成品", "展示压缩包下载、本地路径、启动命令与成品文件列表。")}</div><aside class="stage-side">${emptyPlaceholder("shield", "验收报告", "展示 T-ACC 检查项与验收结论。")}</aside></div>`;
  }
  return `<div class="page">${head}${body}</div>`;
}

function runNewIdeaBtn() {
  return `<button class="btn primary" data-nr="idea">用需求文本运行</button>`;
}
function runNewSpecBtn() {
  return `<button class="btn ghost" data-nr="spec">导入规格</button>`;
}

function reqMissing() {
  return !viewJob() && !viewRunDetail();
}

function jobLogs() {
  return (viewJob() && Array.isArray(viewJob().logs)) ? viewJob().logs : [];
}

function jobRunning() {
  const job = viewJob();
  if (!job) return false;
  if (["running", "queued", "pending", "starting", "resuming"].includes(job.state)) return true;
  if (["awaiting_human", "waiting_answers"].includes(job.state)) {
    if (["snapshot_confirmation", "change_preview"].includes(job.waiting_type)) return false;
    const pending = Array.isArray(job.pending_questions)
      ? job.pending_questions.filter((row) => row && row.id)
      : [];
    return pending.length === 0;
  }
  return false;
}

/* 需求分析进行中：展示结构化的阶段步骤，而不是刷日志 */
function stageRunning(title, extraHtml = "") {
  const job = viewJob();
  const lp = (job && job.live_progress) || {};
  const phaseMap = {
    "方案草案": { phase: "draft", steps: ["drafts"] },
    "评审整合": { phase: "review", steps: ["review"] },
    "设计规格": { phase: "spec", steps: ["spec", "audit"] },
  };
  const target = phaseMap[title] || null;
  const allSteps = Array.isArray(lp.stage_steps) ? lp.stage_steps : [];
  let steps = target
    ? allSteps.filter((row) => row.phase === target.phase
        || (target.steps.includes(row.spec_step)))
    : allSteps;
  // 只展示最近一个阶段窗口，避免历史步骤无限增长
  if (target) {
    const indices = steps.map((row) => allSteps.indexOf(row)).filter((i) => i >= 0);
    if (indices.length) {
      const first = Math.min(...indices);
      steps = allSteps.slice(first).filter((row) => row.phase === target.phase
        || (target.steps.includes(row.spec_step)));
    }
  }
  const current = String(lp.current_action || "").trim();
  const logs = jobLogs();
  const stepRows = steps.map((row, index) => {
    const status = row.status === "done" ? "done" : "running";
    return `<li class="stage-step ${status}">
      <span class="step-marker">${status === "done" ? "✓" : index === steps.length - 1 ? "●" : "◌"}</span>
      <span class="step-label">${esc(row.label || "")}</span>
      <span class="step-state">${status === "done" ? "已完成" : "进行中"}</span>
    </li>`;
  }).join("");
  const logRows = logs.slice(-8).reverse().map((row) => `
    <li><span class="mono">${row.at != null ? `${Math.round(row.at)}s` : ""}</span><span>${esc(row.text || "")}</span></li>`).join("");
  const body = stepRows
    ? `<ol class="stage-steps">${stepRows}</ol>`
    : (logRows ? `<ul class="claim-list">${logRows}</ul>` : '<p class="muted">正在提交任务，等待第一条进度…</p>');
  return `<div class="page">
    ${pageHero(title, current || "需求分析进行中 · 页面每 2 秒同步最新步骤", "")}
    <div class="card stage-progress-card">
      <h4>${icon("clock")}执行步骤${current ? `<span class="stage-current">当前：${esc(current)}</span>` : ""}</h4>
      ${body}
      <p class="muted">阶段完成后会写入运行目录，并在这里自动切换为结果内容。</p>
    </div>${extraHtml || ""}</div>`;
}

function jobFailureInfo(job) {
  const err = (job && job.error) || {};
  const cls = String(err.failure_class || "");
  const code = String(err.code || "REQUIREMENT_ERROR");
  const legacy = !cls && err.recoverable === undefined;
  const recoverable = err.recoverable === true || legacy;
  const remaining = Array.isArray(err.remaining_issues) ? err.remaining_issues : [];
  const conflicts = Array.isArray(err.conflicts) ? err.conflicts : [];
  const failedGroups = Array.isArray(err.failed_groups) ? err.failed_groups : [];
  const stopReason = String(err.stop_reason || cls || code);
  const action = String(err.current_action || err.message || "需求模块执行失败");
  const recoveryTask = String(err.recovery_task || "");
  const recoveryReason = String(err.recovery_reason || "");
  const recoveryBlockedReason = String(err.recovery_blocked_reason || "");
  const failedStage = String(err.failed_stage || "");
  const budgetExhausted = err.budget_exhausted === true || stopReason === "budget_exhausted";
  const retryAllowed = err.retry_allowed !== undefined
    ? err.retry_allowed === true
    : Boolean(recoverable && !budgetExhausted);
  let title = "需求分析失败";
  if (cls === "internal_error") title = `内部错误（${code}）`;
  else if (cls === "provider_error") title = `模型/认证故障（${code}）`;
  else if (cls === "draft_output_invalid") title = "草案输出格式错误";
  else if (cls === "design_pending") title = "设计缺陷待修复";
  else if (cls === "external_blocked") title = "外部条件未落实";
  else if (conflicts.length) title = "需求约束/行为冲突";
  else if (cls === "candidate_pending") title = "候选复核未完成";
  else if (cls === "verification_failed") title = "复核未通过";
  else if (cls === "budget_exhausted") title = "预算已耗尽";
  else if (cls === "review_pending") title = "当前版本审查未补齐";
  else if (cls === "round_limit") title = "达到轮次上限";
  else if (stopReason === "review_defects_pending") title = "审查发现新缺陷，待修订";
  else if (stopReason === "protocol_recovery_failed") title = "协议恢复失败";
  else if (stopReason === "patch_rejected") title = "补丁被拒绝";
  else if (stopReason === "no_progress") title = "无有效进展";
  if (legacy) title = "需求分析失败";
  return {
    title, cls, code, recoverable, retryAllowed, remaining, conflicts, failedGroups, stopReason, action,
    recoveryTask, recoveryReason, recoveryBlockedReason, failedStage, budgetExhausted,
    previousFailure: err.previous_failure && typeof err.previous_failure === "object"
      ? err.previous_failure : null,
    legacy,
    message: String(err.message || "需求模块执行失败"),
    repairCount: Number(err.repair_count || 0),
    totalCalls: Number(err.total_calls || 0),
    attempt: Number(err.attempt || 0),
    elapsedMs: Number(err.active_seconds != null
      ? Number(err.active_seconds) * 1000
      : (err.elapsed_ms || (job && job.elapsed_ms) || 0)),
    offlineTemplate: err.offline_template === true || (job && job.backend === "mock"),
  };
}

function jobFailureDetailsHtml(info) {
  const rows = [];
  const recoveryLabels = {
    protocol_repair: "协议修复", patch_repair: "补丁修复",
    missing_review: "缺失审查恢复", missing_verification: "缺失复核任务",
    rule_reevaluation: "按当前规则重新评估", budget_exhausted: "预算耗尽",
  };
  rows.push(`<div class="kv"><span>停止原因</span><b>${esc(info.stopReason || "—")}</b></div>`);
  rows.push(`<div class="kv"><span>当前动作</span><b>${esc(info.action || "—")}</b></div>`);
  if (info.failedStage) rows.push(`<div class="kv"><span>失败阶段</span><b>${esc(({revise_draft:"协调者修订", verify_fix:"独立复核", baseline:"需求初稿", critique:"角色审查"})[info.failedStage] || info.failedStage)}</b></div>`);
  if (info.recoveryTask) rows.push(`<div class="kv"><span>恢复任务</span><b>${esc(recoveryLabels[info.recoveryTask] || info.recoveryTask)}${info.recoveryReason ? " · " + esc(info.recoveryReason) : ""}</b></div>`);
  if (info.recoveryBlockedReason) rows.push(`<div class="kv"><span>恢复限制</span><b>${esc(info.recoveryBlockedReason)}</b></div>`);
  rows.push(`<div class="kv"><span>已修复次数</span><b>${esc(String(info.repairCount || 0))}</b></div>`);
  if (info.totalCalls) rows.push(`<div class="kv"><span>累计模型调用</span><b>${esc(String(info.totalCalls))}</b></div>`);
  if (info.attempt) rows.push(`<div class="kv"><span>执行 attempt</span><b>${esc(String(info.attempt))}</b></div>`);
  if (info.elapsedMs) rows.push(`<div class="kv"><span>本次耗时</span><b>${Math.round(info.elapsedMs / 1000)} 秒</b></div>`);
  const issues = info.remaining.length
    ? `<h5>剩余核心问题（${info.remaining.length}）</h5><ul class="claim-list">${info.remaining.map((row) => `<li><span class="mono">${esc(row.id || "")}</span> <span>${esc(row.text || "")}${row.fix_attempts ? ` · 已尝试 ${esc(String(row.fix_attempts))} 次` : ""}</span></li>`).join("")}</ul>`
    : "";
  const conflicts = info.conflicts.length
    ? `<h5>冲突双方</h5><ul class="claim-list">${info.conflicts.map((row) => `<li><span class="mono">${esc(row.id || "")}</span><span>${esc(row.left || row.constraint || "")} ${row.right ? `↔ ${esc(row.right)}` : ""}${row.evidence ? ` · 证据：${esc(row.evidence)}` : ""}</span></li>`).join("")}</ul>`
    : "";
  const groupLabels = {design: "设计缺陷", format: "输出格式错误", provider: "模型/认证/连接故障", internal: "内部错误"};
  const failedGroupsHtml = (info.failedGroups || []).length
    ? `<h5>各方案组失败原因（${info.failedGroups.length}）</h5><ul class="claim-list">${info.failedGroups.map((row) => `<li><span class="mono">${esc(row.group || "")}</span> <span class="badge tone-slate">${esc(groupLabels[row.failure_class] || row.failure_class || "未知")}</span> <span class="mono">${esc(row.code || "")}</span> ${esc(row.message || "")}</li>`).join("")}</ul>`
    : "";
  const previous = info.previousFailure;
  const previousHtml = previous
    ? `<details class="stage-details" data-detail-key="previous-failure"><summary>上次失败（历史）</summary><div class="stage-details-body"><div class="stage-kv">`
      + `<div class="kv"><span>上次停止状态</span><b>${esc(previous.stop_status || previous.stop_reason || "—")}</b></div>`
      + (previous.code ? `<div class="kv"><span>上次错误</span><b>${esc(previous.code)}${previous.message ? " · " + esc(previous.message) : ""}</b></div>` : "")
      + (previous.next_action ? `<div class="kv"><span>上次建议</span><b>${esc(previous.next_action)}</b></div>` : "")
      + `</div></div></details>`
    : "";
  return `<div class="stage-kv">${rows.join("")}</div>${previousHtml}${failedGroupsHtml}${issues}${conflicts}`;
}

function jobFailureFooter(info) {
  if (info.cls === "internal_error") {
    return `这是内部检查或接线异常（${esc(info.code)}），不是需要继续业务讨论的需求冲突；请保留错误编号并修复后恢复。`;
  }
  if (info.offlineTemplate) {
    return "当前是离线模板演示，结果不能算真实模型运行成功；可在配置真实模型后重新运行。";
  }
  if (info.budgetExhausted || info.stopReason === "budget_exhausted") {
    return "当前累计预算不允许继续，不能作为普通重试启动；需先显式追加预算，再执行列出的恢复任务。";
  }
  if (info.retryAllowed) {
    return "可从最近检查点继续：只执行列出的恢复任务，保留已完成和有效结果，不重新发散。";
  }
  return "该错误没有可恢复检查点或当前不允许重试；请根据上面的停止原因修复后重新发起需求运行。";
}

function stageJobError(title, job, extraHtml = "") {
  const info = jobFailureInfo(job);
  const currentRounds = Number(job && job.max_rounds);
  const nextRounds = Number.isFinite(currentRounds) ? Math.min(16, currentRounds + 2) : null;
  const canAddRounds = S.mode === "live" && info.retryAllowed && !info.budgetExhausted
    && Number.isFinite(currentRounds) && nextRounds > currentRounds;
  const retryBtn = S.mode === "live" && info.retryAllowed
    ? `<button class="btn primary" data-retry-job>从检查点继续${info.recoveryTask ? " · " + esc(({protocol_repair:"协议修复",patch_repair:"补丁修复",missing_review:"缺失审查恢复",missing_verification:"缺失复核任务",rule_reevaluation:"规则重新评估"})[info.recoveryTask] || info.recoveryTask) : ""}</button>`
    : "";
  const addRoundsBtn = canAddRounds
    ? `<button class="btn ghost" data-retry-more-rounds="${nextRounds}" title="从当前检查点继续，并把讨论轮次上限从 ${currentRounds} 提高到 ${nextRounds}">增加 2 轮并继续（${currentRounds} → ${nextRounds}）</button>`
    : "";
  const newRunBtn = S.mode === "live"
    ? `<button class="btn ghost" data-nr="idea">重新发起需求分析</button>`
    : "";
  return `<div class="page">
    ${pageHero(title, "需求分析失败", "")}
    <div class="card">
      <h4>${icon("alert")}${esc(info.title)}</h4>
      <p style="white-space:pre-wrap">${esc(info.message)}</p>
      ${jobFailureDetailsHtml(info)}
      <p class="muted">${jobFailureFooter(info)}</p>
      ${retryBtn || addRoundsBtn || newRunBtn ? `<div class="row-actions">${retryBtn}${addRoundsBtn}${newRunBtn}</div>` : ""}
    </div>
    ${extraHtml || ""}
  </div>`;
}

async function retryFailedJob(roundsDelta = 0) {
  if (S.job && S.job.state === "error") {
    try {
      const body = { job_id: S.job.id, expected_state_version: S.job.state_version };
      if (roundsDelta) body.rounds_delta = roundsDelta;
      const response = await fetch("/api/job/retry", {
        method: "POST",
        headers: { "Content-Type": "application/json; charset=utf-8" },
        body: JSON.stringify(body),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload?.error?.message || `服务返回 ${response.status}`);
      }
      if (roundsDelta) {
        const oldRounds = Number(S.job.max_rounds) || 6;
        const newRounds = Number(payload.max_rounds) || oldRounds + roundsDelta;
        S.job.max_rounds = newRounds;
        toast(`讨论轮次上限已从 ${oldRounds} 提高到 ${newRounds}，正在从检查点继续`, "ok");
      } else {
        const recoveryTask = String((S.job && S.job.error && S.job.error.recovery_task) || "");
        const labels = {protocol_repair:"协议修复", patch_repair:"补丁修复", missing_review:"缺失审查恢复", missing_verification:"缺失复核任务", rule_reevaluation:"规则重新评估"};
        toast(recoveryTask ? `正在执行恢复任务：${labels[recoveryTask] || recoveryTask}` : "已开始恢复：复用已完成步骤", "ok");
      }
    } catch (error) {
      toast(`重试失败：${error.message}`, "error");
      return;
    }
  }
  pollProgress();
  loadHealth();
  loadJob(true);
}

function pageDetails(key, label, body) {
  return `<details class="stage-details" data-detail-key="${esc(key)}">
    <summary>${esc(label)}</summary><div class="stage-details-body">${body}</div></details>`;
}

function stageDataCard(title, body, actionsHtml = "") {
  return `<div class="card stage-data"><h4><span>${esc(title)}</span>${actionsHtml ? `<span class="acc-actions">${actionsHtml}</span>` : ""}</h4>${body}</div>`;
}

function collapsibleCard(groupKey, title, rows, renderSummary, renderBody, emptyText = "无记录", opts = {}) {
  const { embedded = false } = opts;
  if (!rows?.length) {
    const emptyHtml = `<p class="muted">${rows ? emptyText : "未提供"}</p>`;
    return embedded
      ? `<div class="sub-card stage-data"><div class="sub-card-head"><h5>${esc(title)}</h5></div>${emptyHtml}</div>`
      : stageDataCard(title, emptyHtml);
  }
  const actions = `<span class="count">${rows.length} 条</span>`
    + `<button type="button" class="btn ghost small" data-toggle-all="${esc(groupKey)}" data-expand="1">全部展开</button>`
    + `<button type="button" class="btn ghost small" data-toggle-all="${esc(groupKey)}" data-expand="0">全部收起</button>`;
  const items = rows.map((row, idx) => `<details class="acc-item" data-detail-key="${esc(groupKey)}:${idx}" data-acc-group="${esc(groupKey)}">
    <summary class="acc-head">${renderSummary(row, idx)}</summary>
    <div class="acc-body">${renderBody(row, idx)}</div>
  </details>`).join("");
  if (embedded) {
    return `<div class="sub-card stage-data"><div class="sub-card-head"><h5>${esc(title)}</h5><span class="acc-actions">${actions}</span></div><div class="acc-list">${items}</div></div>`;
  }
  return stageDataCard(title, `<div class="acc-list">${items}</div>`, actions);
}

function optionDetail(row) {
  return detailFields([
    ["方案", [row.id, row.name].filter(Boolean)],
    ["范围", row.scope],
    ["估时（天）", row.cost_days],
    ["风险", row.risk],
    ["权衡", quoteVal(row.tradeoffs)],
    ["依据主张", row.based_on],
  ]);
}

function featureDetail(row) {
  const fields = [
    ["编号", row.id || row.feature_id],
    ["名称", row.name],
    ...(row.priority ? [["优先级", priorityText(row.priority)]] : []),
    ...(row.inferred != null ? [["来源性质", row.inferred ? "讨论推断补全" : "原始需求明确提及"]] : []),
    ["描述", quoteVal(row.description)],
    ["关联需求 / 来源", row.requirement_refs ?? row.requirement_ids ?? row.source_refs],
  ];
  return detailFields(fields);
}

function draftDeclineItems(draft) {
  if (Array.isArray(draft.declined) && draft.declined.some(row => typeof row === "object" && row)) {
    return {
      rows: draft.declined,
      summary: row => typeof row === "object"
        ? `<span class="mono acc-id">${esc(detailText(row.requirement_id || row.id || "舍弃项"))}</span>`
          + `<span class="acc-preview">${esc(panClip(row.reason || row.note || row.scope || row.item || "", 52))}</span>`
        : `<span class="acc-preview">${esc(panClip(detailText(row), 60))}</span>`,
      body: row => typeof row === "object"
        ? detailFields([["条目", row.requirement_id || row.id || row.scope || row.item], ["原因", quoteVal(row.reason || row.note)]])
        : `<div class="field-quote">${esc(detailText(row))}</div>`,
    };
  }
  const refs = Array.isArray(draft.declined) ? draft.declined : draft.declined_requirements;
  const decisions = (draft.decisions || []).filter(row => row.satisfies === "declined" ||
    row.requirement_ids?.some(id => refs?.includes(id)));
  const covered = new Set(decisions.flatMap(row => row.requirement_ids || []));
  const remaining = refs?.filter(id => !covered.has(id)) || [];
  const rows = decisions.length || remaining.length || refs || Array.isArray(draft.decisions)
    ? [...decisions, ...remaining.map(id => ({ requirement_ids: [id] }))] : undefined;
  return {
    rows,
    summary: row => `<span class="mono acc-id">${esc(detailText(row.id || row.requirement_ids))}</span>`
      + (row.satisfies ? enumBadge(row.satisfies) : `<span class="badge tone-slate">不纳入</span>`)
      + `<span class="acc-preview">${esc(panClip(row.reason || row.choice || "已从此草案舍弃", 48))}</span>`,
    body: row => detailFields([
      ["关联需求", row.requirement_ids],
      ["方案决定", row.choice],
      ["原因", quoteVal(row.reason)],
    ]),
  };
}

function draftDeclines(draft) {
  const { rows, body } = draftDeclineItems(draft);
  return detailList("舍弃项及原因", rows, body, "无舍弃项");
}

function tradeoffTable(tradeoffs) {
  const rows = tradeoffs?.items;
  if (!rows?.length) return `<p class="muted">${rows ? "无记录" : "未提供"}</p>`;
  const sideHtml = (label, side) => `<div class="tradeoff-side">
    <div class="tradeoff-side-head"><b>方案 ${esc(label)}</b>${side?.satisfies ? enumBadge(side.satisfies) : ""}</div>
    <dl class="tradeoff-fields">
      <dt>选择</dt><dd>${esc(detailText(side?.choice))}</dd>
      <dt>理由</dt><dd>${esc(detailText(side?.reason))}</dd>
      <dt>投入（天）</dt><dd>${esc(detailText(side?.cost_days))}</dd>
    </dl>
  </div>`;
  return `<div class="stage-table-scroll"><table class="grid tradeoff-grid">
    <colgroup><col class="col-topic"><col class="col-side"><col class="col-side"><col class="col-delta"></colgroup>
    <tbody>${rows.map((row) => `<tr><td colspan="4" class="tradeoff-cell">
      <article class="tradeoff-card">
        <div class="tradeoff-topic"><span class="mono">${esc(detailText(row.requirement_id))}</span><p>${esc(detailText(row.requirement))}</p></div>
        <div class="tradeoff-sides">${sideHtml("A", row.a)}${sideHtml("B", row.b)}</div>
        <div class="tradeoff-delta">
          <span class="delta-item"><b>工期差</b><strong>${esc(row.delta_days != null ? row.delta_days : "—")} 天</strong></span>
          <span class="delta-item grow"><b>取舍</b><span>${esc(detailText(row.summary))}</span></span>
        </div>
      </article>
    </td></tr>`).join("")}</tbody>
  </table></div>`;
}

function disagreementBody(row, eligible = true) {
  const recordedOnly = eligible && String(row.severity || "").toLowerCase() === "blocking"
    && !row.design_issue;
  return detailFields([
    ["编号", row.id],
    ["评审人", row.reviewer],
    ["严重度", htmlVal(severityBadge(row.severity))],
    ["处理说明", recordedOnly
      ? "已记录为评审候选分歧，未构成候选资格阻断；若后续复核确认冲突，会在规格自审/语义复核阶段阻断"
      : "纳入评审结论"],
    ["分歧内容", quoteVal(row.issue)],
    ["关联主张", row.claim_id],
    ["关联需求", row.requirement_ids],
    ["关联约束", row.constraint_ids],
  ]);
}

function disagreementDetails(rows) {
  return detailList("分歧明细", rows, disagreementBody, "无分歧");
}

function collapsibleDisagreements(group, rows, eligible = true) {
  const recordedOnly = (row) => eligible
    && String(row.severity || "").toLowerCase() === "blocking" && !row.design_issue;
  return collapsibleCard(
    `review-disagreements-${group}`,
    eligible ? "分歧明细 · 已记录（不阻断候选资格）" : "分歧明细",
    rows,
    row => (row.id ? `<span class="mono acc-id">${esc(row.id)}</span>` : "")
      + (recordedOnly(row)
        ? '<span class="badge tone-amber">候选分歧</span>'
        : severityBadge(row.severity))
      + (row.reviewer ? `<span class="acc-meta">${esc(row.reviewer)}</span>` : "")
      + `<span class="acc-preview">${esc(panClip(row.issue || row.message || "", 58))}</span>`,
    (row) => disagreementBody(row, eligible),
    "无分歧",
    { embedded: true }
  );
}

function currentAudits() {
  const byVersion = new Map();
  const spec = currentSpecOf();
  for (const audit of [...(viewJobResult()?.audits || []), ...(viewRunDetail()?.audits || []),
    spec?.review?.audit, viewRunDetail()?.audit]) {
    if (!audit) continue;
    const version = audit.spec_version ?? audit.spec_ref?.version;
    if (version == null && byVersion.has("unknown")) continue;
    byVersion.set(version ?? "unknown", audit);
  }
  const entries = [...byVersion.entries()].sort(([a], [b]) => (Number(a) || 0) - (Number(b) || 0));
  const currentVersion = spec && spec.version != null ? Number(spec.version) : null;
  if (currentVersion != null) {
    const match = entries.filter(([version]) => Number(version) === currentVersion);
    if (match.length) return match.slice(-1);
  }
  return entries.slice(-1);
}

function auditIssueBody(row, { subtleEdit = false } = {}) {
  const editCls = subtleEdit ? "btn ghost small audit-edit-subtle" : "btn ghost small";
  return detailFields([
    ...(row.id ? [["编号", row.id]] : []),
    ["类型", row.label ? `${row.label}（${row.type || "—"}）` : row.type],
    ["严重度", htmlVal(severityBadge(row.severity))],
    ...(row.status ? [["状态", htmlVal(enumBadge(row.status))]] : []),
    ["说明", quoteVal(row.message)],
    ["修复建议", row.fix_hint],
    ...(row.requirement_ids?.length ? [["关联需求", row.requirement_ids]] : []),
    ...(row.constraint_ids?.length ? [["关联约束", row.constraint_ids]] : []),
    ...((row.requirement_ids?.length || row.constraint_ids?.length)
      ? [["处理", htmlVal([...(row.requirement_ids || []), ...(row.constraint_ids || [])]
          .map((id) => `<button class="${editCls}" data-edit-item="${esc(id)}">编辑 ${esc(id)}</button>`).join(""))]]
      : []),
  ]);
}

function auditDetails({ collapsible = true, hasEscalation = (typeof escalationOf === "function" && Boolean(escalationOf())) } = {}) {
  const audits = currentAudits();
  if (!audits.length) return '<p class="muted">未提供</p>';
  const escalationHint = hasEscalation
    ? '<p class="muted audit-escalation-hint">当前存在待人工决策项，建议优先使用上方「待人工决策」一键方案；如需手动调整原文，可使用下方次级编辑入口。</p>'
    : "";
  const editCls = hasEscalation ? "btn ghost small audit-edit-subtle" : "btn ghost small";
  const bodyRenderer = (row) => auditIssueBody(row, { subtleEdit: hasEscalation });
  return escalationHint + audits.map(([version, audit]) => {
    const passBadge = audit.passed === true
      ? `<span class="badge tone-green">审查通过</span>`
      : (audit.passed === false ? `<span class="badge sev-blocking">审查未通过</span>` : `<span class="badge tone-slate">未提供</span>`);
    const counts = audit.counts || {};
    const countsHtml = `<span class="audit-counts">`
      + `<span class="badge ${counts.blocking ? "sev-blocking" : "tone-slate"}">阻断 ${esc(counts.blocking ?? 0)}</span>`
      + `<span class="badge ${counts.major ? "sev-major" : "tone-slate"}">重要 ${esc(counts.major ?? 0)}</span>`
      + `<span class="badge sev-minor">轻微 ${esc(counts.minor ?? 0)}</span>`
      + `</span>`;
    const issuesBlock = collapsible
      ? collapsibleCard(
          `spec-audit-issues-v${version}`,
          "逐项审查问题",
          audit.issues,
          row => (row.id ? `<span class="mono acc-id">${esc(row.id)}</span>` : "")
            + severityBadge(row.severity)
            + `<strong class="acc-title">${esc(row.label || row.type || "审查项")}</strong>`
            + `<span class="acc-preview">${esc(panClip(row.message || "", 52))}</span>`
            + (row.status ? `<span class="acc-tail">${enumBadge(row.status)}</span>` : "")
            + [...(row.requirement_ids || []), ...(row.constraint_ids || [])]
              .map((id) => `<button class="${editCls}" data-edit-item="${esc(id)}">编辑 ${esc(id)}</button>`).join(""),
          bodyRenderer,
          "无审查问题",
          { embedded: true }
        )
      : detailList("审查问题", audit.issues, bodyRenderer, "无审查问题");
    return `<div class="audit-version">
      <div class="audit-version-head">
        <h5>${version === "unknown" ? "版本未提供" : `规格 v${esc(version)}`}</h5>
        ${passBadge}
        ${countsHtml}
        ${counts.blocking && S.mode !== "replay" && runIdOf()
          ? '<button class="btn ghost small" data-reconcile-spec>应用已有答复并重新审查</button>' : ""}
      </div>
      ${issuesBlock}
    </div>`;
  }).join("");
}

const DISC_STAGE_LABELS = {
  clarify: "需求澄清", diverge: "独立发散", baseline: "需求初稿",
  critique: "审查需求稿", respond: "修订与复核", gate: "门禁与发布",
  synthesize: "方案综合", sign: "立场签署", guard: "共识守卫", integrate: "方案整合",
  review: "复核", intake: "输入理解", spec: "规格整理",
};
const DISC_STAGE_ORDER = ["clarify", "diverge", "baseline", "critique", "respond", "gate"];
const DISC_DEFAULT_STAGES = [...DISC_STAGE_ORDER];
const DISC_LEGACY_STAGES = ["synthesize", "sign", "guard"];
const DISC_KIND_LABEL = {
  claim: "主张", objection: "异议", response: "回应", option: "候选方案",
  decision: "综合决策", assumption: "关键假设", question: "未决问题", event: "讨论动态",
  review: "角色审查", issue: "审查问题", revision: "修订记录", human: "人工介入",
};
const DISC_KIND_ICON = {
  claim: "message-circle", objection: "alert", response: "check-circle", option: "layers",
  decision: "sparkles", assumption: "circle", question: "target", event: "activity",
  review: "search", issue: "alert", revision: "edit", human: "user",
};

const HUMAN_INPUT_CATEGORY_LABEL = {
  change: "明确要求 / 变更", issue: "指出错误或遗漏", suggestion: "普通建议", event: "人工介入",
};
const HUMAN_INPUT_STATUS_LABEL = {
  received: "已收到", generating_preview: "生成预览中", pending_confirmation: "待确认",
  candidate_pending_review: "候选待复核", applied: "已落实", needs_supplement: "需补充",
  blocked: "处理受阻", withdrawn: "已撤回", not_adopted: "不采纳", superseded: "已替代",
  pending: "待处理", processing: "生成预览中", needs_clarification: "需补充",
  rejected: "处理受阻", failed: "处理受阻",
};
const HUMAN_EVENT_ACTION_LABEL = {
  questions_pending: "等待人工答复", answers_submitted: "人工答复已提交",
  discussion_answers_applied: "应用人工答复", objection_resolved: "人工裁决异议",
};

function humanInputCategoryLabel(category) {
  return HUMAN_INPUT_CATEGORY_LABEL[category || "change"] || category || "人工介入";
}
function humanInputStatusLabel(status) {
  return HUMAN_INPUT_STATUS_LABEL[status || "received"] || status || "已收到";
}
function humanInputStatusBadge(status) {
  if (status === "applied") return "passed";
  if (["blocked", "rejected", "failed", "needs_supplement"].includes(status)) return "blocked";
  if (status === "withdrawn" || status === "not_adopted") return "kind";
  return "kind";
}
function humanInputStatusAction(status, category = "change") {
  const kind = category === "issue" ? "人工问题" : (category === "suggestion" ? "人工建议" : "人工变更");
  if (status === "applied") return `${kind}已落实`;
  if (status === "blocked" || status === "rejected" || status === "failed") return "人工输入处理受阻";
  if (status === "generating_preview" || status === "processing") return "正在生成修改预览";
  if (status === "pending_confirmation") return "修改预览待确认";
  if (status === "candidate_pending_review") return "候选基线待独立复核";
  if (status === "needs_supplement" || status === "needs_clarification") return "人工输入需补充";
  if (status === "not_adopted") return "普通建议未采纳";
  if (status === "superseded") return "人工输入已替代";
  if (status === "withdrawn") return "人工输入已撤回";
  return "人工输入已收到";
}
function discussionHumanInputs(data = {}, disc = null, res = null) {
  const candidates = [
    disc && disc.human_inputs, data && data.human_inputs,
    res && res.discussion && res.discussion.human_inputs, res && res.human_inputs,
  ];
  const rows = candidates.find((value) => Array.isArray(value) && value.length)
    || candidates.find((value) => Array.isArray(value)) || [];
  return rows.filter((row) => row && typeof row === "object");
}
function discussionEventTs(events, stage, actions = []) {
  const list = Array.isArray(events) ? events : [];
  const byAction = list.find((row) => row && actions.includes(String(row.action || ""))
    && (row.ts || row.at));
  if (byAction) return byAction.ts || byAction.at || "";
  const byStage = list.find((row) => row && String(row.stage || "") === stage && (row.ts || row.at));
  return byStage ? (byStage.ts || byStage.at || "") : "";
}

function liveProgressOf() {
  const job = viewJob();
  return (job && job.live_progress) ? job.live_progress : null;
}

const POST_DISCUSSION_STEPS = ["snapshot", "features", "drafts", "review", "spec", "audit", "done"];
function discussionLiveFinished(lp) {
  const doneSteps = (lp && lp.completed_spec_steps) || [];
  const step = (lp && lp.spec_step) || "";
  return doneSteps.includes("discussion") || POST_DISCUSSION_STEPS.includes(step);
}
function discussionStagesFor(disc, lp) {
  const doneSubs = new Set((lp && lp.completed_substages) || []);
  const current = lp && lp.substage ? lp.substage : "";
  const finished = discussionLiveFinished(lp);
  const rank = (key) => {
    const index = DISC_STAGE_ORDER.indexOf(key);
    return index >= 0 ? index : (DISC_LEGACY_STAGES.includes(key) ? 20 : 10);
  };
  const explicit = (Array.isArray(disc && disc.stages) ? disc.stages : [])
    .filter((row) => row && DISC_STAGE_LABELS[row.key]);
  if (explicit.length) {
    return [...explicit].sort((a, b) => rank(a.key) - rank(b.key)).map((row) => {
      const key = row.key === "review" ? "guard" : row.key;
      const active = !finished && (current === key || current === row.key);
      const passed = current && rank(key) < rank(current);
      const afterActive = Boolean(current) && rank(key) > rank(current);
      const done = finished || ((Boolean(row.done) || doneSubs.has(key) || passed) && !active && !afterActive);
      return { key, label: row.label && DISC_STAGE_LABELS[row.key] ? row.label : (DISC_STAGE_LABELS[key] || key), done, active };
    });
  }
  const dynamic = [...doneSubs].filter((key) => !DISC_DEFAULT_STAGES.includes(key));
  const keys = [...DISC_DEFAULT_STAGES, ...dynamic];
  return keys.map((key) => {
    const active = !finished && current === key;
    const passed = current && rank(key) < rank(current);
    const afterActive = Boolean(current) && rank(key) > rank(current);
    const done = finished || ((doneSubs.has(key) || passed) && !active && !afterActive);
    return { key, label: DISC_STAGE_LABELS[key] || key, done, active };
  });
}

function discussionLivePanel(disc, data, res, { lp = liveProgressOf(), running = jobRunning(), feedbackStatus = "" } = {}) {
  const completed = lp?.completed_substages || disc?.stages?.filter((row) => row.done).map((row) => row.key) || [];
  const published = feedbackStatus === "passed" || disc?.stages?.some((row) => row.key === "gate" && row.done);
  const stages = feedbackStatus ? ["respond", "critique", "gate"].map((key) => {
    const done = completed.includes(key) || (key === "gate" && published);
    return { key, label: DISC_STAGE_LABELS[key], done,
      active: running && lp?.spec_step === "discussion" && lp.substage === key && !done };
  }) : discussionStagesFor(disc, lp);
  const doneCount = stages.filter((row) => row.done).length;
  const current = stages.find((row) => row.active);
  const currentLabel = current ? current.label : (lp && lp.substage ? (DISC_STAGE_LABELS[lp.substage] || lp.substage) : "");
  const round = (lp && lp.round != null) ? lp.round : (disc && disc.round != null ? disc.round : null);
  const roles = (disc && Array.isArray(disc.roles)) ? disc.roles : [];
  const activeIds = new Set((lp && lp.active_roles) || []);
  const doneIds = new Set((lp && lp.done_roles) || []);
  const failedIds = new Set((lp && lp.failed_roles) || []);
  const nameOf = (id) => roleDisplayName(id, data);
  const chip = (id, kind) => `<span class="live-role-chip is-${kind}">${roleAvatar(id, nameOf(id))}${esc(nameOf(id))}</span>`;
  const activeChips = [...activeIds].map((id) => chip(id, "active")).join("");
  const failedChips = [...failedIds].map((id) => chip(id, "failed")).join("");
  const knownRoles = roles.length ? roles.map((r) => r.id) : [];
  const doneChips = [...new Set([...doneIds, ...knownRoles.filter((id) => roles.find((r) => r.id === id)?.participated)])]
    .filter((id) => !activeIds.has(id) && !failedIds.has(id))
    .slice(0, 8)
    .map((id) => chip(id, "done")).join("");
  const percent = stages.length ? Math.round((doneCount / stages.length) * 100) : 0;
  const badgeCls = running ? "is-live" : ((feedbackStatus ? feedbackStatus === "passed" : disc) ? "is-done" : "is-idle");
  const badgeText = feedbackStatus ? (FEEDBACK_STATUS[feedbackStatus] || feedbackStatus)
    : (running ? "正在讨论" : (disc ? "讨论完成" : "等待开始"));
  const title = feedbackStatus ? (FEEDBACK_STAGES[lp?.spec_step] && lp.spec_step !== "discussion"
    ? FEEDBACK_STAGES[lp.spec_step] : (currentLabel || "定向复核"))
    : (running ? `六角色正在协作${currentLabel ? " · " + currentLabel : ""}` : (disc ? "六角色讨论已完成" : "讨论尚未开始"));
  const metaBits = [];
  if (round != null) metaBits.push(`第 <b>${esc(round)}</b> 轮`);
  if (stages.length) metaBits.push(`已完成 <b>${doneCount}/${stages.length}</b> 个子阶段`);
  if (disc && Array.isArray(disc.claims)) metaBits.push(`<b>${disc.claims.length}</b> 条主张`);
  if (disc && Array.isArray(disc.objections)) metaBits.push(`<b>${disc.objections.length}</b> 条异议`);
  const stagePills = stages.map((row) => {
    const cls = row.done ? "done" : (row.active ? "active" : "");
    const mark = row.done ? icon("check") : (row.active ? '<span class="dot-mini"></span>' : icon("circle"));
    return `<span class="stage-pill ${cls}">${mark}${esc(row.label)}</span>`;
  }).join("");
  const liveRoles = activeChips || failedChips || doneChips
    ? `<div class="live-roles">${activeChips}${failedChips}${doneChips}</div>` : "";
  return `<section class="live-panel${running ? " is-running" : ""}">
    <div class="live-head">
      <span class="live-badge ${badgeCls}"><span class="pulse"></span>${badgeText}</span>
      <strong class="live-title">${esc(title)}</strong>
      <span class="live-meta">${metaBits.join(" · ")}</span>
    </div>
    <div class="live-progress-line"><i style="width:${percent}%"></i></div>
    ${stagePills ? `<div class="stage-track">${stagePills}</div>` : ""}
    ${liveRoles}
  </section>`;
}

function discussionTranscript(data, disc, res) {
  const msgs = [];
  const discObj = disc || {};
  let order = 0;
  const defaultStage = {
    claim: "diverge", objection: "diverge", response: "diverge", assumption: "diverge",
    question: "clarify", option: "baseline", decision: "baseline",
    review: "critique", issue: "critique", revision: "respond",
  };
  const add = (kind, role, row, opts = {}) => {
    if (!row) return;
    const id = row.id || row.claim || row.objection || opts.id || "";
    const text = opts.text != null ? opts.text
      : (row.text || row.claim || row.name || row.argument || row.consequence
        || row.question || row.choice || row.scope || "");
    if (!text && !opts.allowEmpty) return;
    msgs.push({
      kind, role, id, text: String(text || ""),
      reason: row.reason || row.basis || opts.reason || "",
      round: row.round != null ? row.round : opts.round,
      stage: opts.stage || row.stage || defaultStage[kind] || "",
      time: opts.time !== undefined ? opts.time : (row.ts || row.at || ""),
      row, opts, order: order++,
    });
  };
  const pickList = (...values) => values.find((value) => Array.isArray(value) && value.length) || [];
  const baseline = (discObj.baseline && typeof discObj.baseline === "object") ? discObj.baseline
    : ((res && res.baseline && typeof res.baseline === "object") ? res.baseline
      : ((data.baseline && typeof data.baseline === "object") ? data.baseline : {}));
  const feedEvents = data.events || (res && res.events) || discObj.events || [];
  const eventTs = (stage, actions = []) => {
    const byAction = feedEvents.find((row) => row && actions.includes(String(row.action || ""))
      && (row.ts || row.at));
    if (byAction) return byAction.ts || byAction.at || "";
    const byStage = feedEvents.find((row) => row && String(row.stage || "") === stage && (row.ts || row.at));
    return byStage ? (byStage.ts || byStage.at || "") : "";
  };
  const runTs = eventTs("", ["run_created"]);
  const clarifyTs = eventTs("clarify", ["clarify_questions"]) || runTs;
  const divergeTs = eventTs("diverge", ["claims_written"]) || eventTs("diverge") || clarifyTs;
  const baselineTs = eventTs("baseline", ["baseline_drafted"])
    || eventTs("critique", ["baseline_drafted"]) || divergeTs;
  const respondTs = eventTs("respond", ["baseline_revision_round"]) || baselineTs;
  const claims = data.claims ?? discObj.claims ?? [];
  const objections = data.objections ?? discObj.objections ?? [];
  const responses = data.responses ?? discObj.responses ?? [];
  const options = data.options ?? discObj.options ?? [];
  const decisions = data.decisions ?? discObj.decisions ?? [];
  const assumptions = data.board?.assumptions ?? discObj.assumptions ?? [];
  const openQuestions = data.board?.open_questions ?? discObj.open_questions ?? [];
  const reviews = pickList(discObj.reviews, data.reviews, data.board?.reviews, baseline.reviews);
  const issues = pickList(discObj.issues, data.issues, baseline.issues);
  const revisions = pickList(discObj.revisions, data.revisions, baseline.revisions);
  const humanInputs = pickList(
    discObj.human_inputs, data.human_inputs,
    res && res.discussion && res.discussion.human_inputs, res && res.human_inputs) || [];
  const issueById = new Map(issues.filter((row) => row && row.id).map((row) => [row.id, row]));
  const revisionById = new Map(revisions.filter((row) => row && row.id).map((row) => [row.id, row]));
  const reviewTimeForIssue = (issue) => {
    if (!issue) return "";
    const own = issue.opened_at || issue.created_at || issue.ts;
    if (own) return own;
    const viaReview = reviews.find((row) => row && Array.isArray(row.issue_ids)
      && row.issue_ids.includes(issue.id));
    if (viaReview) return viaReview.reviewed_at || viaReview.ts || viaReview.created_at || "";
    const sameRound = reviews.find((row) => row
      && String(row.role || "") === String(issue.role || "")
      && Number(row.round || 0) === Number(issue.round || 0));
    return sameRound ? (sameRound.reviewed_at || sameRound.ts || sameRound.created_at || "") : "";
  };
  const issueTime = (issue) => (issue
    ? (issue.opened_at || issue.created_at || issue.ts || reviewTimeForIssue(issue)) : "");

  humanInputs.forEach((row) => {
    add("human", "human", {
      ...row, text: row.text || row.conclusion_reason || row.error || "人工输入",
    }, {
      id: row.id || `human-${row.sequence || order + 1}`,
      time: row.created_at || row.ts || "", round: row.sequence,
      human: row,
    });
  });
  feedEvents.forEach((row, index) => {
    if (!row || typeof row !== "object") return;
    const actorRaw = String(row.actor || "");
    const action = String(row.action || "");
    if (/^(?:change_request_|human_input_)/.test(action)) return;
    if (actorRaw !== "human" && !actorRaw.startsWith("human:")) return;
    const who = actorRaw.includes(":") ? actorRaw.split(":").slice(1).join(":") : "";
    const labels = {
      questions_pending: "等待人工答复", answers_submitted: "人工答复已提交",
      discussion_answers_applied: "应用人工答复", objection_resolved: "人工裁决异议",
    };
    const actionLabel = labels[action] || action || "人工介入";
    add("human", "human", {
      id: action || `human-event-${index + 1}`, text: row.detail || row.summary || actionLabel,
      reason: "", actor: who || "人工", category: "event", status: "",
    }, {
      id: action || `human-event-${index + 1}`, time: row.ts || row.at || "",
      humanEvent: true, eventActionLabel: actionLabel, allowEmpty: true,
    });
  });

  claims.forEach((row) => add("claim", row.role, row, {
    time: row.ts || row.created_at || divergeTs,
  }));
  objections.forEach((row) => {
    const response = row.response || responses.find((item) => (item.objection || item.target) === row.id);
    const linkedIssue = row.issue_id ? issueById.get(row.issue_id) : null;
    add("objection", row.role, row, {
      response, time: row.created_at || row.ts || issueTime(linkedIssue) || divergeTs,
    });
  });
  const matchedResponses = new Set(objections.map((row) => row.id).filter((id) => id && responses.some((r) => (r.objection || r.target) === id)));
  responses.forEach((row) => {
    const target = row.objection || row.target;
    if (target && matchedResponses.has(target)) return;
    add("response", row.role || row.responder, row, { target, time: row.ts || row.created_at || respondTs });
  });
  options.forEach((row) => {
    const text = [row.name, row.scope ? `范围：${Array.isArray(row.scope) ? row.scope.join("；") : row.scope}` : ""].filter(Boolean).join(" · ");
    add("option", row.role || "synthesizer", row, { text, id: row.id, time: row.ts || row.created_at || baselineTs });
  });
  decisions.forEach((row) => add("decision", row.role || "synthesizer", row, {
    time: row.ts || row.created_at || baselineTs,
  }));
  assumptions.forEach((row) => add("assumption", row.role || "system", row, {
    time: row.ts || row.created_at || (row.round === 0 ? clarifyTs : divergeTs),
  }));
  openQuestions.forEach((row) => add("question", row.role || "system", row, {
    time: row.ts || row.created_at || clarifyTs,
  }));
  const firstReviewTs = reviews.map((row) => row && (row.reviewed_at || row.ts)).filter(Boolean).sort()[0] || baselineTs;
  reviews.forEach((row) => {
    const ids = Array.isArray(row.issue_ids) ? row.issue_ids : [];
    add("review", row.role || "system", {
      ...row,
      text: ids.length
        ? `审查需求稿 v${row.baseline_version ?? "?"}：提出 ${ids.length} 个问题（${ids.join("、")}）`
        : `审查需求稿 v${row.baseline_version ?? "?"}：未提出新问题`,
    }, {
      id: row.task_id || `${row.role || "role"}-${row.round || ""}`,
      time: row.reviewed_at || row.ts || row.created_at || "", round: row.round,
      linkedIssues: ids.map((id) => issueById.get(id)).filter(Boolean),
    });
  });
  issues.forEach((row) => add("issue", row.role || "system", row, {
    id: row.id, time: issueTime(row) || firstReviewTs, round: row.round,
    linkedRevision: revisionById.get(row.revision_id) || null,
  }));
  revisions.forEach((row) => add("revision", "synthesizer", {
    ...row,
    text: `${row.id || "修订"} · ${row.issue_id || "—"} → ${row.requirement_id || "—"}：`
      + `${(Array.isArray(row.changed_fields) ? row.changed_fields : []).join("、") || row.action || "更新"}`,
  }, {
    id: row.id, time: row.created_at || row.ts || (row.verified && row.verified.at) || respondTs,
    round: row.round,
  }));

  if (!msgs.length) {
    feedEvents.forEach((row, index) => {
      const actorRaw = String(row.actor || row.role || "system");
      const role = actorRaw.includes(":") ? actorRaw.split(":").slice(1).join(":") : actorRaw;
      const eventRole = /^ai:|^role/.test(actorRaw) ? role : (actorRaw === "system" ? "system" : actorRaw);
      msgs.push({
        kind: "event", role: eventRole, id: row.action || `#${row.seq || index + 1}`,
        text: row.detail || row.summary || "", reason: "", round: row.round,
        stage: row.stage || "",
        time: row.ts || "", row, opts: { stage: row.stage, actorRaw, seq: row.seq },
        order: order++,
      });
    });
  }
  const timeValue = (msg) => {
    if (!msg.time) return Number.POSITIVE_INFINITY;
    const value = Date.parse(msg.time);
    return Number.isFinite(value) ? value : Number.POSITIVE_INFINITY;
  };
  msgs.sort((a, b) => {
    const at = timeValue(a);
    const bt = timeValue(b);
    if (at !== bt) return at - bt;
    return a.order - b.order;
  });
  return msgs;
}

function discussionValueText(value) {
  if (value == null || value === "") return "";
  if (Array.isArray(value)) {
    return value.map((item) => discussionValueText(item)).filter(Boolean).join("；");
  }
  if (typeof value === "object") {
    return Object.entries(value)
      .filter(([, item]) => !(item == null || item === "" || (Array.isArray(item) && !item.length)))
      .map(([key, item]) => `${key}：${discussionValueText(item)}`).join("；");
  }
  return String(value);
}

function discussionSubHtml(label, value, { block = false } = {}) {
  const text = discussionValueText(value);
  if (!text) return "";
  return `<div class="disc-sub"><b>${esc(label)}</b>${block
    ? `<div style="margin-top:3px;white-space:pre-wrap">${esc(text)}</div>`
    : ` · ${esc(text)}`}</div>`;
}

function discussionMoreHtml(summary, html) {
  if (!html) return "";
  return `<details class="disc-more"><summary>${esc(summary)}</summary>${html}</details>`;
}

function discussionRevisionSubs(row, { compact = false } = {}) {
  const core = [];
  const extra = [];
  if (row.verified && typeof row.verified === "object") {
    core.push(discussionSubHtml("独立复核",
      `${row.verified.role || row.verified.verified_by || "复核"}${row.verified.note ? "：" + row.verified.note : ""}`, { block: true }));
  }
  const before = row.before && typeof row.before === "object" ? row.before : null;
  const after = row.after && typeof row.after === "object" ? row.after : null;
  const changed = Array.isArray(row.changed_fields) ? row.changed_fields : [];
  const plainFields = [...new Set(changed.filter((name) =>
    typeof name === "string" && before && after && (name in before || name in after)))];
  plainFields.forEach((field) => {
    const oldValue = before[field];
    const newValue = after[field];
    if (JSON.stringify(oldValue) === JSON.stringify(newValue)) return;
    extra.push(`<div class="disc-sub"><b>${esc(field)} · 修改前</b><div style="margin-top:3px;white-space:pre-wrap">${esc(discussionValueText(oldValue) || "（空）")}</div></div>`);
    extra.push(`<div class="disc-sub"><b>${esc(field)} · 修改后</b><div style="margin-top:3px;white-space:pre-wrap">${esc(discussionValueText(newValue) || "（空）")}</div></div>`);
  });
  const productBefore = row.product_before && typeof row.product_before === "object" ? row.product_before : null;
  const productAfter = row.product_after && typeof row.product_after === "object" ? row.product_after : null;
  if (productBefore && productAfter) {
    Object.keys({ ...productBefore, ...productAfter }).forEach((key) => {
      if (JSON.stringify(productBefore[key]) === JSON.stringify(productAfter[key])) return;
      extra.push(`<div class="disc-sub"><b>product.${esc(key)} · 修改前</b><div style="margin-top:3px;white-space:pre-wrap">${esc(discussionValueText(productBefore[key]) || "（空）")}</div></div>`);
      extra.push(`<div class="disc-sub"><b>product.${esc(key)} · 修改后</b><div style="margin-top:3px;white-space:pre-wrap">${esc(discussionValueText(productAfter[key]) || "（空）")}</div></div>`);
    });
  }
  (row.decision_updates || []).forEach((update) => {
    if (!update || typeof update !== "object") return;
    const target = update.id || update.decision_id || "";
    const details = [
      update.action ? `动作 ${update.action}` : "",
      update.scope ? `范围 ${update.scope}` : "",
      update.choice ? `选择 ${update.choice}` : "",
      update.reason ? `理由 ${update.reason}` : "",
      update.policy ? `策略 ${update.policy}` : "",
    ].filter(Boolean).join("；");
    if (target || details) extra.push(discussionSubHtml(`决定更新${target ? " " + target : ""}`, details, { block: true }));
  });
  (row.assumption_updates || []).forEach((update) => {
    if (!update || typeof update !== "object") return;
    const target = update.id || "";
    const details = [
      update.action ? `动作 ${update.action}` : "",
      update.text ? `内容 ${update.text}` : "",
      update.verify_by ? `验证 ${update.verify_by}` : "",
      update.reason ? `理由 ${update.reason}` : "",
      update.replaced_by ? `替代 ${update.replaced_by}` : "",
    ].filter(Boolean).join("；");
    if (target || details) extra.push(discussionSubHtml(`假设更新${target ? " " + target : ""}`, details, { block: true }));
  });
  if (row.decision_table && typeof row.decision_table === "object" && Object.keys(row.decision_table).length) {
    extra.push(discussionSubHtml("决策表更新", row.decision_table, { block: true }));
  }
  if (Array.isArray(row.acceptance_changes) && row.acceptance_changes.length) {
    extra.push(discussionSubHtml("验收变更", row.acceptance_changes.map((op) => ({
      action: op.action || "update", id: op.id || "", text: op.text || op.new_text || "",
      reason: op.reason || "",
    })), { block: true }));
  }
  if (Array.isArray(row.acceptance_mapping) && row.acceptance_mapping.length) {
    extra.push(discussionSubHtml("验收映射", row.acceptance_mapping.map((item) => ({
      from: item.from || item.old || "", to: item.to || item.new || "", reason: item.reason || "",
    })), { block: true }));
  }
  if (row.impact_analysis && typeof row.impact_analysis === "object") {
    const analysis = row.impact_analysis;
    if (analysis.scope?.length) extra.push(discussionSubHtml("影响范围", analysis.scope.join("、")));
    if (analysis.superseded_decisions?.length) {
      extra.push(discussionSubHtml("被替代的旧决定", analysis.superseded_decisions.map((item) =>
        `${item.id}：${item.old_choice || ""} → ${item.new_choice || ""}`), { block: true }));
    }
    if (analysis.superseded_assumptions?.length) {
      extra.push(discussionSubHtml("被替代的旧假设", analysis.superseded_assumptions.map((item) =>
        `${item.id}：${item.old_text || ""} → ${item.new_text || ""}`), { block: true }));
    }
    if (analysis.preserved_rules?.length) {
      extra.push(discussionSubHtml("保留的既有规则", analysis.preserved_rules.map((item) =>
        `${item.requirement_id}：${item.rule}`), { block: true }));
    }
    if (analysis.acceptance_impact?.length) {
      const changedImpact = analysis.acceptance_impact.filter((item) => item.changed);
      extra.push(discussionSubHtml("验收影响", changedImpact.length ? changedImpact : "未改变验收条目", { block: true }));
    }
  }
  const extraHtml = extra.filter(Boolean).join("");
  if (compact) {
    return core.join("") + (extraHtml ? discussionMoreHtml("查看修改前后与影响明细", extraHtml) : "");
  }
  return [...core, ...extra].filter(Boolean).join("");
}

function discussionIssueSubs(row, linkedRevision = null, { compact = false } = {}) {
  const counterexample = row.counterexample && !String(row.counterexample).includes(String(row.text || ""))
    ? row.counterexample : "";
  const core = [
    discussionSubHtml("后果", row.consequence, { block: true }),
    discussionSubHtml("建议", row.suggestion, { block: true }),
    discussionSubHtml("复核", row.resolution ? {
      verified_by: row.resolution.verified_by || row.resolution.role || "",
      note: row.resolution.note || row.resolution.detail || "",
      baseline_version: row.resolution.baseline_version,
    } : "", { block: true }),
    discussionSubHtml("上次复核", row.status === "open" && row.last_verification ? {
      role: row.last_verification.role, note: row.last_verification.note,
      attempt: row.last_verification.attempt,
    } : "", { block: true }),
  ];
  const extra = [
    discussionSubHtml("反例", counterexample, { block: true }),
    discussionSubHtml("目标", [
      row.target_path, ...(row.target_refs || []), ...(row.requirement_refs || []),
    ].filter(Boolean).join("、")),
    discussionSubHtml("证据", row.evidence_refs?.length ? row.evidence_refs : row.evidence),
    discussionSubHtml("验证要求", row.verification, { block: true }),
    discussionSubHtml("关联修订", row.revision_id, {}),
  ];
  if (linkedRevision && linkedRevision.reason) {
    extra.push(discussionSubHtml("修订依据", linkedRevision.reason, { block: true }));
  }
  if (Array.isArray(row.failed_fixes) && row.failed_fixes.length) {
    extra.push(discussionSubHtml("失败修复记录", row.failed_fixes.slice(-3).map((item) => ({
      role: item.role, note: item.note, attempt: item.attempt, changed_fields: item.changed_fields,
    })), { block: true }));
  }
  const extraHtml = extra.filter(Boolean).join("");
  if (compact) {
    return core.filter(Boolean).join("") + (extraHtml ? discussionMoreHtml("查看目标、证据与失败记录", extraHtml) : "");
  }
  return [...core, ...extra].filter(Boolean).join("");
}

function discussionMessageStage(msg) {
  const raw = String(msg?.stage || msg?.opts?.stage || msg?.row?.stage || "").trim();
  if (raw && DISC_STAGE_LABELS[raw]) return DISC_STAGE_LABELS[raw];
  if (raw) return raw;
  if (msg?.kind === "human") return msg?.opts?.humanEvent ? "人工介入" : "人工输入";
  const byKind = {
    claim: "独立发散", objection: "独立发散", response: "独立发散", assumption: "独立发散",
    question: "需求澄清", option: "需求初稿", decision: "需求初稿",
    review: "审查需求稿", issue: "审查需求稿", revision: "修订与复核",
    event: "讨论过程",
  };
  return byKind[msg?.kind] || "";
}

function discussionMessageHtml(msg, data, { concise = false } = {}) {
  const roleId = String(msg.role || "system");
  const stageText = discussionMessageStage(msg);
  if (concise) {
    const isSystemRole = roleId === "system" || (["synthesizer", "host"].includes(roleId) && msg.kind === "event");
    const displayRole = isSystemRole
      ? (roleId === "synthesizer" ? "综合者" : "系统")
      : roleDisplayName(roleId, data);
    const avatar = isSystemRole
      ? `<span class="disc-avatar" style="background:#F1F5F9;color:#475569">${icon(roleId === "synthesizer" ? "sparkles" : "activity")}</span>`
      : roleAvatar(roleId, displayRole, "disc-avatar");
    const timeText = msg.time ? (String(msg.time).length > 12 ? fmtClock(msg.time) : String(msg.time))
      : (msg.round != null ? `第 ${msg.round} 轮` : "");
    const row = msg.row || {};
    const response = msg.kind === "objection" && msg.opts && msg.opts.response
      ? String(msg.opts.response.argument || msg.opts.response.reason || msg.opts.response.text || "").trim()
      : "";
    return `<div class="disc-msg disc-msg--${esc(msg.kind)}">
      ${avatar}
      <div class="disc-bubble">
        <div class="disc-head"><span class="disc-role-name">${esc(displayRole)}</span>${stageText ? `<span class="disc-stage">${esc(stageText)}</span>` : ""}${timeText ? `<span class="disc-time">${esc(timeText)}</span>` : ""}</div>
        <div class="disc-text">${esc(msg.text)}</div>
        ${response ? `<div class="disc-text muted" style="margin-top:4px">回应：${esc(panClip(response, 120))}</div>` : ""}
        ${msg.kind === "objection" && row.severity === "blocking" ? `<div class="disc-tags">${severityBadge(row.severity)}</div>` : ""}
      </div>
    </div>`;
  }
  const humanRow = msg.kind === "human" ? (msg.opts.human || msg.row || {}) : null;
  const humanEvent = Boolean(msg.kind === "human" && msg.opts.humanEvent);
  const humanActor = humanRow ? String(humanRow.actor || "人工") : "";
  const isSystem = roleId === "system" || (["synthesizer", "host"].includes(roleId) && msg.kind === "event");
  const displayRole = humanRow
    ? (humanActor === "人工" || !humanActor ? "人工介入" : `人工 · ${humanActor}`)
    : (isSystem ? (roleId === "synthesizer" ? "综合者" : "系统") : roleDisplayName(roleId, data));
  const avatar = humanRow
    ? `<span class="disc-avatar disc-avatar--human">${icon("user")}</span>`
    : (isSystem
      ? `<span class="disc-avatar" style="background:#F1F5F9;color:#475569">${icon(roleId === "synthesizer" ? "sparkles" : "activity")}</span>`
      : roleAvatar(roleId, displayRole, "disc-avatar"));
  const row = msg.row || {};
  const kindLabel = DISC_KIND_LABEL[msg.kind] || msg.kind;
  const kindIcon = DISC_KIND_ICON[msg.kind] || "message";
  const timeText = msg.time ? (String(msg.time).length > 12 ? fmtClock(msg.time) : String(msg.time))
    : (msg.round != null ? `第 ${msg.round} 轮` : "");
  const tags = [];
  tags.push(`<span class="badge kind">${icon(kindIcon)}${esc(kindLabel)}</span>`);
  if (msg.id && msg.kind !== "review" && !humanEvent) tags.push(`<span class="disc-id">${esc(msg.id)}</span>`);
  const subs = [];
  if (msg.kind === "claim") {
    if (msg.reason) subs.push(discussionSubHtml("理由", msg.reason, { block: true }));
    if (Array.isArray(row.assumes) && row.assumes.length) {
      subs.push(discussionSubHtml("依赖假设", row.assumes.join("、"), { block: true }));
    }
    if (row.stage) tags.push(`<span class="badge kind">${esc(DISC_STAGE_LABELS[row.stage] || row.stage)}</span>`);
    const refs = [...(row.requirement_ids || []), ...(row.design_refs || [])];
    if (refs.length) tags.push(`<span class="badge kind">关联 ${esc(refs.join(" / "))}</span>`);
    if (row.evidence) tags.push(evidenceTypeBadge(row.evidence));
  } else if (msg.kind === "objection") {
    if (row.severity) tags.push(severityBadge(row.severity));
    if (row.status) tags.push(enumBadge(row.status));
    if (row.outcome) tags.push(enumBadge(row.outcome));
    if (row.target) tags.push(`<span class="badge kind">指向 ${esc(row.target)}</span>`);
    if (row.requirement_id) tags.push(`<span class="badge kind">${esc(row.requirement_id)}</span>`);
    subs.push(discussionSubHtml("后果", row.consequence, { block: true }));
    subs.push(discussionSubHtml("建议", row.suggestion, { block: true }));
    subs.push(discussionSubHtml("关联问题", row.issue_id));
    const resp = msg.opts.response;
    if (resp) {
      const outcome = resp.position || resp.outcome || resp.verdict || "";
      const arg = resp.argument || resp.reason || resp.text || "";
      subs.push(`<div class="disc-sub"><b>${esc(roleDisplayName(resp.role, data))} 回应</b>${outcome ? " · " + enumBadge(outcome) : ""}${arg ? `<div style="margin-top:3px;white-space:pre-wrap">${esc(arg)}</div>` : ""}${resp.evidence ? `<div style="margin-top:3px">依据：${esc(resp.evidence)}</div>` : ""}</div>`);
    }
    if (row.resolution) subs.push(discussionSubHtml("处理结果", row.resolution, { block: true }));
  } else if (msg.kind === "response") {
    if (row.outcome || row.position) tags.push(enumBadge(row.outcome || row.position));
    if (msg.opts.target) tags.push(`<span class="badge kind">回应 ${esc(msg.opts.target)}</span>`);
    if (row.evidence) tags.push(`<span class="badge kind">依据类型 ${esc(row.evidence)}</span>`);
    if (msg.reason) subs.push(discussionSubHtml("理由", msg.reason, { block: true }));
  } else if (msg.kind === "option") {
    if (row.cost_days != null) tags.push(`<span class="badge kind">${esc(row.cost_days)} 天</span>`);
    if (row.satisfies) tags.push(enumBadge(row.satisfies));
    subs.push(discussionSubHtml("风险", row.risk, { block: true }));
    subs.push(discussionSubHtml("取舍", row.tradeoffs, { block: true }));
    if (Array.isArray(row.based_on) && row.based_on.length) {
      subs.push(discussionSubHtml("依据主张", row.based_on.join("、")));
    }
  } else if (msg.kind === "decision") {
    if (row.scope) tags.push(`<span class="badge kind">范围 ${esc(row.scope)}</span>`);
    if (row.policy) tags.push(`<span class="badge kind">策略 ${esc(row.policy)}</span>`);
    if (row.satisfies) tags.push(enumBadge(row.satisfies));
    if (row.choice && msg.text !== row.choice) subs.push(discussionSubHtml("选择", row.choice, { block: true }));
    if (row.risk) subs.push(discussionSubHtml("风险", row.risk, { block: true }));
    if (row.tradeoffs) subs.push(discussionSubHtml("取舍", row.tradeoffs, { block: true }));
  } else if (msg.kind === "assumption") {
    if (row.status) tags.push(enumBadge(row.status));
    if (row.role) tags.push(`<span class="badge kind">${esc(roleDisplayName(row.role, data))}</span>`);
    subs.push(discussionSubHtml("验证方式", row.verify_by || row.verification, { block: true }));
    subs.push(discussionSubHtml("来源", row.source));
    if (row.superseded_by) subs.push(discussionSubHtml("已被替代", `${row.superseded_by}${row.superseded_reason ? "：" + row.superseded_reason : ""}`, { block: true }));
  } else if (msg.kind === "question") {
    tags.push(row.blocking ? '<span class="badge sev-blocking">阻断</span>' : '<span class="badge kind">可延后</span>');
    if (row.status) tags.push(enumBadge(row.status));
    if (row.owner) tags.push(`<span class="badge kind">责任 ${esc(row.owner)}</span>`);
    if (row.source) tags.push(`<span class="badge kind">来源 ${esc(row.source)}</span>`);
    if (row.resolution) subs.push(discussionSubHtml("处理结果", row.resolution, { block: true }));
  } else if (msg.kind === "review") {
    tags.push(`<span class="badge kind">${esc(detailText(row.verdict === "clean" ? "未提出问题" : (row.verdict || "已审查")))}</span>`);
    const linked = msg.opts.linkedIssues || [];
    if (linked.length) {
      linked.forEach((issue) => {
        const meta = [
          issue.requirement_id ? `${issue.requirement_id}${issue.field ? "." + issue.field : ""}` : "",
          issue.severity ? `严重级 ${issue.severity}` : "",
          issue.status ? `状态 ${issue.status}` : "",
        ].filter(Boolean).join(" · ");
        const impact = issue.consequence ? `<div style="margin-top:3px;white-space:pre-wrap">影响：${esc(issue.consequence)}</div>` : "";
        subs.push(`<div class="disc-sub"><b>${esc(issue.id)} · ${esc(issue.text || "")}</b>${meta ? `<div style="margin-top:2px">${esc(meta)}</div>` : ""}${impact}</div>`);
      });
    } else if (row.issue_ids?.length) {
      subs.push(discussionSubHtml("关联问题", row.issue_ids.join("、")));
    }
  } else if (msg.kind === "issue") {
    if (row.severity) tags.push(severityBadge(row.severity));
    if (row.status) tags.push(enumBadge(row.status));
    if (row.requirement_id) tags.push(`<span class="badge kind">${esc(row.requirement_id)}${row.field ? "." + esc(row.field) : ""}</span>`);
    subs.push(discussionIssueSubs(row, msg.opts.linkedRevision, { compact: true }));
  } else if (msg.kind === "revision") {
    if (row.issue_id) tags.push(`<span class="badge kind">${esc(row.issue_id)}</span>`);
    if (row.requirement_id) tags.push(`<span class="badge kind">${esc(row.requirement_id)}</span>`);
    tags.push(row.verified ? '<span class="badge passed">已复核</span>' : '<span class="badge blocked">待复核</span>');
    subs.push(discussionRevisionSubs(row, { compact: true }));
  } else if (msg.kind === "human") {
    const human = msg.opts.human || msg.row || {};
    if (humanEvent) {
      tags.push(`<span class="badge kind">${esc(msg.opts.eventActionLabel || "人工介入")}</span>`);
    } else {
      tags.push(`<span class="badge kind">${esc(humanInputCategoryLabel(human.category))}</span>`);
      if (human.status) {
        tags.push(`<span class="badge ${humanInputStatusBadge(human.status)}">${esc(humanInputStatusLabel(human.status))}</span>`);
      }
      if (human.sequence != null) tags.push(`<span class="badge kind">序号 #${esc(human.sequence)}</span>`);
      if (human.submitted_version != null) tags.push(`<span class="badge kind">提交时 v${esc(human.submitted_version)}</span>`);
      subs.push(discussionSubHtml("提交原因", human.reason, { block: true }));
      if (human.clarification_question) {
        subs.push(discussionSubHtml("待澄清", panClip(String(human.clarification_question), 240), { block: true }));
      }
      if (human.status === "applied") {
        const bits = [];
        if (human.applied_version != null) bits.push(`基线 v${human.applied_version}`);
        const resolution = human.resolution && typeof human.resolution === "object" ? human.resolution : {};
        if (resolution.via === "initial_draft") bits.push("通过初稿纳入");
        else if (resolution.via === "issue_flow") bits.push("通过问题流程复核");
        if (resolution.issue_id || human.candidate_issue_id) {
          bits.push(`复核 ${resolution.issue_id || human.candidate_issue_id}`);
        }
        if (resolution.verified_by) bits.push(`复核方 ${resolution.verified_by}`);
        if (resolution.note) bits.push(panClip(String(resolution.note), 160));
        if (bits.length) subs.push(discussionSubHtml("落实位置", bits.join("；"), { block: true }));
      }
      if (human.conclusion_reason) {
        subs.push(discussionSubHtml(human.status === "not_adopted" ? "不采纳理由" : "说明",
          panClip(String(human.conclusion_reason), 240), { block: true }));
      }
      if (human.error) subs.push(discussionSubHtml("处理失败", panClip(String(human.error), 240), { block: true }));
      if (Array.isArray(human.supersedes) && human.supersedes.length) {
        subs.push(discussionSubHtml("替代输入", human.supersedes.join("、")));
      }
      if (human.superseded_by) subs.push(discussionSubHtml("已被替代", human.superseded_by));
    }
  } else if (msg.kind === "event") {
    const stageLabel = DISC_STAGE_LABELS[msg.opts.stage] || msg.opts.stage;
    if (stageLabel) tags.push(`<span class="badge kind">${esc(stageLabel)}</span>`);
  }
  if (msg.reason && msg.kind !== "claim" && msg.kind !== "response" && msg.kind !== "human") {
    subs.push(discussionSubHtml("依据", msg.reason, { block: true }));
  }
  return `<div class="disc-msg disc-msg--${esc(msg.kind)}">
    ${avatar}
    <div class="disc-bubble">
      <div class="disc-head">
        <span class="disc-role-name">${esc(displayRole)}</span>
        ${isSystem ? "" : `<span class="disc-role-id">${esc(roleId)}</span>`}
        ${stageText ? `<span class="disc-stage">${esc(stageText)}</span>` : ""}
        ${timeText ? `<span class="disc-time">${esc(timeText)}</span>` : ""}
      </div>
      <div class="disc-text">${esc(msg.text)}</div>
      ${subs.join("")}
      <div class="disc-tags">${tags.join("")}</div>
    </div>
  </div>`;
}

function discussionFeedCard(data, disc, res, { lp = liveProgressOf(), running = jobRunning(), concise = false } = {}) {
  const msgs = discussionTranscript(data, disc, res);
  const activeIds = (lp && lp.active_roles) || [];
  const typing = running && activeIds.length
    ? activeIds.map((id) => `<div class="disc-msg">
        ${roleAvatar(id, roleDisplayName(id, data), "disc-avatar")}
        <div class="disc-bubble"><div class="disc-head"><span class="disc-role-name">${esc(roleDisplayName(id, data))}</span></div>
          <div class="disc-typing"><span class="typing-dots"><i></i><i></i><i></i></span>正在思考并组织观点…</div>
        </div></div>`).join("") : "";
  const conciseKinds = new Set(["claim", "objection", "response", "decision", "option", "assumption", "question"]);
  const shown = concise ? msgs.filter((msg) => conciseKinds.has(msg.kind)) : msgs;
  return `<section class="card disc-room-card">
    <h4>${icon("message-circle")}讨论现场<span class="count">${shown.length} 条发言</span></h4>
    ${shown.length || typing
      ? `<div class="disc-feed">${shown.map((msg) => discussionMessageHtml(msg, data, { concise })).join("")}${typing}</div>`
      : `<p class="muted">还没有可展示的发言记录；讨论开始后会在这里按角色实时出现。</p>`}
  </section>`;
}

function discussionTimelineEntries(data = {}, disc = null, res = null) {
  const safeData = data || {};
  const safeDisc = disc || {};
  const pickList = (...values) => values.find((value) => Array.isArray(value) && value.length) || [];
  const baseline = (safeDisc.baseline && typeof safeDisc.baseline === "object") ? safeDisc.baseline
    : ((res?.baseline && typeof res.baseline === "object") ? res.baseline : {});
  const events = pickList(safeData.events, res && res.events, safeDisc.events);
  const reviews = pickList(safeDisc.reviews, safeData.reviews, safeData.board && safeData.board.reviews, baseline.reviews);
  const claims = pickList(safeData.claims, safeDisc.claims);
  const assumptions = pickList(safeData.board && safeData.board.assumptions, safeDisc.assumptions);
  const humanInputs = pickList(
    safeDisc.human_inputs, safeData.human_inputs,
    res && res.discussion && res.discussion.human_inputs, res && res.human_inputs) || [];
  const clean = (value, limit = 110) => panClip(String(value || "").replace(/\s+/g, " ").trim(), limit);
  const entries = [];
  let sequence = 0;
  const push = (entry) => {
    entries.push({ index: sequence++, ...entry });
  };
  const humanStatusAction = (status, category = "change") => {
    const kind = category === "issue" ? "人工问题"
      : (category === "suggestion" ? "人工建议" : "人工变更");
    if (status === "applied") return `${kind}已落实`;
    if (status === "blocked" || status === "rejected" || status === "failed") return "人工输入处理受阻";
    if (status === "generating_preview" || status === "processing") return "正在生成修改预览";
    if (status === "pending_confirmation") return "修改预览待确认";
    if (status === "candidate_pending_review") return "候选基线待独立复核";
    if (status === "needs_supplement" || status === "needs_clarification") return "人工输入需补充";
    if (status === "not_adopted") return "普通建议未采纳";
    if (status === "superseded") return "人工输入已替代";
    if (status === "withdrawn") return "人工输入已撤回";
    return "人工输入已收到";
  };
  const humanEventsCovered = humanInputs.length > 0;
  const claimEvents = [];
  events.forEach((row) => {
    const action = String(row?.action || row?.type || "");
    if (action === "claims_written") { claimEvents.push(row); return; }
    if (humanEventsCovered && /^(?:change_request_|human_input_)/.test(action)) return;
    const stage = String(row?.stage || "");
    const titles = {
      run_created: "创建运行", clarify_questions: "需求澄清", baseline_drafted: "需求初稿",
      baseline_revision_round: "自动修订", baseline_published: "发布门禁",
      consensus_decided: "达成共识", substage_skipped: "跳过阶段",
      discussion_completed: "讨论完成", requirement_gate_stopped: "门禁未通过",
      questions_pending: "等待人工答复", answers_submitted: "人工答复已提交",
      discussion_answers_applied: "应用人工答复", objection_resolved: "人工裁决异议",
      diverge_skipped: "跳过独立发散",
    };
    push({
      ts: row?.ts || "", round: row?.round,
      actorRaw: String(row?.actor || "system"), stage,
      action: titles[action] || action || DISC_STAGE_LABELS[stage] || "动态",
      detail: clean(row?.detail || row?.summary || textOf(row), 110),
    });
  });
  if (claimEvents.length) {
    const ts = claimEvents.map((row) => row?.ts).filter(Boolean).sort().pop() || "";
    const last = claimEvents[claimEvents.length - 1] || {};
    push({
      ts, round: last.round ?? 1,
      actorRaw: "system", stage: "diverge", action: "独立发散",
      detail: clean(`${claimEvents.length} 个角色完成发散，共 ${claims.length} 条主张、${assumptions.length} 条假设`, 110),
    });
  }
  humanInputs.forEach((row) => {
    const category = String(row?.category || "change");
    const actor = String(row?.actor || "人工");
    const created = row?.created_at || row?.ts || "";
    const submittedLabel = category === "issue" ? "提交人工问题"
      : (category === "suggestion" ? "提交人工建议" : "提交人工变更");
    push({
      ts: created, round: null, actorRaw: `human:${actor}`, stage: "",
      action: submittedLabel,
      detail: clean([row?.text || "", row?.reason ? `原因：${row.reason}` : ""].filter(Boolean).join("；"), 110),
    });
    const history = Array.isArray(row?.status_history) ? row.status_history : [];
    let lastStatus = "received";
    if (history.length) {
      history.forEach((step) => {
        const status = String(step?.status || "");
        if (!status || status === "received" || status === lastStatus) return;
        lastStatus = status;
        push({
          ts: step?.at || row?.updated_at || created, round: null,
          actorRaw: `human:${actor}`, stage: "", action: humanStatusAction(status, category),
          detail: clean(step?.detail || row?.error || row?.conclusion_reason
            || (row?.resolution && row.resolution.note) || row?.text || "", 110),
        });
      });
      if (lastStatus === "received" && row?.status && !["received", "pending", "processing"].includes(row.status)) {
        push({
          ts: row?.updated_at || created, round: null, actorRaw: `human:${actor}`, stage: "",
          action: humanStatusAction(row.status, category),
          detail: clean(row?.error || row?.conclusion_reason
            || (row?.resolution && row.resolution.note) || row?.text || "", 110),
        });
      }
    } else if (row?.status && !["received", "pending", "processing"].includes(row.status)) {
      push({
        ts: row?.updated_at || row?.resolved_at || created, round: null,
        actorRaw: `human:${actor}`, stage: "", action: humanStatusAction(row.status, category),
        detail: clean(row?.error || row?.conclusion_reason
          || (row?.resolution && row.resolution.note) || row?.text || "", 110),
      });
    }
  });
  const timelineIssues = pickList(safeDisc.issues, safeData.issues);
  const timelineIssueById = new Map(timelineIssues.filter((row) => row && row.id).map((row) => [row.id, row]));
  const reviewRounds = new Map();
  reviews.forEach((row) => {
    const round = row?.round ?? "";
    const version = row?.baseline_version ?? "";
    const key = `${round}|${version}`;
    if (!reviewRounds.has(key)) {
      reviewRounds.set(key, { round, version, roles: new Set(), issues: new Set(), ts: "" });
    }
    const bucket = reviewRounds.get(key);
    if (row?.role) bucket.roles.add(row.role);
    (Array.isArray(row?.issue_ids) ? row.issue_ids : []).forEach((id) => bucket.issues.add(id));
    if (row?.reviewed_at && (!bucket.ts || row.reviewed_at > bucket.ts)) bucket.ts = row.reviewed_at;
  });
  reviewRounds.forEach((bucket) => {
    const issueText = [...bucket.issues].map((id) => {
      const issue = timelineIssueById.get(id);
      return issue && issue.text ? `${id} ${issue.text}` : id;
    }).join("；");
    const versionText = bucket.version !== "" ? ` · 基线 v${bucket.version}` : "";
    push({
      ts: bucket.ts, round: bucket.round,
      actorRaw: "system", stage: "critique", action: "角色审查",
      detail: clean(`第 ${bucket.round} 轮${versionText}审查：${bucket.roles.size} 个角色完成`
        + (bucket.issues.size ? `，提出 ${bucket.issues.size} 个问题` + (issueText ? `：${issueText}` : "") : "，未提出新问题"), 110),
    });
  });
  entries.sort((a, b) => {
    const at = Date.parse(a.ts || "");
    const bt = Date.parse(b.ts || "");
    const aOk = Number.isFinite(at);
    const bOk = Number.isFinite(bt);
    if (aOk && bOk && at !== bt) return at - bt;
    if (aOk !== bOk) return aOk ? -1 : 1;
    if ((a.round ?? -1) !== (b.round ?? -1)) return (a.round ?? -1) - (b.round ?? -1);
    return a.index - b.index;
  });
  return entries;
}

function discussionTimelineActor(entry, data) {
  const actorRaw = String(entry?.actorRaw || "system");
  const role = actorRaw.includes(":") ? actorRaw.split(":").slice(1).join(":") : actorRaw;
  const isHuman = actorRaw === "human" || actorRaw.startsWith("human:");
  const isSystem = !actorRaw || actorRaw === "system" || actorRaw === "host";
  const humanName = actorRaw === "human" ? "" : role;
  const label = isHuman ? (humanName ? `人工 · ${humanName}` : "人工介入")
    : (isSystem ? "系统" : roleDisplayName(role, data || {}));
  const roleId = isHuman ? "human" : (isSystem ? "host" : role);
  return { actorRaw, roleId, label, isHuman, isSystem };
}

function discussionTimelineButton(data = {}, disc = null, res = null) {
  const count = discussionTimelineEntries(data, disc, res).length;
  if (!count) return "";
  return `<button class="btn ghost small" data-discussion-timeline>${icon("clock")}讨论时间线 <span class="muted">${count}</span></button>`;
}

function discussionTimelineModalHtml(data = {}, disc = null, res = null) {
  const entries = discussionTimelineEntries(data, disc, res);
  if (!entries.length) return '<p class="muted">暂无讨论时间线记录。</p>';
  const rows = entries.map((entry) => {
    const actor = discussionTimelineActor(entry, data);
    const avatar = actor.isHuman
      ? `<span class="disc-avatar disc-avatar--human" style="width:30px;height:30px;border-radius:9px">${icon("user")}</span>`
      : (actor.isSystem
        ? `<span class="disc-avatar" style="background:#F1F5F9;color:#475569;width:30px;height:30px;border-radius:9px">${icon("activity")}</span>`
        : roleAvatar(actor.roleId, actor.label, "disc-avatar"));
    const time = entry.ts ? fmtClock(entry.ts) : (entry.round != null ? `第 ${entry.round} 轮` : "");
    const stage = DISC_STAGE_LABELS[entry.stage] || entry.stage || "";
    return `<div class="disc-msg${actor.isHuman ? " disc-msg--human" : ""}" style="grid-template-columns:30px minmax(0,1fr);gap:9px">
      ${avatar}
      <div class="disc-bubble" style="border-radius:4px 11px 11px 11px;padding:9px 11px">
        <div class="disc-head" style="margin-bottom:3px">
          <span class="disc-role-name">${esc(actor.label)}</span>
          ${stage ? `<span class="badge kind">${esc(stage)}</span>` : ""}
          ${entry.round != null ? `<span class="badge kind">第 ${esc(entry.round)} 轮</span>` : ""}
          <span class="disc-time">${esc(time)}</span>
        </div>
        <div class="disc-text" style="font-size:12.5px"><b>${esc(entry.action)}</b>${entry.detail ? ` · ${esc(entry.detail)}` : ""}</div>
      </div>
    </div>`;
  }).join("");
  return `<div class="disc-feed" style="gap:9px">${rows}</div>`;
}

function openDiscussionTimeline() {
  const result = getResult() || {};
  const disc = result.discussion || (viewRunDetail() || {}).discussion || {};
  openModal({
    title: "讨论时间线",
    hint: "按时间汇总讨论、审查与发布进展。",
    content: discussionTimelineModalHtml(discussionData(), disc, result),
    needReason: false,
  });
}

const BEFORE_ROLE_IDS = ["ba", "user", "tech", "innovation", "risk", "skeptic"];

function liveDiscussionPhase(logs) {
  let phase = "";
  for (const row of logs || []) {
    const text = String((row && row.text) || "");
    if (text.includes("开始人工问题独立复核")) phase = "question_audit";
    else if (text.includes("开始问题收敛") || text.includes("问题收敛：")) phase = "convergence";
    else if (text.includes("问题收敛与人工问题复核处理结束")) phase = "done";
  }
  return phase;
}

function stageLivePostDiscussion(lp, logs, extraHtml, transcript, data = null, disc = null, result = null) {
  const running = jobRunning();
  const step = (lp && lp.spec_step) || "snapshot";
  const labels = {
    snapshot: "解析需求快照", features: "归纳功能清单", drafts: "生成候选方案草案",
    review: "多角色评审方案", spec: "整合设计规格", audit: "规格自审查", done: "需求分析完成",
  };
  const label = labels[step] || "后续阶段";
  const stages = discussionStagesFor(null, lp);
  const rows = logs.slice(-40).reverse().map((row) => `<div class="disc-msg" style="grid-template-columns:30px minmax(0,1fr);gap:9px">
    <span class="disc-avatar" style="background:#EEF2FF;color:#4F46E5;width:30px;height:30px;border-radius:9px">${icon("activity")}</span>
    <div class="disc-bubble" style="border-radius:4px 11px 11px 11px;padding:9px 11px">
      <div class="disc-head" style="margin-bottom:3px"><span class="disc-role-name">运行日志</span><span class="disc-time">${row.at != null ? esc(Math.round(row.at)) + "s" : ""}</span></div>
      <div class="disc-text" style="font-size:12.5px">${esc(row.text || "")}</div>
    </div></div>`).join("");
  return `<div class="page">
    ${pageHero("六角色讨论", `讨论已完成 · 当前：${label}${running ? "" : "（已结束）"}`, discussionTimelineButton(data, disc, result))}
    ${extraHtml || ""}
    <section class="live-panel${running ? " is-running" : ""}">
      <div class="live-head">
        <span class="live-badge ${running ? "is-live" : "is-done"}"><span class="pulse"></span>${running ? "LIVE" : "已结束"}</span>
        <strong class="live-title">讨论与发布门禁已完成 · 正在${esc(label)}</strong>
        <span class="live-meta">讨论记录保留在本页，可随时从左侧进入下一阶段${running ? " · 页面每 2 秒刷新" : ""}</span>
      </div>
      <div class="live-progress-line"><i style="width:100%"></i></div>
      <div class="stage-track">${stages.map((row) => `<span class="stage-pill done">${icon("check")}${esc(row.label)}</span>`).join("")}</div>
    </section>
    <section class="card">
      <h4>${icon("activity")}实时动态<span class="count">${logs.length} 条</span></h4>
      ${rows ? `<div class="disc-feed" style="gap:9px">${rows}</div>` : '<p class="muted">正在处理后续阶段，完成后自动显示完整讨论记录。</p>'}
    </section>
    ${transcript}
  </div>`;
}

function stageLiveDiscussion(extraHtml = "", result = null, afterPanelHtml = "") {
  const lp = liveProgressOf();
  const logs = jobLogs();
  const disc = result?.discussion;
  const data = disc ? discussionData() : null;
  const transcript = disc ? discussionFeedCard(data, disc, result) : "";
  if (discussionLiveFinished(lp)) return stageLivePostDiscussion(lp, logs, extraHtml + afterPanelHtml, transcript, data, disc, result);
  const running = jobRunning();
  const stages = discussionStagesFor(disc, lp);
  const activeIds = (lp && lp.active_roles) || [];
  const doneIds = (lp && lp.done_roles) || [];
  const failedIds = (lp && lp.failed_roles) || [];
  const postPhase = liveDiscussionPhase(logs);
  const postActive = postPhase === "convergence" || postPhase === "question_audit";
  const postLabel = postPhase === "question_audit" ? "人工问题独立复核" : "问题收敛";
  const roleIds = [...new Set([...activeIds, ...failedIds, ...doneIds, ...BEFORE_ROLE_IDS])];
  const roleFocus = { ba: "识别用户、场景与需求缺口", user: "真实使用场景与迁移成本", tech: "技术可行性与实现风险", innovation: "替代方案与差异化能力", risk: "成本、进度与实施风险", skeptic: "攻击关键假设与证据", synthesizer: "整合需求稿并自动裁决修订" };
  const rolesHtml = roleIds.map((id) => {
    const active = activeIds.includes(id);
    const failed = failedIds.includes(id);
    const done = doneIds.includes(id);
    const activeText = postActive ? (id === "ba" ? (postPhase === "question_audit" ? "复核问题中" : "整理问题中") : "处理中") : "发言中";
    const status = active ? activeText : failed ? "调用失败" : done ? "已发言" : "等待中";
    const statusCls = active ? "role-live" : failed ? "" : done ? "role-done" : "role-idle";
    return `<div class="role-card${active ? " is-active" : ""}">
      ${roleAvatar(id, roleDisplayName(id, {}))}
      <div class="role-main"><b>${esc(roleDisplayName(id, {}))}</b><p>${esc(roleFocus[id] || "协作角色")}</p></div>
      <div class="role-meta"><span class="${statusCls}">${active ? "● " : ""}${status}</span></div>
    </div>`;
  }).join("");
  const rows = logs.slice(-60).reverse().map((row) => `<div class="disc-msg" style="grid-template-columns:30px minmax(0,1fr);gap:9px">
    <span class="disc-avatar" style="background:#EEF2FF;color:#4F46E5;width:30px;height:30px;border-radius:9px">${icon("activity")}</span>
    <div class="disc-bubble" style="border-radius:4px 11px 11px 11px;padding:9px 11px">
      <div class="disc-head" style="margin-bottom:3px"><span class="disc-role-name">运行日志</span><span class="disc-time">${row.at != null ? esc(Math.round(row.at)) + "s" : ""}</span></div>
      <div class="disc-text" style="font-size:12.5px">${esc(row.text || "")}</div>
    </div></div>`).join("");
  const doneCount = stages.filter((row) => row.done).length;
  const allDone = stages.length > 0 && doneCount === stages.length;
  const percent = stages.length ? Math.round((doneCount / stages.length) * 100) : 0;
  const current = stages.find((row) => row.active);
  const title = postActive
    ? (postPhase === "question_audit" ? "讨论已完成 · 正在独立复核人工问题" : "讨论已完成 · 正在收敛问题")
    : (!running ? "六角色讨论已结束"
      : (current ? `六角色正在协作 · ${current.label}`
        : (allDone ? "阶段已完成 · 正在检查发布门禁" : "六角色讨论进行中")));
  const leadPhase = postActive ? `${postLabel}中`
    : (!running ? "已结束"
      : (current ? `${current.label}中`
        : (allDone ? "正在检查发布门禁" : "正在实时生成")));
  const liveAction = lp && (lp.current_action || lp.output_repair) ? String(lp.current_action || lp.output_repair) : "";
  const batchInfo = lp && lp.batches && lp.batches.total
    ? `需求批次 ${(lp.batches.done || []).length}/${lp.batches.total}${lp.batches.current ? " · 当前 " + lp.batches.current : ""}${lp.batches.failed ? " · 失败 " + lp.batches.failed : ""}`
    : "";
  const metaText = postActive
    ? `讨论 <b>${doneCount}/${stages.length}</b> 个子阶段已完成 · 正在${postLabel}${running ? " · 页面每 2 秒刷新" : ""}`
    : (allDone && running
      ? `已完成 <b>${doneCount}/${stages.length}</b> 个子阶段 · 正在检查质量门禁 · 页面每 2 秒刷新`
      : `已完成 <b>${doneCount}/${stages.length}</b> 个子阶段${running ? " · 页面每 2 秒刷新" : ""}`)
      + (liveAction ? ` · ${esc(liveAction)}` : "") + (batchInfo ? ` · ${esc(batchInfo)}` : "");
  return `<div class="page">
    ${pageHero("六角色讨论", `需求分析${running ? "进行中" : "已结束"} · 第 ${lp && lp.round != null ? esc(lp.round) : "—"} 轮 · ${esc(leadPhase)}`, discussionTimelineButton(data, disc, result))}
    ${extraHtml || ""}
    <section class="live-panel${running ? " is-running" : ""}">
      <div class="live-head">
        <span class="live-badge ${running ? "is-live" : "is-done"}"><span class="pulse"></span>${running ? "LIVE" : "已结束"}</span>
        <strong class="live-title">${esc(title)}</strong>
        <span class="live-meta">${metaText}</span>
      </div>
      <div class="live-progress-line"><i style="width:${percent}%"></i></div>
      <div class="stage-track">${stages.map((row) => `<span class="stage-pill ${row.done ? "done" : row.active ? "active" : ""}">${row.done ? icon("check") : row.active ? '<span class="dot-mini"></span>' : icon("circle")}${esc(row.label)}</span>`).join("")}</div>
      ${activeIds.length ? `<div class="live-roles">${activeIds.map((id) => `<span class="live-role-chip is-active">${roleAvatar(id, roleDisplayName(id, {}))}${esc(roleDisplayName(id, {}))}</span>`).join("")}${doneIds.filter((id) => !activeIds.includes(id)).map((id) => `<span class="live-role-chip is-done">${roleAvatar(id, roleDisplayName(id, {}))}${esc(roleDisplayName(id, {}))}</span>`).join("")}</div>` : ""}
    </section>
    ${afterPanelHtml || ""}
    ${rolesHtml ? `<div class="role-grid">${rolesHtml}</div>` : ""}
    ${transcript}
    <section class="card">
      <h4>${icon("activity")}实时动态<span class="count">${logs.length} 条</span></h4>
      ${rows ? `<div class="disc-feed" style="gap:9px">${rows}</div>` : '<p class="muted">正在提交任务，等待第一条进度…每个阶段结束会写入运行目录，完成后自动切换为完整讨论记录。</p>'}
    </section>
  </div>`;
}

function discussionStatStrip(disc, data) {
  const rows = [
    ["参与角色", (disc.roles || []).filter((r) => r.participated).length + "/" + (disc.roles || []).length, "users"],
    ["主张", (data.claims || disc.claims || []).length, "message-circle"],
    ["异议", (data.objections || disc.objections || []).length, "alert"],
    ["候选方案", (data.options || disc.options || []).length, "layers"],
    ["决策", (data.decisions || disc.decisions || []).length, "sparkles"],
    ["关键假设", (data.board?.assumptions || disc.assumptions || []).length, "circle"],
    ["未决问题", (data.board?.open_questions || disc.open_questions || []).length, "target"],
  ];
  return `<div class="stat-strip">${rows.map(([label, value, iconName]) => `<span class="stat-chip">${icon(iconName)}${esc(label)} <b>${esc(value)}</b></span>`).join("")}</div>`;
}

function baselineLoopCard(baseline) {
  if (!baseline || !Array.isArray(baseline.requirements)) return "";
  const gate = baseline.gate || {};
  const passed = Boolean(gate.passed);
  const statusLabel = baseline.status === "published" ? "已发布"
    : baseline.status === "stopped" ? "已停止" : "审查中";
  const product = baseline.product || {};
  const reqRows = baseline.requirements.map((req) => {
    const acceptance = (req.acceptance || []).map((item) => `<li>${esc(item)}</li>`).join("") || "<li>缺少可判定验收条件</li>";
    const exceptions = (req.exceptions || []).map((item) => `<li>${esc(item)}</li>`).join("");
    return `<details style="margin-top:8px">
      <summary style="cursor:pointer;font-weight:600">${esc(req.id)} · ${esc(req.name || "")}
        <span class="badge ${req.priority === "must" ? "failed" : "tone-slate"}">${esc(req.priority || "should")}</span>
      </summary>
      <p>${esc(req.text || "")}</p>
      <p class="muted">参与者：${esc((req.actors || []).join("、") || "未指定")} ｜ 触发：${esc(req.trigger || "未指定")}</p>
      ${exceptions ? `<p class="muted">异常与边界：</p><ul>${exceptions}</ul>` : ""}
      <p class="muted">验收条件：</p><ul>${acceptance}</ul>
    </details>`;
  }).join("");
  const issues = baseline.issues || [];
  const issueRows = issues.slice(-12).map((row) => `<tr>
    <td class="mono">${esc(row.id)}</td><td>${esc(row.role || "")}</td>
    <td class="mono">${esc(row.requirement_id || "")}</td><td>${esc(row.field || "")}</td>
    <td>${esc(row.text || "")}</td><td>${esc(row.status || "")}</td>
  </tr>`).join("");
  const revisions = baseline.revisions || [];
  const revisionRows = revisions.slice(-12).map((row) => `<tr>
    <td class="mono">${esc(row.id)}</td><td class="mono">${esc(row.issue_id || "")}</td>
    <td>${esc(row.action || "")}</td><td class="mono">${esc(row.requirement_id || "")}</td>
    <td>${esc((row.changed_fields || []).join("、"))}</td>
    <td>${row.verified ? "已复核" : "待复核"}</td>
  </tr>`).join("");
  const reasons = (gate.reasons || []).map((item) => `<li>${esc(item)}</li>`).join("");
  const budget = baseline.budget || {};
  return `<div class="card" style="margin-bottom:16px">
    <h4>${icon("shield")}需求基线 ${esc(baseline.baseline_id || "BL-001")} v${esc(baseline.version || 1)}
      <span class="badge ${passed ? "passed" : baseline.status === "stopped" ? "failed" : "blocked"}">${esc(statusLabel)}</span>
      <span class="badge ${passed ? "passed" : "failed"}">${passed ? "门禁通过" : "门禁未通过"}</span>
    </h4>
    <p class="muted">产品目标：${esc(product.goal || baseline.idea || "")} ｜ 目标用户：${esc((product.target_users || []).join("、") || "未指定")}
      ｜ 场景：${esc((product.scenarios || []).join("、") || "未指定")} ｜ 预算：审查 ${esc(budget.review_rounds ?? 0)} · 修订 ${esc(budget.revision_calls ?? 0)} · 复核 ${esc(budget.verification_calls ?? 0)}</p>
    ${reasons ? `<p class="muted">未通过原因：</p><ul>${reasons}</ul>` : ""}
    ${reqRows}
    ${issues.length ? `<details style="margin-top:10px"><summary style="cursor:pointer">审查问题（${issues.length} 项）</summary>
      <div class="stage-table-scroll"><table class="grid"><thead><tr><th>问题</th><th>角色</th><th>需求</th><th>字段</th><th>说明</th><th>状态</th></tr></thead><tbody>${issueRows}</tbody></table></div>
    </details>` : ""}
    ${revisions.length ? `<details style="margin-top:8px"><summary style="cursor:pointer">修订与复核记录（${revisions.length} 条）</summary>
      <div class="stage-table-scroll"><table class="grid"><thead><tr><th>修订</th><th>问题</th><th>动作</th><th>需求</th><th>变更字段</th><th>复核</th></tr></thead><tbody>${revisionRows}</tbody></table></div>
    </details>` : ""}
  </div>`;
}

function pageDiscussion() {
  if (!fullReplay() && S.feedbackDiscussion?.runId === runIdOf()) {
    return `<div class="page" data-feedback-discussion>${feedbackDiscussionHtml(S.feedbackDiscussion)}</div>`;
  }
  const resumeBanner = reqResumeBanner();
  const previewWaitingBanner = changePreviewWaitingBanner();
  const pendingCard = pendingHumanCard();
  const answeredCard = answeredHumanCard();
  if (reqMissing()) {
    if (resumeBanner) {
      return `<div class="page">
        ${pageHero("六角色讨论", "当前停留在需求阶段断点，等待恢复继续执行", "")}
        ${resumeBanner}
        ${answeredCard}
      </div>`;
    }
    return stageEmpty("本次没有走需求分析", "从规格入口进入时，讨论、快照、草案、评审这四步不参与；用需求文本运行入口 1 才能看到六角色讨论。", runNewIdeaBtn() + runNewSpecBtn());
  }
  const res = getResult() || {};
  const disc = res.discussion;
  if (fullReplay() && !disc && res.idea) {
    return `<div class="page">${pageHero("需求输入", "收到原始需求")}
      ${stageDataCard("原始需求", `<p style="white-space:pre-wrap">${esc(res.idea)}</p>`)}
      ${(res.constraints || []).length
        ? stageDataCard("约束", `<ul>${res.constraints.map(text => `<li>${esc(text)}</li>`).join("")}</ul>`)
        : ""}</div>`;
  }
  const jobNow = viewJob();
  if (!fullReplay() && jobNow && jobNow.state === "error") {
    return stageJobError("六角色讨论", jobNow, answeredCard);
  }
  if (!fullReplay() && jobRunning() && disc?.feed_seq) {
    return stageLiveDiscussion(previewWaitingBanner + resumeBanner + pendingCard + answeredCard, res, changeRequestCard(runIdOf()));
  }
  if (!disc) {
    if (pendingCard) {
      return `<div class="page">
        ${pageHero("六角色讨论", "已暂停，等待人工处理", "")}
        ${resumeBanner}
        ${pendingCard}
        ${answeredCard}
      </div>`;
    }
    if (jobRunning()) return stageLiveDiscussion(answeredCard, null, changeRequestCard(runIdOf()));
    if (resumeBanner) {
      return `<div class="page">
        ${pageHero("六角色讨论", "当前停留在需求阶段断点，等待恢复继续执行", "")}
        ${resumeBanner}
        ${answeredCard}
      </div>`;
    }
    return stageEmpty("讨论数据没有被保存", "这次运行可能是在旧版本需求模块上跑的；重新跑一次入口 1 即可看到角色发言。", runNewIdeaBtn());
  }
  const data = discussionData();
  const baselineCard = baselineLoopCard(res.baseline || data.baseline || disc.baseline);
  const lp = liveProgressOf();
  const activeIds = new Set((lp && lp.active_roles) || []);
  const doneIds = new Set((lp && lp.done_roles) || []);
  const roles = (disc.roles || []).map((role, i) => {
    const active = activeIds.has(role.id);
    const done = doneIds.has(role.id) || Boolean(role.participated);
    const status = active ? "发言中" : done ? "已参与" : "未参与";
    const statusCls = active ? "role-live" : done ? "role-done" : "role-idle";
    const meta = ROLE_META[role.id] || { color: i };
    const idx = meta.color % AVATAR_COLORS.length;
    return `
    <div class="role-card${active ? " is-active" : ""}" ${inspectItem("role", role.id)}>
      <span class="avatar" style="background:${AVATAR_COLORS[idx]};color:${AVATAR_INK[idx]}">${esc((role.name || "?").slice(0, 1))}</span>
      <div class="role-main"><b>${esc(role.name || role.id)}</b><p title="${esc(role.focus || "")}">${esc(role.focus || "")}</p></div>
      <div class="role-meta"><span class="${statusCls}">${active ? "● " : ""}${status}</span><span>${esc(detailText(role.claims))} 主张 · ${esc(detailText(role.objections))} 异议</span></div>
    </div>`;
  }).join("");
  const synthCard = `
    <div class="role-card" ${inspectItem("role", "synthesizer")}>
      <span class="avatar" style="background:#EDE9FE;color:#6D28D9">${icon("layers")}</span>
      <div class="role-main"><b>综合者</b><p title="整合主张并产出候选方案">整合主张并产出候选方案</p></div>
      <div class="role-meta"><span class="role-done">方案与决策</span><span>${(data.options || []).length} 方案 · ${(data.decisions || []).length} 决策</span></div>
    </div>`;
  const steps = discussionStagesFor(disc, lp).map((row) => `<span class="step ${row.done ? "done" : ""}" ${inspectItem("substep", row.key === "review" ? "guard" : row.key)}>${row.done ? icon("check") : ""}${esc(row.label)}</span>`).join("");
  const claims = collapsibleCard(
    "discussion-claims",
    "主要主张（结构化明细）",
    data.claims,
    row => `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
      + `<span class="acc-meta">${esc(discussionRoleName(row.role, data))}</span>`
      + (row.evidence ? evidenceTypeBadge(row.evidence) : "")
      + `<span class="acc-preview">${esc(panClip(row.text || "", 58))}</span>`,
    row => `<div ${inspectItem("claim", row.id)}>${claimDetail(row, data, false)}</div>`,
    "无主张记录"
  );
  const objections = collapsibleCard(
    "discussion-objections",
    "异议与风险（结构化明细）",
    data.objections,
    row => {
      const out = row.response?.position || row.response?.outcome || row.outcome || row.status || "";
      return `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
        + severityBadge(row.severity)
        + `<span class="acc-meta">${esc(discussionRoleName(row.role, data))} → ${esc(detailText(row.target))}</span>`
        + `<span class="acc-preview">${esc(panClip(row.text || "", 54))}</span>`
        + (out ? `<span class="acc-tail">${enumBadge(out)}</span>` : "");
    },
    row => `<div ${inspectItem("objection", row.id)}>${objectionDetail(row, data, false)}</div>`
  );
  const optionsCard = data.options?.length ? collapsibleCard(
    "discussion-options",
    "候选方案（结构化明细）",
    data.options,
    row => `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
      + `<strong class="acc-title">${esc(detailText(row.name))}</strong>`
      + (row.cost_days != null ? `<span class="badge kind">${esc(row.cost_days)} 天</span>` : "")
      + `<span class="acc-preview">${esc(panClip(Array.isArray(row.scope) ? row.scope.join("；") : (row.scope || ""), 50))}</span>`,
    row => optionDetail(row)
  ) : "";
  const assumptions = data.board?.assumptions ?? disc.assumptions;
  const assumptionsCard = assumptions?.length ? collapsibleCard(
    "discussion-assumptions",
    "关键假设（结构化明细）",
    assumptions,
    row => `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
      + `<span class="acc-meta">${esc(discussionRoleName(row.role, data))}</span>`
      + `<span class="acc-preview">${esc(panClip(row.text || "", 62))}</span>`
      + (row.status ? `<span class="acc-tail">${enumBadge(row.status)}</span>` : ""),
    row => detailFields([
      ["编号", row.id],
      ["来源角色", discussionRoleName(row.role, data)],
      ...(row.status ? [["状态", htmlVal(enumBadge(row.status))]] : []),
      ["假设内容", quoteVal(row.text)],
      ["验证方式", row.verify_by || row.verification || row.validation],
    ])
  ) : "";
  const issues = data.board?.issues ?? disc.issues;
  const revisions = data.board?.revisions ?? disc.revisions;
  const issueMap = new Map((issues || []).filter((row) => row && row.id).map((row) => [row.id, row]));
  const reviews = data.board?.reviews ?? disc.reviews;
  const reviewsCard = reviews?.length ? collapsibleCard(
    "discussion-reviews",
    "角色审查（结构化明细）",
    reviews,
    row => `<span class="acc-meta">${esc(discussionRoleName(row.role, data))}</span>`
      + `<span class="mono acc-id">${esc(detailText(row.baseline_version != null ? `v${row.baseline_version}` : row.task_id))}</span>`
      + enumBadge(row.verdict)
      + `<span class="acc-preview">${esc(panClip((row.issue_ids || []).length ? (row.issue_ids || []).join("、") : "未提出问题", 56))}</span>`,
    row => detailFields([
      ["审查角色", discussionRoleName(row.role, data)],
      ["需求版本", row.baseline_version != null ? `v${row.baseline_version}` : ""],
      ["审查结论", htmlVal(enumBadge(row.verdict))],
      ["审查时间", row.reviewed_at],
      ["关联问题", (row.issue_ids || []).join("、")],
    ]) + (row.issue_ids || []).map((id) => {
      const issue = issueMap.get(id);
      return issue ? `<div class="disc-sub"><b>${esc(issue.id)} · ${esc(issue.text || "")}</b>${issue.consequence ? `<div style="margin-top:3px;white-space:pre-wrap">后果：${esc(issue.consequence)}${issue.suggestion ? `；建议：${esc(issue.suggestion)}` : ""}</div>` : ""}</div>` : "";
    }).join("")
  ) : "";
  const issuesCard = collapsibleCard(
    "discussion-issues",
    "审查问题（结构化明细）",
    issues,
    row => `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
      + severityBadge(row.severity)
      + `<span class="acc-meta">${esc(discussionRoleName(row.role, data))}${row.requirement_id ? ` · ${esc(row.requirement_id)}${row.field ? "." + esc(row.field) : ""}` : ""}</span>`
      + `<span class="acc-preview">${esc(panClip(row.text || "", 54))}</span>`
      + (row.status ? `<span class="acc-tail">${enumBadge(row.status)}</span>` : ""),
    row => `<div class="disc-sub"><b>问题</b> · ${esc(row.text || "")}</div>`
      + discussionIssueSubs(row, revisions?.find?.((item) => item.id === row.revision_id))
  );
  const revisionsCard = collapsibleCard(
    "discussion-revisions",
    "修订记录（结构化明细）",
    revisions,
    row => `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
      + `<span class="acc-meta">${esc(detailText(row.issue_id))} → ${esc(detailText(row.requirement_id))}</span>`
      + `<span class="acc-preview">${esc(panClip((row.changed_fields || []).join("、") || row.action || "更新", 54))}</span>`,
    row => discussionRevisionSubs(row)
  );
  return `<div class="page">
    ${pageHero("六角色讨论", `第 ${detailText(disc.round)} 轮 · ${disc.stage ? (DISC_STAGE_LABELS[disc.stage] || disc.stage) : "讨论记录"}`, `<div class="steps">${steps}</div>${discussionTimelineButton(data, disc, res)}`)}
    ${previewWaitingBanner}
    ${resumeBanner}
    ${baselineCard}
    ${pendingCard}
    ${answeredCard}
    ${changeRequestCard(runIdOf())}
    ${discussionLivePanel(disc, data, res)}
    <div class="stage-layout">
      <div class="stage-main">
        ${discussionFeedCard(data, disc, res)}
        <details class="card" style="padding:0">
          <summary style="cursor:pointer;padding:16px 20px;font-weight:650;font-size:14px;display:flex;align-items:center;gap:8px">${icon("list")}结构化明细（主张 / 异议 / 方案 / 立场矩阵 / 假设 / 审查 / 问题 / 修订）</summary>
          <div style="padding:0 20px 20px;display:grid;gap:16px">
            ${claims}
            ${objections}
            ${optionsCard}
            ${stanceMatrixBlock()}
            ${assumptionsCard}
            ${reviewsCard}
            ${issuesCard}
            ${revisionsCard}
          </div>
        </details>
      </div>
      <aside class="stage-side">
        ${discussionStatStrip(disc, data)}
        <div class="role-grid">${roles}${synthCard}</div>
      </aside>
    </div>
  </div>`;
}

function runIdOf() {
  return (viewJobResult() && viewJobResult().run_id) || (viewRunDetail() && viewRunDetail().id) || "";
}
function specMatchesLive(spec, live) {
  return Boolean(spec && live && spec.spec_id === live.spec_id
    && Number(spec.version) === Number(live.version)
    && (!live.hash || spec.hash === live.hash));
}

async function ensureLiveSpec(live) {
  if (!live || !live.spec_id) return;
  const key = `${live.spec_id}|${live.version ?? ""}|${live.hash || ""}`;
  if (S.liveSpecKey === key && specMatchesLive(S.liveSpec, live)) return;
  if (S.liveSpecLoading === key || S.liveSpecMissingKey === key) return;
  S.liveSpecLoading = key;
  try {
    const body = await getJson("/api/file?path=" + encodeURIComponent("spec.json"));
    const parsed = JSON.parse(body && body.content ? body.content : "null");
    if (specMatchesLive(parsed, live)) {
      S.liveSpec = parsed;
      S.liveSpecKey = key;
      S.liveSpecMissingKey = "";
    }
  } catch { S.liveSpecMissingKey = key; /* 保持进度摘要兜底，不阻塞页面 */ }
  finally {
    if (S.liveSpecLoading === key) S.liveSpecLoading = "";
    if (S.liveSpecKey === key) render();
  }
}

function currentSpecOf() {
  const rdSpec = viewRunDetail() && viewRunDetail().spec;
  const jrSpec = viewJobResult() && viewJobResult().spec;
  if (rdSpec && jrSpec) {
    return Number(rdSpec.version || 0) >= Number(jrSpec.version || 0) ? rdSpec : jrSpec;
  }
  if (rdSpec || jrSpec) return rdSpec || jrSpec;
  const live = S.mode === "live" ? (viewState() || {}).spec : null;
  if (live) return specMatchesLive(S.liveSpec, live) ? S.liveSpec : live;
  return null;
}
function escalationOf() {
  const spec = currentSpecOf();
  if (spec && spec.escalation) return spec.escalation;
  if (viewRunDetail() && viewRunDetail().spec && viewRunDetail().spec.escalation) return viewRunDetail().spec.escalation;
  if (!viewRunDetail()?.spec && viewJobResult()?.question?.status !== "answered") return viewJobResult()?.question || null;
  return null;
}
const SPEC_HUMAN_GATE = "硬门 1 · 规格人工核对确认";

function specHumanGate() {
  const p = viewState() || {};
  const spec = currentSpecOf();
  const audit = (currentAudits().slice(-1)[0] || [])[1] || viewRunDetail()?.audit || null;
  if (fullReplay() && viewRunDetail()?.human_confirmed) {
    return {state: "done", ready: false, submitted: false, canSubmit: false, audit, text: "规格已人工确认"};
  }
  const liveTrack = handoffTrack && handoffTrackCurrent(handoffTrack) ? handoffTrack : null;
  const handoffSubmitted = Boolean(liveTrack && ["start", "ready"].includes(liveTrack.stage));
  const planFailed = planFailureInfo().failed;
  const specConfirmed = Boolean(
    spec?.status === "confirmed"
    || p.spec?.status === "confirmed"
    || viewRunDetail()?.human_confirmed
    || handoffSubmitted
    || (p.spec && (p.total || p.plan_id))
  );
  if (specConfirmed) {
    const submitted = Boolean(handoffSubmitted || (p.spec && (p.total || p.plan_id))) && !planFailed;
    const auditBlocked = Boolean(audit && (audit.passed === false || audit.counts?.blocking > 0));
    const canSubmit = Boolean(!submitted && !planFailed && runIdOf() && !auditBlocked && (!viewJob() || viewJob().state === "done"));
    return {
      state: "done",
      ready: false,
      submitted,
      canSubmit,
      planFailed,
      audit,
      text: planFailed ? "规格已确认 · 计划生成失败" : (submitted ? "已确认并提交" : (canSubmit ? "规格已确认，尚未提交编排器" : "规格已确认")),
    };
  }
  if (!spec || !runIdOf() || (viewJob() && viewJob().state !== "done")) return {state: "pending", ready: false, submitted: false, canSubmit: false, audit, text: "待审查"};
  if (audit?.passed === true)
    return {state: "waiting", ready: true, submitted: false, canSubmit: false, audit, text: "自审查已通过，等待人工核对后提交"};
  if (audit?.counts?.blocking > 0 || audit?.passed === false)
    return {state: "failed", ready: false, submitted: false, canSubmit: false, audit, text: "自审查仍有阻断，请先修订需求"};
  if (escalationOf()) return {state: "waiting", ready: false, submitted: false, canSubmit: false, audit, text: "请先处理冲突或修订需求"};
  return {state: "pending", ready: false, submitted: false, canSubmit: false, audit, text: "等待自审查"};
}

function specHandoffButton() {
  return '<button class="btn primary small" data-confirm-spec-handoff>确认规格并提交编排器</button>';
}

function specSubmitOnlyButton() {
  return '<button class="btn primary small" data-submit-confirmed-spec>提交编排器 · 生成任务计划</button>';
}

function specGateBanner(withButton = false, opts = {}) {
  const gate = specHumanGate();
  if (gate.state === "done") {
    const failure = planFailureInfo();
    const planFailed = failure.failed;
    const showSubmit = !planFailed && S.mode === "live" && gate.canSubmit && withButton;
    const showRecover = planFailed && S.mode === "live";
    if (!opts.showConfirmed && !showSubmit && !showRecover) return "";
    const spec = currentSpecOf() || (viewState() || {}).spec || {};
    const runId = (viewJobResult() && viewJobResult().run_id) || (viewRunDetail() && viewRunDetail().id) || "";
    const sig = typeof signatureOf === "function" ? signatureOf(runId) : null;
    const signer = sig?.signer || spec.confirmed_by || "";
    const ver = sig?.version ?? spec.version;
    const at = sig?.at || spec.confirmed_at || "";
    const meta = [
      signer ? `确认人：${signer}` : "",
      ver != null ? `v${ver}` : "",
      at ? String(at).slice(0, 19).replace("T", " ") : "",
    ].filter(Boolean).join(" · ");
    const statusTail = planFailed ? "规格已确认 · 计划生成失败"
      : (gate.submitted ? "已确认并提交" : (gate.canSubmit ? "尚未提交编排器" : gate.text));
    const metaText = meta ? `${meta} · ${statusTail}` : statusTail;
    return `<div class="gate-banner confirmed" data-spec-confirmed="1">${icon(planFailed ? "alert" : "check")}<span><b>✓ ${SPEC_HUMAN_GATE} · 已确认</b> · ${esc(metaText)}${planFailed ? ` · 失败原因：${esc(failure.error || "计划生成失败")}` : ""}</span>${showSubmit ? specSubmitOnlyButton() : ""}${showRecover ? '<button class="btn primary small" type="button" data-recover-plan="1">从计划生成恢复</button>' : ""}</div>`;
  }
  if (S.mode !== "live" || !["waiting", "failed"].includes(gate.state)) return "";
  return `<div class="gate-banner">${icon("alert")}<span><b>${SPEC_HUMAN_GATE}</b> · ${gate.text}</span>
    ${gate.ready && withButton ? specHandoffButton() : ""}</div>`;
}

function stageWaitingGate() {
  const p = viewState();
  if (p.waiting_on) return p.waiting_on;
  if (p.baseline_approval && p.baseline_approval.required) {
    return {
      gate_type: "baseline_approval",
      object_id: p.iteration_id || p.baseline_approval.iteration_id || "baseline",
      reason: p.baseline_approval.reason || "",
      detail: p.baseline_approval.detail || "",
    };
  }
  if (p.status === "delivery_pending")
    return {gate_type: "delivery_confirm", object_id: p.delivery?.delivery_id};
  return null;
}

function humanGateTitle(gateType) {
  return {
    plan_approval: "硬门 2 · 执行前审批",
    delivery_confirm: "硬门 3 · 交付确认",
    baseline_approval: "测试基线升版审批",
  }[gateType]
    || GATE_LABEL[gateType] || gateType;
}

function specRefOf() {
  const spec = currentSpecOf() || {};
  return { spec_id: spec.spec_id || spec.id || "", version: spec.version, hash: spec.hash || "" };
}
async function previewDiscussionAnswers(button) {
  const runId = runIdOf();
  if (!runId || S.mode === "replay" || button.disabled) return;
  const generation = workspaceGeneration;
  button.disabled = true;
  try {
    const preview = await postJson("/api/spec/reconcile", { run_id: runId, action: "preview" });
    if (generation !== workspaceGeneration || S.mode === "replay") return;
    const section = (title, rows, format) => `<section><h4>${title}（${rows.length}）</h4>
      ${rows.length ? `<ul>${rows.map(row => `<li>${format(row)}</li>`).join("")}</ul>`
        : '<p class="muted">无</p>'}</section>`;
    const covered = row => `<strong>${esc(row.id)}</strong> ${esc(row.text)}
      <span class="muted">（答复 ${esc(row.answer_ids.join("、"))}）</span>`;
    const closedTexts = new Set(preview.closed_discussion.map(row => row.text));
    const issue = row => `<strong>${esc(row.label)}</strong> ${esc(row.message)}`;
    openModal({
      title: "应用已有答复并重新审查",
      hint: preview.can_apply ? `确认后将为规格 v${preview.version} 生成新版本并重新审查。`
        : "本次没有可应用的已确认答复或可解除的审查阻断。",
      content: section("将关闭的讨论项", preview.closed_discussion, covered)
        + section("将失效的默认约束", preview.superseded_constraints, covered)
        + section("其他将解除的审查阻断", preview.cleared_audit.filter(row => !closedTexts.has(row.message)), issue)
        + section("仍需处理的审查阻断", preview.remaining_blockers, issue),
      confirmLabel: "应用并重新审查",
      needReason: false,
      onOk: preview.can_apply ? async () => {
        const result = await postJson("/api/spec/reconcile", {
          run_id: runId, action: "apply", actor: "human:web",
          expected_version: preview.version, expected_hash: preview.hash,
          expected_preview: preview.preview_hash,
        });
        const remaining = result.audit.counts.blocking;
        toast(remaining ? `审查已更新，仍有 ${remaining} 项阻断` : "答复已应用，规格审查通过",
          remaining ? "warn" : "ok");
        await loadJob(true);
      } : null,
    });
  } catch (error) {
    toast(errorMessage(error), "error");
  } finally {
    button.disabled = false;
  }
}

async function editSnapshotItem(itemId) {
  if (S.mode === "replay") return;
  const res = getResult() || {};
  const item = ((res.snapshot || {}).items || []).find((row) => row.id === itemId);
  if (!item) return;
  const runId = runIdOf();
  if (!runId) { toast("当前没有可编辑的运行", "error"); return; }
  openModal({
    title: `编辑 ${itemId}`,
    hint: "修改需求或约束原文会触发规格升版与重新审查，旧版本保留。",
    needReason: false,
    textLabel: "文本",
    textValue: item.text || "",
    requireText: true,
    onOk: async (reason, text) => {
      await loadJob(true);
      const ref = specRefOf();
      const result = await patchJson("/api/spec/item", {
        run_id: runId, item_id: itemId, text,
        expected_version: ref.version, expected_hash: ref.hash,
        actor: "human:web",
      });
      const blocking = result && result.audit && result.audit.counts
        ? result.audit.counts.blocking : null;
      toast(blocking == null ? `已更新 ${itemId}` : `已更新 ${itemId}，审查阻断 ${blocking} 项`,
        blocking ? "warn" : "ok");
      await loadJob(true);
    },
  });
}
async function answerEscalation(option) {
  if (S.mode === "replay") return;
  const question = escalationOf();
  if (!question) { toast("当前没有待回答的问题", "error"); return; }
  if (question.type && question.type !== "SCHEDULE_CONFLICT") {
    const affected = question.affected?.requirements || [];
    if (affected[0]) { await editSnapshotItem(affected[0]); return; }
    toast("该问题需要先修改需求，请用「自定义修订需求」", "error");
    return;
  }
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

/* 讨论停在人工这一步时，把待处理项摆到页面上：阻断项不答无法继续，待澄清项可答可不答。
   两类都走同一个答复入口，差别只在 blocking 标记与是否允许跳过。 */
function pendingHumanItems() {
  const items = viewJob() && viewJob().pending_questions;
  if (!Array.isArray(items) || !items.length) return [];
  return items.filter((row) => row && row.id);
}

function answeredHumanCard() {
  const rows = viewJob() && Array.isArray(viewJob().answered_questions) ? viewJob().answered_questions : [];
  if (!rows.length) return "";
  return `<div class="card">
    <h4>${icon("check")}已提交的答复<span class="count">${rows.length} 条</span></h4>
    <ul class="claim-list">${rows.map((row) => `<li><span class="mono">${esc(row.question_id || "")}</span>
      <span>${esc(row.answer || "")}</span>
      <span class="muted">${esc(row.actor || "")} · ${esc(row.created_at || "")}</span></li>`).join("")}</ul>
  </div>`;
}

function pendingHumanCard() {
  const items = pendingHumanItems();
  if (!items.length) return "";
  const blockingItems = items.filter((row) => row.blocking);
  const optionalItems = items.filter((row) => !row.blocking);
  const rowOf = (row) => {
    const tag = row.blocking
      ? '<span class="badge blocking">阻断 · 必须答复</span>'
      : '<span class="badge optional">待澄清 · 可跳过</span>';
    const hint = row.kind === "objection"
      ? (row.consequence || "该异议不解除，讨论无法收敛")
      : "";
    const options = Array.isArray(row.options) ? row.options : [];
    const optionButtons = (S.mode === "replay" ? [] : options).map((option) => `<button class="btn ghost small"
      data-pending-option="${esc(option.key)}" data-pending-id="${esc(row.id)}"
      data-pending-text="${esc(option.text)}">${esc(option.key)} · ${esc(option.text)}</button>`).join("");
    return `<li class="pending-item${row.blocking ? " is-blocking" : ""}">
      <div class="pending-head"><span class="mono">${esc(row.id)}</span>${tag}<span class="pending-src">${esc(row.source || "")}</span></div>
      <p class="pending-text">${esc(row.text || "")}</p>
      ${row.why_human ? `<p class="pending-hint">需要你确认的原因：${esc(row.why_human)}</p>` : ""}
      ${row.impact ? `<p class="pending-hint">影响：${esc(row.impact)}</p>` : ""}
      ${row.answer_hint ? `<p class="pending-hint">答复方式：${esc(row.answer_hint)}</p>` : ""}
      ${row.recommendation ? `<p class="pending-hint">讨论建议：${esc(row.recommendation)}</p>` : ""}
      ${hint ? `<p class="pending-hint">${esc(hint)}</p>` : ""}
      ${optionButtons ? `<div class="row-actions pending-options">${optionButtons}</div>` : ""}
      ${S.mode === "live" && row.recommendation ? `<button class="btn ghost small" data-pending-option=""
        data-pending-id="${esc(row.id)}" data-pending-text="${esc(row.recommendation)}">采用讨论建议</button>` : ""}
      ${row.original ? `<details class="pending-original"><summary>查看原始异议</summary><p>${esc(row.original)}</p></details>` : ""}
      ${S.mode === "live" ? `<button class="btn small" data-answer-pending="${esc(row.id)}">${row.kind === "objection" ? "自定义裁决" : "自定义答复"}</button>` : ""}
    </li>`;
  };
  const blockingRows = blockingItems.map(rowOf).join("") || '<p class="muted">当前没有阻断项。</p>';
  const optionalRows = optionalItems.map(rowOf).join("");
  const canContinue = S.mode === "live" && !blockingItems.length && S.job?.can_continue;
  const skipButton = S.mode === "live" && optionalItems.length
    ? `<button class="btn ghost small" data-skip-optional>一键跳过 ${optionalItems.length} 项非阻断</button>`
    : "";
  const continueButton = canContinue
    ? '<button class="btn primary small" data-continue-discussion>继续讨论（跳过未答可选项）</button>'
    : "";
  return `<div class="card pending-card">
    <h4>${icon("alert")}等待人工处理<span class="count">${items.length} 项 · 阻断 ${blockingItems.length} 项${
      optionalItems.length ? ` · 可选 ${optionalItems.length} 项` : ""}</span></h4>
    <p class="muted">阻断项必须答复；非阻断项默认折叠，可一键跳过，稍后仍可在需求侧补答。</p>
    ${blockingRows}
    ${optionalItems.length ? `<details class="pending-optional" data-pending-optional>
      <summary>展开 ${optionalItems.length} 项非阻断待答（默认折叠）</summary>
      <ul class="pending-list">${optionalRows}</ul></details>` : ""}
    ${skipButton || continueButton ? `<div class="row-actions">${skipButton}${continueButton}</div>` : ""}
  </div>`;
}


function markAnswerLocally(questionId, answer) {
  if (!S.job) return;
  const remaining = (S.job.pending_questions || []).filter((row) => row && row.id && row.id !== questionId);
  const existing = S.job.answered_questions || [];
  const already = existing.some((row) => row && row.question_id === questionId && row.answer === answer);
  const record = {
    question_id: questionId, answer,
    actor: "human:web", created_at: new Date().toISOString(),
    state_version: S.job.state_version,
  };
  S.job = {
    ...S.job,
    pending_questions: remaining,
    answered_questions: already ? existing : [...existing, record],
    ...(remaining.length === 0 && ["awaiting_human", "waiting_answers"].includes(S.job.state)
      ? { state: "running" } : {}),
  };
  render();
}

function applyAnswerResult(res, questionId, answer) {
  if (res && res.job) {
    const nextJob = { ...S.job, ...res.job };
    const remaining = Array.isArray(nextJob.pending_questions)
      ? nextJob.pending_questions.filter((row) => row && row.id) : [];
    if (remaining.length === 0 && ["awaiting_human", "waiting_answers"].includes(nextJob.state)) {
      nextJob.state = "running";
    }
    S.job = nextJob;
    render();
    return true;
  }
  markAnswerLocally(questionId, answer);
  return false;
}

async function answerPendingOption(itemId, option, optionText) {
  if (S.mode === "replay") return;
  const item = pendingHumanItems().find((row) => row.id === itemId);
  if (!item || !S.job) return;
  markAnswerLocally(itemId, optionText);
  try {
    const res = await postJson("/api/job/answer", {
      job_id: S.job.id, question_id: itemId, option, answer: optionText,
      expected_state_version: S.job.state_version, actor: "human:web",
    });
    toast(`已选择 ${itemId}：${optionText}`, "ok");
    applyAnswerResult(res, itemId, optionText);
  } catch (error) {
    const rawCode = error.code || (error.body && error.body.error);
    const code = typeof rawCode === "string"
      ? rawCode
      : (rawCode && typeof rawCode === "object" && typeof rawCode.code === "string" ? rawCode.code : "");
    if (code === "QUESTION_ALREADY_ANSWERED" || code === "STALE_STATE" || code === "STALE_QUESTION") {
      toast("状态已变化，已刷新列表", "warn");
      await loadJob(true);
      return;
    }
    toast(errorMessage(error), "error");
    await loadJob(true);
  }
}

async function answerPendingItem(itemId) {
  if (S.mode === "replay") return;
  const item = pendingHumanItems().find((row) => row.id === itemId);
  if (!item) { toast("该问题已不在待处理列表", "error"); await loadJob(true); return; }
  openModal({
    title: `${item.kind === "objection" ? "裁决" : "答复"} ${item.id}`,
    hint: item.text || "",
    needReason: false,
    textLabel: item.kind === "objection" ? "裁决意见（关闭该异议）" : "答复内容",
    textValue: "",
    requireText: true,
    onOk: async (reason, text) => {
      markAnswerLocally(item.id, text);
      try {
        const res = await postJson("/api/job/answer", {
          job_id: S.job.id, question_id: item.id, answer: text,
          expected_state_version: S.job.state_version, actor: "human:web",
        });
        applyAnswerResult(res, item.id, text);
      } catch (error) {
        const code = errorCode(error);
        if (code === "QUESTION_ALREADY_ANSWERED" || code === "STALE_STATE" || code === "STALE_QUESTION") {
          toast("状态已变化，已刷新列表", "warn");
          await loadJob(true);
          return;
        }
        throw new Error(errorMessage(error));
      }
      toast(`已提交 ${item.id}`, "ok");
    },
  });
}
async function continueDiscussion() {
  if (S.mode === "replay") return;
  if (!S.job) return;
  try {
    const res = await postJson("/api/job/answer", {
      job_id: S.job.id, action: "continue",
      expected_state_version: S.job.state_version, actor: "human:web",
    });
    if (res && res.job) {
      const nextJob = { ...S.job, ...res.job };
      const remaining = Array.isArray(nextJob.pending_questions)
        ? nextJob.pending_questions.filter((row) => row && row.id) : [];
      if (remaining.length === 0 && ["awaiting_human", "waiting_answers"].includes(nextJob.state)) {
        nextJob.state = "running";
      }
      S.job = nextJob;
    } else if (["awaiting_human", "waiting_answers"].includes(S.job.state)) {
      S.job = { ...S.job, pending_questions: [], state: "running" };
    }
    render();
  } catch (error) {
    const rawCode = error.code || (error.body && error.body.error);
    const code = typeof rawCode === "string"
      ? rawCode
      : (rawCode && typeof rawCode === "object" && typeof rawCode.code === "string" ? rawCode.code : "");
    if (code === "BLOCKING_UNANSWERED") {
      toast("还有阻断项没有答复，无法继续", "error");
      await loadJob(true);
      return;
    }
    toast(errorMessage(error), "error");
    await loadJob(true);
    return;
  }
  toast("已继续讨论", "ok");
  await loadJob(true);
}

function artifactDocState(kind, runId) {
  if (!runId || fullReplay()) return { state: "unavailable" };
  if (!S.docs) S.docs = {};
  const key = `${kind}:${runId}`;
  if (S.docs[key]) return S.docs[key];
  const record = { state: "loading" };
  S.docs[key] = record;
  fetch(`/api/download?run_id=${encodeURIComponent(runId)}&artifact=${encodeURIComponent(kind)}`)
    .then(async (response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const text = await response.text();
      record.state = "ready";
      record.text = text;
    })
    .catch((error) => {
      record.state = "error";
      record.error = error.message || "读取失败";
    })
    .finally(() => { if (S.mode === "live") render(true); });
  return record;
}

function renderMarkdownLite(markdown) {
  const source = String(markdown || "").replace(/\r\n?/g, "\n");
  const codeBlocks = [];
  const shielded = source.replace(/```[^\n]*\n?([\s\S]*?)```/g, (_, code) => {
    codeBlocks.push(code.replace(/\n$/, ""));
    return `\u0000CODEBLOCK${codeBlocks.length - 1}\u0000`;
  });
  const inline = (text) => esc(text)
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
  const lines = shielded.split("\n");
  const out = [];
  let listType = null;
  let paragraph = [];
  const flushParagraph = () => {
    if (paragraph.length) { out.push(`<p>${inline(paragraph.join(" "))}</p>`); paragraph = []; }
  };
  const closeList = () => { if (listType) { out.push(`</${listType}>`); listType = null; } };
  const flushAll = () => { flushParagraph(); closeList(); };
  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];
    const line = raw.trim();
    const codeMatch = line.match(/^\u0000CODEBLOCK(\d+)\u0000$/);
    if (codeMatch) {
      flushAll();
      out.push(`<pre><code>${esc(codeBlocks[Number(codeMatch[1])] || "")}</code></pre>`);
      continue;
    }
    if (!line) { flushAll(); continue; }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flushAll();
      const level = Math.min(4, Math.max(2, heading[1].length));
      out.push(`<h${level}>${inline(heading[2].replace(/\s+#+\s*$/, ""))}</h${level}>`);
      continue;
    }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) { flushAll(); out.push("<hr/>"); continue; }
    const quote = line.match(/^>\s?(.*)$/);
    if (quote) { flushAll(); out.push(`<blockquote>${inline(quote[1])}</blockquote>`); continue; }
    // Markdown table: header | separator | rows
    if (line.startsWith("|") && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])) {
      flushAll();
      const parseRow = (row) => row.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => inline(cell.trim()));
      const headers = parseRow(line);
      const rows = [];
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        rows.push(parseRow(lines[i]));
        i += 1;
      }
      i -= 1;
      out.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    const unordered = line.match(/^[-*+]\s+(.*)$/);
    const ordered = line.match(/^\d+[.)]\s+(.*)$/);
    if (unordered || ordered) {
      flushParagraph();
      const wanted = unordered ? "ul" : "ol";
      if (listType !== wanted) { closeList(); out.push(`<${wanted}>`); listType = wanted; }
      out.push(`<li>${inline((unordered || ordered)[1])}</li>`);
      continue;
    }
    closeList();
    paragraph.push(line);
  }
  flushAll();
  return out.join("\n");
}

function snapshotDocReader(runId, res, files) {
  const previewMarkdown = String(res.prd_preview_markdown || res.prd_preview?.markdown || "");
  const hasOfficialPrd = Boolean(files.prd) || Boolean(res.prd_markdown || res.prd);
  const hasPrd = hasOfficialPrd || Boolean(previewMarkdown);
  const hasProposal = Boolean(files.proposal) || Boolean(res.proposal_markdown || res.proposal);
  const prdState = hasOfficialPrd ? artifactDocState("prd", runId)
    : (previewMarkdown ? { state: "ready", text: previewMarkdown } : null);
  const proposalState = hasProposal ? artifactDocState("proposal", runId) : null;
  const pane = (state, emptyTitle, emptyText, downloadUrl) => {
    if (!state) return `<div class="doc-empty">${icon("prd")}<b>${esc(emptyTitle)}</b><p>${esc(emptyText)}</p></div>`;
    if (state.state === "loading") return `<div class="doc-loading"><span class="typing-dots"><i></i><i></i><i></i></span>正在加载文档…</div>`;
    if (state.state === "error") return `<div class="doc-empty">${icon("alert")}<b>文档读取失败</b><p>${esc(state.error || "请重试")}</p><a class="btn ghost small" href="${downloadUrl}" download>直接下载文件</a></div>`;
    return `<article class="md-doc">${renderMarkdownLite(state.text)}</article>`;
  };
  const prdUrl = `/api/download?run_id=${encodeURIComponent(runId)}&artifact=prd`;
  const proposalUrl = `/api/download?run_id=${encodeURIComponent(runId)}&artifact=proposal`;
  return `<section class="card doc-reader-card" data-doc-reader>
    <header class="doc-reader-head">
      <div><h4>${icon("prd")}需求文档<span class="count">${hasOfficialPrd ? "PRD 是需求快照页的核心产物" : (previewMarkdown ? "PRD 草案 · 待确认" : "PRD 是需求快照页的核心产物")}</span></h4>
        <p class="muted">${hasOfficialPrd ? "与需求快照同源生成，签核前请直接核对正文；切换页签查看讨论纪要。" : (previewMarkdown ? "确认前可先核对 PRD 草案正文；确认快照后生成正式 PRD 并继续方案与规格。" : "与需求快照同源生成，签核前请直接核对正文；切换页签查看讨论纪要。")}</p></div>
      <div class="doc-reader-tools">
        <div class="doc-tabs" role="tablist" aria-label="需求文档">
          <button type="button" class="doc-tab on" role="tab" data-doc-tab="prd" aria-selected="true">${hasOfficialPrd ? "正式需求 PRD" : "需求 PRD 草案"}</button>
          <button type="button" class="doc-tab" role="tab" data-doc-tab="proposal" aria-selected="false">讨论纪要</button>
        </div>
        ${hasOfficialPrd ? `<a class="btn ghost small" href="${prdUrl}" download>${icon("download")}下载 PRD</a>` : ""}
        ${hasProposal ? `<a class="btn ghost small" href="${proposalUrl}" download>${icon("download")}下载纪要</a>` : ""}
      </div>
    </header>
    <div class="doc-panes">
      <div class="doc-pane" data-doc-pane="prd">${pane(prdState, "PRD 尚未生成", "确认并生成规格后，PRD 会自动显示在这里。", prdUrl)}</div>
      <div class="doc-pane" data-doc-pane="proposal" hidden>${pane(proposalState, "讨论纪要尚未生成", "完成六角色讨论后会自动生成 proposal.md。", proposalUrl)}</div>
    </div>
  </section>`;
}

function demandPackItems(runId) {
  const files = mergedRunFiles();
  const snapshot = (viewJobResult() || {}).snapshot || (viewRunDetail() || {}).snapshot;
  if (!runId || fullReplay()) return [];
  return [
    { key: "proposal", available: Boolean(files.proposal), label: "讨论纪要 proposal.md", hint: "记录讨论结论和分歧",
      url: `/api/download?run_id=${encodeURIComponent(runId)}&artifact=proposal` },
    { key: "prd", available: Boolean(files.prd), label: "正式需求 PRD", hint: "从已签核的需求快照生成",
      url: `/api/download?run_id=${encodeURIComponent(runId)}&artifact=prd` },
    { key: "snapshot", available: Boolean(snapshot?.id || snapshot?.snapshot_id), label: "需求快照 JSON", hint: "条目级快照，用于对照修改",
      url: `/api/download?run_id=${encodeURIComponent(runId)}&artifact=snapshot` },
  ];
}

const feedbackLists = new Map();
const FEEDBACK_ENDPOINT = "/api/req/suggestions";
const FEEDBACK_STAGES = {
  clarification: "澄清", divergence: "角色主张", discussion: "讨论结果", baseline: "需求基线",
  snapshot: "需求快照", features: "功能清单", drafts: "方案草案", review: "草案评审",
  spec: "设计规格", audit: "规格门禁", done: "修复完成",
};
const FEEDBACK_STATUS = { analyzed: "等待确认", running: "修复中", passed: "门禁通过",
  blocked: "门禁未通过", failed: "修复失败", interrupted: "修复中断" };
const CHANGE_REQUEST_STATUS = {
  received: "已收到", generating_preview: "生成预览中", pending_confirmation: "待确认",
  candidate_pending_review: "候选待复核", applied: "已落实", needs_supplement: "需补充",
  blocked: "处理受阻", withdrawn: "已撤回", not_adopted: "不采纳", superseded: "已替代",
  pending: "待处理", processing: "生成预览中", needs_clarification: "需补充",
  rejected: "处理受阻", failed: "处理受阻",
};
const CHANGE_REQUEST_CATEGORIES = {
  change: "明确要求 / 变更", issue: "指出错误或遗漏", suggestion: "普通建议",
};
const CHANGE_CANDIDATE_STATUS = {
  generating: "生成预览中", preview_ready: "预览待确认", format_invalid: "格式无效",
  validation_failed: "校验失败", pending_verification: "候选待复核", passed: "通过",
  not_adopted: "不采纳", coordinator_refused: "协调者未采纳", conflict_review: "冲突复核",
};
const CHANGE_FAILURE_STAGE = {
  preview_generation: "生成预览", preview_confirmation: "确认预览",
  preview_stale: "预览过期", candidate_generation: "候选生成",
  candidate_format: "格式检查", candidate_validation: "候选校验",
  conflict_review: "冲突复核", model_call: "模型调用",
  budget_exhausted: "预算耗尽", verification: "独立复核",
};
const ACTIVE_HUMAN_STATUS = new Set([
  "received", "generating_preview", "pending_confirmation", "candidate_pending_review",
  "needs_supplement", "blocked", "pending", "processing", "needs_clarification",
]);

function changePreviewValue(value) {
  if (value == null || value === "") return "（空）";
  if (Array.isArray(value)) return value.map(changePreviewValue).join("；");
  if (typeof value === "object") return discussionValueText(value);
  return String(value);
}

function changePreviewHtml(row, runId) {
  const preview = row.preview && typeof row.preview === "object" ? row.preview : null;
  if (!preview) return "";
  const confirmation = row.confirmation && typeof row.confirmation === "object"
    ? row.confirmation : {};
  const replaced = (preview.replaced || []).slice(0, 8);
  const related = preview.related_changes && typeof preview.related_changes === "object"
    ? preview.related_changes : {};
  const defaults = Array.isArray(preview.ai_defaults) ? preview.ai_defaults : [];
  const questions = Array.isArray(preview.user_questions) ? preview.user_questions : [];
  const acceptance = Array.isArray(related.acceptance) ? related.acceptance : [];
  const replacedHtml = replaced.map((item) =>
    `<li><b>${esc(item.ref || "")}</b>：${esc(panClip(changePreviewValue(item.before), 70))} → ${esc(panClip(changePreviewValue(item.after), 70))}</li>`).join("");
  const relatedHtml = [
    (related.requirements || []).length ? `<p>需求 · ${esc(related.requirements.join("、"))}</p>` : "",
    (related.decisions || []).length ? `<p>决定 · ${esc(related.decisions.join("、"))}</p>` : "",
    (related.assumptions || []).length ? `<p>假设 · ${esc(related.assumptions.join("、"))}</p>` : "",
    (related.decision_table || []).length ? `<p>决策表 · ${esc(related.decision_table.join("、"))}</p>` : "",
    acceptance.length ? `<p>验收影响 · ${esc(acceptance.map((item) =>
      `${item.requirement_id}（修改 ${item.updated?.length || 0}、新增 ${item.added?.length || 0}、删除 ${item.removed?.length || 0}）`).join("；"))}</p>` : "",
  ].filter(Boolean).join("");
  const defaultsHtml = defaults.length
    ? `<ul>${defaults.map((item) => `<li>${esc(panClip(item.detail || item.choice || item.reason || changePreviewValue(item), 140))}</li>`).join("")}</ul>`
    : '<p class="muted">没有额外AI默认方案。</p>';
  const questionsHtml = questions.length
    ? `<ul>${questions.map((item) => `<li>${esc(panClip(String(item), 140))}</li>`).join("")}</ul>`
    : '<p class="muted">没有需要用户补充的信息。</p>';
  const actions = row.status === "pending_confirmation"
    ? (confirmation.status === "confirmed"
      ? '<p class="change-status-note">已确认，恢复任务已排队，正在应用候选基线并进入独立复核。</p>'
      : `<div class="row-actions">
          <button class="btn primary small" data-change-confirm="${esc(row.id)}"
            data-change-run="${esc(runId || "")}"
            data-preview-id="${esc(preview.preview_id || "")}"
            data-source-version="${esc(preview.source_version ?? "")}"
            data-source-hash="${esc(preview.source_hash || "")}">确认修改</button>
          <button class="btn ghost small" data-change-supplement="${esc(row.id)}" data-change-run="${esc(runId || "")}">补充说明</button>
          <button class="btn ghost small" data-change-withdraw="${esc(row.id)}" data-change-run="${esc(runId || "")}">撤回</button>
        </div>`)
    : "";
  return `<div class="change-preview" data-preview-id="${esc(preview.preview_id || "")}">
    <p><b>修改预览</b>
      <span class="muted">基于基线 v${esc(preview.source_version ?? "?")}</span></p>
    <p><b>系统理解</b> · ${esc(preview.understanding || "—")}</p>
    ${replaced.length ? `<details open><summary>被替代的旧要求/决定（${replaced.length}）</summary><ul>${replacedHtml}</ul></details>` : ""}
    ${relatedHtml ? `<details><summary>关联修改</summary>${relatedHtml}</details>` : ""}
    <details><summary>AI默认方案（${defaults.length}）与需补充信息（${questions.length}）</summary>
      <p><b>AI默认方案</b></p>${defaultsHtml}<p><b>需要用户补充</b></p>${questionsHtml}</details>
    ${actions}
  </div>`;
}

function humanAlignmentHtml(alignment) {
  if (!alignment || !alignment.max_sequence) return "";
  const inputs = alignment.inputs || [];
  const unfinished = inputs.filter((row) => ACTIVE_HUMAN_STATUS.has(row.status)).length;
  const blocked = inputs.filter((row) => row.status === "blocked").length;
  if (!unfinished && !blocked) return "";
  const tone = blocked ? " is-blocked" : " is-pending";
  return `<p class="change-alignment${tone}">
    人工输入处理中：未完成 ${esc(unfinished)} 条${blocked ? ` · 受阻 ${esc(blocked)} 条` : ""}
  </p>`;
}

function changePreviewWaitingBanner() {
  const job = viewJob();
  if (!job || job.state !== "awaiting_human" || job.waiting_type !== "change_preview") return "";
  return `<div class="gate-banner change-waiting-banner" role="status">${icon("clock")}
    <span>${esc(job.waiting_message || "修改预览已生成，请确认、补充或撤回。")}</span></div>`;
}

function changeRequestListHtml(changes, runId, alignment = null) {
  const head = humanAlignmentHtml(alignment);
  if (!changes) return `${head}<p class="muted">正在读取人工输入…</p>`;
  if (!changes.length) return `${head}<p class="muted">还没有人工输入。</p>`;
  const html = changes.map((row) => {
    const category = row.category || "change";
    const categoryLabel = CHANGE_REQUEST_CATEGORIES[category] || category;
    const humanStatus = CHANGE_REQUEST_STATUS[row.status] || row.status;
    const candidate = row.candidate && typeof row.candidate === "object" ? row.candidate : {};
    const candidateStatus = candidate.status
      ? (CHANGE_CANDIDATE_STATUS[candidate.status] || candidate.status) : "";
    const failureStage = row.failure_stage
      ? (CHANGE_FAILURE_STAGE[row.failure_stage] || row.failure_stage) : "";
    const resolution = row.resolution && typeof row.resolution === "object" ? row.resolution : {};
    const version = row.applied_version
      ? `已应用至基线 v${esc(row.applied_version)}`
      : `提交时基线 v${esc(row.submitted_version ?? 0)}`;
    const ids = (row.affected_requirements || []).join("、");
    const changed = (row.changed_fields || []).join("、");
    const terminal = ["applied", "superseded", "withdrawn", "not_adopted"].includes(row.status);
    const resolutionBits = [];
    if (row.status === "applied") {
      if (resolution.via === "initial_draft") resolutionBits.push("通过初稿纳入");
      else if (resolution.via === "issue_flow") resolutionBits.push("通过问题流程复核");
      if (resolution.verified_by) resolutionBits.push(`独立复核 ${resolution.verified_by}`);
      if (resolution.note) resolutionBits.push(resolution.note);
    }
    const failedCandidate = ["blocked", "needs_supplement", "received", "generating_preview", "pending", "processing", "needs_clarification"].includes(row.status)
      && ["format_invalid", "validation_failed", "generating", "coordinator_refused"].includes(candidate.status);
    let statusNote = "";
    if (row.status === "blocked") {
      statusNote = `人工要求受阻${failureStage ? `（${failureStage}）` : ""}`;
    } else if (row.status === "pending_confirmation") {
      statusNote = row.confirmation?.status === "confirmed"
        ? "已确认，正在应用修改并复核"
        : "请确认修改预览";
    } else if (row.status === "candidate_pending_review") {
      statusNote = "候选修改等待独立复核";
    } else if (row.status === "needs_supplement") {
      statusNote = "需要补充信息后重新生成预览";
    } else if (row.status === "withdrawn") {
      statusNote = "已撤回，不改变当前基线";
    } else if (failedCandidate && candidate.status !== "generating") {
      statusNote = "候选生成失败，人工要求尚未落实";
    } else if (row.status === "not_adopted") {
      statusNote = "建议未采纳";
    } else if (row.status === "needs_clarification") {
      statusNote = "需要补充澄清后继续处理";
    }
    const reason = row.conclusion_reason || resolution.reason || resolution.resolution_reason || "";
    const trace = [];
    if ((row.supersedes || []).length) trace.push(`替代 ${row.supersedes.join("、")}`);
    if (row.superseded_by) trace.push(`被 ${row.superseded_by} 替代`);
    const showPreview = ["pending_confirmation", "needs_supplement", "blocked"].includes(row.status);
    const previewHtml = showPreview ? changePreviewHtml(row, runId) : "";
    const showCandidateTag = !terminal && candidateStatus && !["pending_confirmation"].includes(row.status);
    const showFailure = Boolean(failureStage || (candidateStatus && failedCandidate));
    return `<article class="feedback-record" data-change-status="${esc(row.status || "")}">
      <p><b>${esc(humanStatus)}</b>
        <span class="change-tag">${esc(categoryLabel)}</span>
        ${showCandidateTag ? `<span class="change-tag">候选：${esc(candidateStatus)}</span>` : ""}<br>
        ${esc(panClip(row.text, 120))}</p>
      <p class="muted">${row.applied_version ? version : `提交人 ${esc(row.actor || "—")} · ${version}`}</p>
      ${statusNote ? `<p class="change-status-note${["blocked", "needs_supplement"].includes(row.status) ? " is-blocked" : ""}">${esc(statusNote)}</p>` : ""}
      ${previewHtml}
      ${resolutionBits.length ? `<p class="muted">${esc(resolutionBits.join(" · "))}</p>` : ""}
      ${reason && ["not_adopted", "blocked", "needs_supplement", "needs_clarification", "superseded"].includes(row.status)
          ? `<p class="muted">${row.status === "not_adopted" ? "不采纳理由" : "说明"} · ${esc(panClip(reason, 160))}</p>` : ""}
      ${row.error && !terminal ? `<p class="muted" role="status">${esc(panClip(row.error, 160))}</p>` : ""}
      ${showFailure ? `<p class="muted">失败环节 · ${esc(failureStage || "—")}${candidateStatus ? ` · 候选状态 ${esc(candidateStatus)}` : ""}</p>` : ""}
      ${(row.supplements || []).length ? `<p class="muted">人工补充 · ${esc((row.supplements || []).map((item) => item.text).join("；"))}</p>` : ""}
      ${trace.length ? `<p class="muted">${esc(trace.join(" · "))}</p>` : ""}
      <details>
        <summary>变更明细</summary>
        ${row.id ? `<p>请求编号 · ${esc(row.id)}</p>` : ""}
        <p>提交人 · ${esc(row.actor || "—")}${row.sequence ? ` · 序号 #${esc(row.sequence)}` : ""}</p>
        <p>类别 · ${esc(categoryLabel)}${row.category_source === "system_default" ? "（系统默认）" : ""}</p>
        <p>原因 · ${esc(row.reason || "—")}</p>
        ${row.clarification_question ? `<p>待澄清 · ${esc(row.clarification_question)}</p>` : ""}
        ${(row.requirement_ids || []).length ? `<p>关联需求 · ${esc(row.requirement_ids.join("、"))}</p>` : ""}
        ${ids ? `<p>受影响需求 · ${esc(ids)}</p>` : ""}
        ${changed ? `<p>变更字段 · ${esc(changed)}</p>` : ""}
        ${row.rule_text ? `<p>规则口径 · ${esc(row.rule_text)}</p>` : ""}
        ${(row.supersedes || []).length ? `<p>替代请求 · ${esc(row.supersedes.join("、"))}</p>` : ""}
        ${row.superseded_by ? `<p>被替代方 · ${esc(row.superseded_by)}</p>` : ""}
        ${candidateStatus ? `<p>候选补丁 · ${esc(candidateStatus)}${candidate.failure_stage ? ` · ${esc(CHANGE_FAILURE_STAGE[candidate.failure_stage] || candidate.failure_stage)}` : ""}</p>` : ""}
        ${resolutionBits.length ? `<p>落实位置 · ${esc(resolutionBits.join(" · "))}</p>` : ""}
      </details>
    </article>`;
  }).join("");
  return head + html;
}

function changeRequestCard(runId) {
  if (!runId || fullReplay()) return "";
  const state = feedbackLists.get(runId) || {};
  return `<section class="card" data-change-requests-card="${esc(runId)}">
    <div class="row-actions"><h4>人工输入与业务变更</h4>
      <button class="btn ghost small" data-change-compose="${esc(runId)}">提交人工输入</button>
      <button class="btn ghost small" data-change-refresh="${esc(runId)}">刷新</button>
    </div>
    <div data-change-requests>${changeRequestListHtml(state.changes, runId, state.alignment)}</div>
  </section>`;
}

function composeChangeRequest(runId) {
  const content = `<label class="field"><span>输入类别</span><select id="changeCategory">
      <option value="change">明确要求 / 变更（必须落实）</option>
      <option value="issue">指出错误或遗漏（进入问题流程）</option>
      <option value="suggestion">普通建议（可不采纳并说明理由）</option>
    </select></label>
    <label class="field"><span>提交人</span><input id="changeActor" maxlength="80" required></label>
    <label class="field"><span>关联需求（可选，逗号分隔）</span><input id="changeRequirements" placeholder="例如 R-07,R-09"></label>`;
  openModal({
    title: "提交人工输入", hint: "保存原文后立即显示已收到；当前调用结束会在阶段边界生成修改预览，确认前不会改基线。",
    content, textLabel: "输入内容", textValue: "", reasonLabel: "提交原因", requireText: true,
    confirmLabel: "提交人工输入",
    onOk: async (reason, text) => {
      const actor = $("#changeActor").value.trim();
      if (!actor) throw new Error("请填写提交人");
      const category = $("#changeCategory").value;
      const requirementIds = $("#changeRequirements").value.split(/[,，\s]+/).map((id) => id.trim()).filter(Boolean);
      await postJson(FEEDBACK_ENDPOINT, {run_id: runId, action: "change_request", actor, text,
        reason, category, requirement_ids: requirementIds});
      await loadFeedback(runId, true);
      toast("人工输入已加入队列", "ok");
    },
  });
}

async function activateChangeResume(payload, runId) {
  const jobId = payload && payload.job_id;
  if (jobId) {
    S.jobId = jobId;
    S.job = {
      ...(S.job && S.job.id === jobId ? S.job : {}),
      id: jobId, state: (payload && payload.state) || "queued",
      waiting_type: (payload && payload.waiting_type) || "",
      waiting_message: (payload && payload.waiting_message) || "",
      logs: (S.job && S.job.logs) || [],
    };
    if (["queued", "running"].includes(S.job.state)) S.jobResult = null;
    const url = new URL(location.href);
    url.searchParams.set("job", jobId);
    url.searchParams.delete("run");
    history.replaceState(null, "", url);
    await loadJob(true);
    return true;
  }
  await pollProgress();
  return false;
}

function composeChangeSupplement(runId, changeId) {
  const content = `<label class="field"><span>提交人</span><input id="changeSupplementActor" maxlength="80" required></label>`;
  openModal({
    title: "补充说明",
    hint: "补充后会基于当前基线重新生成修改预览，不会直接修改有效基线。",
    content, textLabel: "补充内容", textValue: "", reasonLabel: "补充原因",
    requireText: true, confirmLabel: "提交补充",
    onOk: async (reason, text) => {
      const actor = $("#changeSupplementActor").value.trim();
      if (!actor) throw new Error("请填写提交人");
      const response = await postJson(FEEDBACK_ENDPOINT, {run_id: runId, action: "supplement_change",
        change_request_id: changeId, actor, text, reason});
      await loadFeedback(runId, true);
      const dispatched = await activateChangeResume(response, runId);
      toast(dispatched ? "补充说明已提交，恢复任务正在重新生成修改预览" : "补充说明已提交，等待恢复任务", "ok");
    },
  });
}

function feedbackRunLink(runId) {
  return `?run=${encodeURIComponent(runId)}#stage=spec&view=process`;
}

function feedbackResultLink(row, runId) {
  return row.run_id === runId && row.result && row.result_run_id && ["passed", "blocked"].includes(row.status)
    ? `<a class="btn ghost small" href="${feedbackRunLink(row.result_run_id)}">查看规格 v${esc(row.result.version)}</a>` : "";
}

function feedbackListHtml(state, runId) {
  if (state.error) return `<p class="muted" role="alert">${esc(state.error)}</p>`;
  if (!state.rows) return '<p class="muted">正在读取建议记录…</p>';
  if (!state.rows.length) return '<p class="muted">还没有人工建议。</p>';
  const labels = (items) => items.map((key) => FEEDBACK_STAGES[key] || key).join(" → ");
  return state.rows.map((row) => {
    const { impact } = row;
    const refs = [...impact.requirements, ...impact.modules, ...impact.acceptance].join("、");
    const details = [row.snapshot ? `快照 v${row.snapshot.version}` : "",
      row.spec ? `规格 v${row.spec.version}` : ""].filter(Boolean).join(" · ");
    const canApply = row.run_id === runId && ["analyzed", "failed", "interrupted"].includes(row.status);
    const applied = row.status === "passed" && row.result ? ` · 已应用到规格 v${row.result.version}` : "";
    const legacyError = /^['"](ACC-[^'"]+)['"] is not in list$/.exec(row.error || "");
    const message = legacyError ? `上次修订时未能匹配验收编号 ${legacyError[1]}。` : (row.error || row.progress);
    const summary = impact.stage === "baseline" ? "复核需求并更新规格" : "复核设计规格";
    return `<article class="feedback-record">
      <p><b>${esc(row.target.id)} · ${esc(FEEDBACK_STATUS[row.status] || row.status)}</b><br>${esc(panClip(row.text, 85))}</p>
      <p class="muted">${summary}${esc(applied)}</p>
      ${message ? `<p class="muted" role="status">${esc(panClip(message, 150))}</p>` : ""}
      <div class="row-actions">
        ${canApply ? `<button class="btn primary small" data-feedback-apply="${esc(row.id)}">${row.status === "analyzed" ? "确认并修复" : "重试此建议"}</button>` : ""}
        ${row.status !== "analyzed" ? `<button class="btn ghost small" data-feedback-view="${esc(row.id)}">${impact.stage === "baseline" ? "查看讨论" : "查看修订进度"}</button>` : ""}
        ${feedbackResultLink(row, runId)}
      </div>
      <details data-feedback-id="${esc(row.id)}">
        <summary>影响明细</summary>
        <p>${esc(row.actor)} · ${esc(details)}</p>
        <p>原内容 · ${esc(row.before)}</p><p>建议 · ${esc(row.text)}</p><p>理由 · ${esc(row.reason)}</p>
        <p>重新执行 · ${esc(labels(impact.recheck))}</p><p>复用 · ${esc(labels(impact.reuse))}</p>
        ${refs ? `<p>关联条目 · ${esc(refs)}</p>` : ""}
        ${message?.length > 150 ? `<p>修复信息 · ${esc(message)}</p>` : ""}
      </details>
    </article>`;
  }).join("");
}

function feedbackDiscussionHtml(selection) {
  const state = feedbackLists.get(selection.runId);
  const row = state?.rows?.find((entry) => entry.id === selection.id);
  const back = '<button class="btn ghost" data-feedback-discussion-back>返回人工建议</button>';
  if (!row) return `${pageHero("人工建议", "", back)}<p role="status">${esc(state?.error || "正在读取修订记录…")}</p>`;
  const baseline = row.impact.stage === "baseline";
  const title = baseline ? "人工建议讨论" : "人工建议规格修订";
  const running = row.status === "running";
  const lp = row.live_progress || {};
  const disc = row.discussion || {stages: []};
  const result = feedbackResultLink(row, selection.runId);
  const activity = (row.activity || []).slice(-20).reverse();
  const logs = activity.length ? `<ol class="claim-list">${activity.map((item) =>
    `<li><span class="muted mono">${esc(fmtClock(item.ts))}</span> ${esc(item.text)}</li>`).join("")}</ol>` : "";
  return `${pageHero(title, `${row.target.id} · ${FEEDBACK_STATUS[row.status] || row.status}`, `<div class="row-actions">${back}${result}</div>`)}
    ${stageDataCard("本次建议", `<p>${esc(row.text)}</p>${row.error ? `<p class="muted" role="alert">${esc(row.error)}</p>` : ""}`)}
    ${baseline && (row.discussion || running) ? discussionLivePanel(disc, disc, null, {lp, running, feedbackStatus: row.status}) : ""}
    ${baseline && (row.discussion || running) ? discussionFeedCard(disc, disc, null, {lp, running}) : ""}
    ${row.discussion?.events?.length ? stageDataCard("讨论时间线", discussionTimelineModalHtml(disc, disc)) : ""}
    ${logs ? stageDataCard("修订动态", logs) : (row.progress ? stageDataCard("修订动态", `<p>${esc(row.progress)}</p>`) : "")}
    ${state?.error ? `<p role="alert">${esc(state.error)}</p>` : ""}`;
}

function openFeedbackDiscussion(runId, id, row = null) {
  if (row) {
    const state = feedbackLists.get(runId) || {rows: []};
    state.rows = [row, ...(state.rows || []).filter((entry) => entry.id !== id)];
    feedbackLists.set(runId, state);
  }
  const current = row || feedbackLists.get(runId)?.rows?.find((entry) => entry.id === id);
  S.feedbackDiscussion = {runId, id, returnStage: S.stage === "snapshot" ? "snapshot" : "spec",
    followResult: current?.status === "running" || row?.status === "passed"};
  selectStage("discussion");
  void loadFeedback(runId, true);
}

async function loadFeedback(runId, force = false) {
  let state = feedbackLists.get(runId);
  if (state?.loading) {
    if (force) state.refreshAgain = true;
    return;
  }
  if (!force && state) return;
  if (!state) {
    state = {rows: null};
    feedbackLists.set(runId, state);
  }
  clearTimeout(state.timer);
  state.loading = true;
  try {
    const payload = await getJson(`${FEEDBACK_ENDPOINT}?run_id=${encodeURIComponent(runId)}`);
    state.rows = (payload.suggestions || []).filter((row) => row.type !== "change_request");
    state.changes = payload.change_requests || [];
    state.alignment = payload.human_inputs_alignment || null;
    state.error = "";
  } catch (error) {
    state.error = errorMessage(error);
  } finally {
    state.loading = false;
    const pendingChanges = (state.changes || []).some(
      (row) => ["received", "generating_preview", "pending_confirmation",
        "candidate_pending_review", "needs_supplement", "pending", "processing",
        "needs_clarification"].includes(row.status));
    if (state.rows?.some((row) => row.status === "running") || (pendingChanges && jobRunning())) {
      state.timer = setTimeout(() => { void loadFeedback(runId, true); }, 2000);
    }
    document.querySelectorAll("[data-feedback-list]").forEach((list) => {
      if (list.closest("[data-feedback-run]").dataset.feedbackRun === runId) {
        const expanded = new Map(Array.from(list.querySelectorAll("details"),
          (item) => [item.dataset.feedbackId, item.open]));
        list.innerHTML = feedbackListHtml(state, runId);
        list.querySelectorAll("details").forEach((item) => {
          if (expanded.has(item.dataset.feedbackId)) item.open = expanded.get(item.dataset.feedbackId);
        });
      }
    });
    document.querySelectorAll("[data-change-requests-card]").forEach((card) => {
      if (card.dataset.changeRequestsCard !== runId) return;
      const host = card.querySelector("[data-change-requests]");
      if (!host) return;
      const expanded = new Map(Array.from(host.querySelectorAll("details")).map((item, index) => [index, item.open]));
      host.innerHTML = changeRequestListHtml(state.changes, runId, state.alignment);
      host.querySelectorAll("details").forEach((item, index) => {
        if (expanded.get(index)) item.open = true;
      });
    });
    const selection = S.feedbackDiscussion;
    if (selection?.runId === runId && S.stage === "discussion" && S.view === "process"
        && !fullReplay() && runIdOf() === runId) {
      const result = selection.followResult && state.rows?.find((row) => row.id === selection.id);
      if (result?.status === "passed" && result.result_run_id) {
        S.feedbackDiscussion = null;
        location.assign(feedbackRunLink(result.result_run_id));
        return;
      }
      const room = document.querySelector("[data-feedback-discussion]");
      if (room) room.innerHTML = feedbackDiscussionHtml(selection);
    }
    if (state.refreshAgain) {
      state.refreshAgain = false;
      void loadFeedback(runId, true);
    }
  }
}

function feedbackCard(runId, page, artifact) {
  if (!runId || !artifact?.hash || fullReplay() || jobRunning()) return "";
  if (page === "snapshot" && !artifact.publication?.baseline_hash) return "";
  const records = feedbackLists.get(runId) || {};
  return `<section class="card" data-feedback-run="${esc(runId)}">
    <div class="row-actions"><h4>人工建议</h4>
      <button class="btn ghost small" data-feedback-compose="${page}">提交建议</button>
      <button class="btn ghost small" data-feedback-refresh>刷新记录</button>
    </div>
    <div data-feedback-list>${feedbackListHtml(records, runId)}</div>
  </section>`;
}

function composeFeedback(runId, page) {
  const snapshot = viewRunDetail()?.snapshot || viewJobResult()?.snapshot;
  const spec = currentSpecOf();
  const baseline = (viewRunDetail()?.discussion || viewJobResult()?.discussion)?.baseline;
  const targets = [];
  if (page === "spec") {
    for (const module of spec?.modules || []) {
      targets.push({artifact: "spec", id: module.id, field: "name", current: module.name,
        label: `${module.id} · ${module.name} · 名称`});
      targets.push({artifact: "spec", id: module.id, field: "responsibility", current: module.responsibility,
        label: `${module.id} · ${module.name}`});
    }
  }
  if (snapshot?.publication?.baseline_hash) {
    for (const req of snapshot.items.filter((item) => item.type === "requirement")) {
      targets.push({artifact: "snapshot", id: req.id, field: "text", current: req.text,
        label: `${req.id} · ${panClip(req.text, 50)}`});
      const row = baseline?.requirements?.find((item) => item.id === req.id);
      (row?.acceptance_ids || []).forEach((id, i) => targets.push({artifact: "snapshot", id: req.id,
        field: "acceptance", acceptance_id: id, current: row.acceptance[i],
        label: `${req.id} · 验收 · ${panClip(row.acceptance[i], 50)}`}));
    }
  }
  if (!targets.length) { toast("没有可提交建议的需求或模块", "error"); return; }
  const isDetailed = (row) => row.field === "acceptance" || row.field === "name";
  const first = targets.findIndex((row) => !isDetailed(row));
  const options = (includeDetails) => targets.map((row, i) =>
    includeDetails || !isDetailed(row) ? `<option value="${i}">${esc(row.label)}</option>` : "").join("");
  const content = `<label class="field"><span>涉及的需求或模块</span><select id="feedbackTarget">${options(false)}</select></label>
    ${targets.some(isDetailed) ? '<label class="muted"><input type="checkbox" id="feedbackDetailTargets"> 显示验收条目和模块名称</label>' : ""}
    <label class="field"><span>提交人</span><input id="feedbackActor" maxlength="80" required></label>`;
  openModal({ title: "提交人工建议", hint: "选择要调整的需求或模块，用一句话说明希望怎么改。", content,
    textLabel: "建议内容", textValue: targets[first].current || "",
    reasonLabel: "建议理由", requireText: true, confirmLabel: "分析影响",
    onOk: async (reason, text) => {
      const { label, current, ...target } = targets[Number($("#feedbackTarget").value)];
      const actor = $("#feedbackActor").value.trim();
      if (!actor) throw new Error("请填写提交人");
      const { version, hash } = target.artifact === "spec" ? spec : snapshot;
      await postJson(FEEDBACK_ENDPOINT, {run_id: runId, action: "analyze", target,
        expected: {version, hash}, actor, text, reason});
      await loadFeedback(runId, true);
      toast("影响分析已生成", "ok");
    },
  });
  const picker = $("#feedbackTarget");
  const selectTarget = () => { $("#modalText").value = targets[Number(picker.value)].current || ""; };
  picker.addEventListener("change", selectTarget);
  $("#feedbackDetailTargets")?.addEventListener("change", (event) => {
    const index = Number(picker.value);
    const keep = event.target.checked || !isDetailed(targets[index]);
    picker.innerHTML = options(event.target.checked);
    if (keep) picker.value = String(index);
    else selectTarget();
  });
}

function snapshotConfirmWaiting() {
  const job = viewJob();
  if (job && job.state === "awaiting_human"
      && job.waiting_type === "snapshot_confirmation") return true;
  const res = viewJobResult();
  return Boolean(res && res.status === "awaiting_human"
    && res.waiting_type === "snapshot_confirmation" && !jobRunning());
}

function snapshotConfirmBanner(snap, runId) {
  if (snapshotConfirmWaiting()) {
    return `<div class="gate-banner waiting" role="status" data-snapshot-confirm-banner>
      ${icon("clock")}
      <span><b>需求快照待确认</b> · 确认后才会继续生成方案草案、评审整合和设计规格。</span>
      <button class="btn primary small" type="button"
        data-confirm-snapshot="${esc(runId || runIdOf() || "")}"
        data-snapshot-version="${esc(snap?.version ?? "")}"
        data-snapshot-hash="${esc(snap?.hash || "")}">确认需求快照</button>
    </div>`;
  }
  const source = String(snap?.publication?.source || "");
  const confirmedBy = String(snap?.confirmed_by || "").replace(/^human:/, "");
  if (snap && snap.status === "confirmed" && source === "human_confirmation") {
    const when = snap.confirmed_at ? ` · ${esc(fmtClock(snap.confirmed_at))}` : "";
    return `<div class="gate-banner confirmed" role="status" data-snapshot-confirmed="1">
      ${icon("check")}
      <span><b>✓ 需求快照人工核对确认 · 已确认</b> · v${esc(snap.version ?? "—")}${confirmedBy ? ` · 确认人 ${esc(confirmedBy)}` : ""}${when}</span>
    </div>`;
  }
  return "";
}

function confirmSnapshot(runId, version, hash) {
  if (S.mode !== "live" || !runId) return;
  const currentJob = viewJob();
  openModal({
    title: "确认需求快照",
    hint: "确认后系统才会继续生成方案草案、评审整合和设计规格；确认人会记录在运行历史中。",
    requireText: true,
    textLabel: "确认人姓名（必填）",
    textValue: (currentJob && currentJob.confirmed_by) || "",
    requireReason: false,
    reasonLabel: "备注（可选）",
    confirmLabel: "确认并继续",
    onOk: async (reason, actorRaw) => {
      const actor = String(actorRaw || "").trim();
      if (!actor) throw new Error("请填写确认人姓名");
      const response = await postJson("/api/req/confirm_snapshot", {
        run_id: runId, actor: `human:${actor}`, reason: reason || "",
        version: Number(version), hash: String(hash || ""),
      });
      if (S.docs) {
        delete S.docs[`prd:${runId}`];
        delete S.docs[`proposal:${runId}`];
      }
      if (response && response.job_id) {
        S.jobId = response.job_id;
        S.job = {
          ...(S.job && S.job.id === response.job_id ? S.job : {}),
          id: response.job_id, state: response.state || "queued",
          waiting_type: "", waiting_message: "", logs: (S.job && S.job.logs) || [],
        };
        S.jobResult = null;
        const url = new URL(location.href);
        url.searchParams.set("job", response.job_id);
        url.searchParams.delete("run");
        history.replaceState(null, "", url);
        await loadJob(true);
      } else {
        await pollProgress();
        await loadJob(true);
      }
      render(true);
      toast("需求快照已确认，正在继续生成方案与规格", "ok");
    },
  });
}

function pageSnapshot() {
  if (reqMissing()) return stageEmpty("本次没有需求快照", "规格入口直接带着已审定的规格进入，跳过了快照确认。", runNewIdeaBtn());
  const snap = viewJobResult()?.snapshot ?? viewRunDetail()?.snapshot;
  const features = viewJobResult()?.features ?? viewRunDetail()?.features;
  if (!snap) return stageEmpty("需求快照尚未生成", "需求讨论完成后，会在这里生成快照条目、PRD 草案并等待确认。");
  const res = getResult() || {};
  const runId = (viewJobResult() && viewJobResult().run_id) || (viewRunDetail() && viewRunDetail().id) || "";
  const files = mergedRunFiles();
  const items = snap.items || [];
  const groups = [["requirement", "明确要求", "target"], ["constraint", "约束", "shield"], ["open", "待澄清", "alert"]];
  const counts = Object.fromEntries(groups.map(([type]) => [type, items.filter((item) => item.type === type).length]));
  const docReader = snapshotDocReader(runId, res, files);
  const allPack = demandPackItems(runId);
  const snapshotPackBar = `<div class="card snapshot-pack-card">
      <div class="snapshot-pack-head">
        <div>
          <h4>${icon("prd")}需求三件套快捷入口</h4>
          <p class="muted">讨论纪要（proposal.md）、正式需求（PRD）与需求快照（JSON）同源生成；PRD 已内嵌在左侧正文区。</p>
        </div>
        <div class="row-actions">
          ${runId && !fullReplay() ? `<a class="btn ghost small" href="/api/download?run_id=${encodeURIComponent(runId)}&artifact=snapshot" download>${icon("download")}导出快照 JSON</a>` : ""}
          <button class="btn ghost small" data-stage="spec">前往设计规格 ↗</button>
        </div>
      </div>
      ${allPack.length ? `<div class="snapshot-pack-list">${allPack.map((item) => `<div class="snapshot-pack-item" data-doc="${item.key}">
        <div class="snapshot-pack-meta">
          <b>${esc(item.label)}</b>
          <span class="badge ${item.available ? "tone-green" : "tone-slate"}">${item.available ? "已就绪" : "待生成"}</span>
        </div>
        <div class="snapshot-pack-ops">
          ${item.available ? `<button class="btn ghost small" data-file-url="${item.url}">预览</button>
            <a class="btn ghost small" href="${item.url}" download>下载</a>` : `<span class="muted">生成后可下载</span>`}
        </div>
      </div>`).join("")}</div>` : `<p class="muted">当前为回放模式或尚未生成运行目录，可前往「设计规格」查看规格文档。</p>`}
    </div>`;
  const groupCards = groups.map(([type, label, iconName]) => {
    const rows = items.filter((item) => item.type === type);
    return `<section class="card snap-group-card" data-snap-group="${type}">
      <h4>${icon(iconName)}${label}<span class="count">${rows.length} 条</span></h4>
      ${rows.length ? `<ul class="claim-list snap-item-list">${rows.map((item) => `
        <li ${inspectItem("snap_item", item.id)}>
          <div class="snap-item-head">
            <span class="mono">${esc(item.id)}</span>
            ${item.priority ? `<span class="tag">${esc(priorityText(item.priority))}</span>` : ""}
            <div class="snap-item-ops">
              ${item.type === "requirement" ? `<button class="btn ghost small" data-edit-item="${esc(item.id)}">${icon("edit")}编辑</button>
                <button class="btn ghost small" data-trace-req="${esc(item.id)}">${icon("search")}追溯</button>` : ""}
            </div>
          </div>
          <div class="snap-item-body"><span>${esc(detailText(item.text))}</span>
          <small class="stage-source">溯源 · ${esc(detailText(item.source?.section))}${item.source?.excerpt ? " · " + esc(item.source.excerpt) : ""}</small></div>
        </li>`).join("")}</ul>` : `<p class="muted">该分类暂无条目。</p>`}
    </section>`;
  }).join("");
  const versions = ((getResult() || {}).history || {}).snapshot || [];
  const chip = versions.length > 1 ? `版本 ${versions.map((v) => `v${v}`).join(" → ")}` : "";
  const featuresCard = features ? collapsibleCard(
    "snapshot-features",
    "功能清单（快照 → 模块桥梁）",
    features.features,
    row => {
      const fid = row.id || row.feature_id || "";
      const refs = row.requirement_refs ?? row.requirement_ids ?? row.source_refs;
      const refList = Array.isArray(refs) ? refs : (refs ? [refs] : []);
      return (fid ? `<span class="mono acc-id">${esc(fid)}</span>` : "")
        + `<strong class="acc-title">${esc(detailText(row.name))}</strong>`
        + (row.priority ? `<span class="badge tone-slate">${esc(priorityText(row.priority))}</span>` : "")
        + `<span class="acc-preview">${esc(panClip(row.description || "", 54))}</span>`
        + (refList.length ? `<span class="badge kind acc-tail">${esc(refList.join(", "))}</span>` : "");
    },
    row => featureDetail(row),
    "无功能条目"
  ) : "";
  return `<div class="page">
    ${pageHero("需求快照", `${snap.snapshot_id || snap.id || ""} v${snap.version}${chip ? " · " + chip : ""}`)}
    ${snapshotConfirmBanner(snap, runId)}
    <div class="stat-strip">
      <span class="stat-chip">${icon("list")}快照版本 <b>v${esc(snap.version ?? "—")}</b></span>
      <span class="stat-chip">${icon("target")}明确要求 <b>${counts.requirement}</b></span>
      <span class="stat-chip">${icon("shield")}约束 <b>${counts.constraint}</b></span>
      <span class="stat-chip">${icon("alert")}待澄清 <b>${counts.open}</b></span>
      <span class="stat-chip">${icon("layers")}功能清单 <b>${(features?.features || []).length}</b></span>
    </div>
    <div class="stage-layout">
      <div class="stage-main">
        ${docReader}
        <div class="snap-group-grid">${groupCards}</div>
        ${featuresCard}
      </div>
      <aside class="stage-side">
        ${snapshotPackBar}
        ${feedbackCard(runId, "snapshot", snap)}
      </aside>
    </div>
  </div>`;
}

function pageDraft() {
  if (snapshotConfirmWaiting()) return stageEmpty("方案草案尚未生成", "需求快照确认后，会先生成 A/B 两份方案草案并显示在这里。", '<button class="btn primary small" type="button" data-stage="snapshot">去确认需求快照</button>');
  if (reqMissing()) return stageEmpty("本次没有方案草案", "规格入口直接导入成品规格，A/B 出案没有参与。", runNewIdeaBtn());
  const res = getResult() || {};
  const drafts = res.drafts || [];
  if (!drafts.length) return jobRunning() ? stageRunning("方案草案") : stageEmpty("草案没有被保存", "重新跑一次入口 1，草案会写入运行目录的 drafts/。", runNewIdeaBtn());
  const base = currentSpecOf()?.base_draft || "";
  const tradeoffs = res.tradeoffs ?? viewJobResult()?.tradeoffs ?? viewRunDetail()?.tradeoffs;
  const cards = drafts.map((draft) => {
    const isBase = draft.group === base || draft.draft_id === base;
    const decsCard = collapsibleCard(
      `draft-decisions-${draft.group}`,
      "方案决策与理由",
      draft.decisions,
      row => `<span class="mono acc-id">${esc(detailText(row.id))}</span>`
        + (row.satisfies ? enumBadge(row.satisfies) : "")
        + (row.cost_days != null ? `<span class="badge kind">${esc(row.cost_days)} 天</span>` : "")
        + `<span class="acc-preview">${esc(panClip(row.choice || row.scope || "", 44))}</span>`,
      decisionDetail,
      "无决策记录",
      { embedded: true }
    );
    const decInfo = draftDeclineItems(draft);
    const declinesCard = collapsibleCard(
      `draft-declines-${draft.group}`,
      "舍弃项及原因",
      decInfo.rows,
      decInfo.summary,
      decInfo.body,
      "无舍弃项",
      { embedded: true }
    );
    const days = draft.commit_days ?? draft.estimate?.commit_days;
    return `
    <div class="card draft-card ${isBase ? "base" : ""}" ${inspectItem("draft", draft.group)}>
      <div class="draft-head"><b>${esc(draft.group)} · ${esc(draft.group_name || "")}</b>
        ${isBase ? `<span class="badge tone-green">推荐基线</span>` : ""}</div>
      <p>${esc(draft.summary || draft.objective || "")}</p>
      <div class="draft-meta"><span>${icon("clock")}${days != null ? `${esc(days)} 天` : "工期见摘要"}</span>
        <span>${(draft.decisions || []).length} 条决策</span>
        ${decInfo.rows?.length ? `<span class="badge tone-slate">舍弃 ${decInfo.rows.length} 项</span>` : ""}</div>
      ${decsCard}
      ${declinesCard}
    </div>`;
  }).join("");
  return `<div class="page">${pageHero("方案草案", "两组独立出案，取其一作为规格基线")}<div class="draft-grid">${cards}</div>${tradeoffs ? stageDataCard("A / B 权衡对比", tradeoffTable(tradeoffs)) : ""}</div>`;
}

function pageReview() {
  if (snapshotConfirmWaiting()) return stageEmpty("评审整合尚未生成", "需求快照确认并生成方案草案后，评审整合页会按进度显示评分与分歧摘要。", '<button class="btn primary small" type="button" data-stage="snapshot">去确认需求快照</button>');
  if (reqMissing()) return stageEmpty("本次没有评审记录", "规格入口不经过方案评审；用需求文本运行才能看到评审整合。", runNewIdeaBtn());
  const res = getResult() || {};
  const reviews = res.reviews || {};
  const rows = Object.entries(reviews.drafts || {}).map(([group, row]) => `
    <tr class="clickable" ${inspectItem("review_group", group)}><td class="mono">${esc(group)}</td><td><b>${row.weighted != null ? row.weighted : "—"}</b></td>
      <td>${(row.disagreements || []).length}</td>
      <td>${esc(row.summary || "")}</td></tr>`).join("");
  if (!rows) return jobRunning() ? stageRunning("评审整合") : stageEmpty("没有评审记录", "这次运行的评审文件为空；重新跑一次入口 1。", runNewIdeaBtn());
  const verdict = reviews.verdict;
  const verdictText = typeof verdict === "string"
    ? verdict
    : (verdict && (verdict.reason || (verdict.base_draft ? `基线 ${verdict.base_draft}，加权 ${verdict.weighted}` : ""))) || "按评分排序后选基线";
  const detail = Object.entries(reviews.drafts || {}).map(([group, row]) => `
    <div class="card"><h4>${icon("check")}${esc(group)} 评分明细</h4>
      <div class="stage-table-scroll"><table class="grid"><thead><tr><th>维度</th><th>评审人</th><th>权重</th><th>得分</th><th>理由</th></tr></thead><tbody>
      ${(row.criteria || []).map((c) => `<tr><td>${esc(c.label || c.key)}</td><td>${esc(c.reviewer || "")}</td>
        <td class="mono">${c.weight != null ? c.weight : "—"}</td><td class="mono">${c.score != null ? c.score : "—"}</td><td>${esc(c.reason || "")}</td></tr>`).join("")}
      </tbody></table></div>${collapsibleDisagreements(group, row.disagreements, row.eligible !== false)}</div>`).join("");
  return `<div class="page">${pageHero("评审整合", verdictText)}
    <div class="card"><div class="stage-table-scroll"><table class="grid"><thead><tr><th>组</th><th>加权分</th><th>分歧</th><th>结论</th></tr></thead><tbody>${rows}</tbody></table></div></div>
    <div class="review-grid">${detail}</div>
  </div>`;
}

function pageSpec() {
  if (snapshotConfirmWaiting()) return stageEmpty("设计规格尚未生成", "需求快照确认后，会依次完成方案草案、评审整合和设计规格，规格生成后显示在这里。", '<button class="btn primary small" type="button" data-stage="snapshot">去确认需求快照</button>');
  const resumeBanner = reqResumeBanner();
  const spec = currentSpecOf();
  if (!spec) {
    if (jobRunning()) return stageRunning("设计规格");
    if (resumeBanner) {
      return `<div class="page">
        ${pageHero("设计规格", "当前尚未生成最终规格，可从需求断点继续执行", "")}
        ${resumeBanner}
      </div>`;
    }
    return stageEmpty("还没有设计规格", "先跑需求分析拿到规格，或从入口 2 导入一份已审定的规格。", runNewIdeaBtn() + runNewSpecBtn());
  }
  const escalation = escalationOf();
  const affectedReqs = (escalation && escalation.affected && Array.isArray(escalation.affected.requirements))
    ? escalation.affected.requirements
    : (String(escalation?.question || "").match(/（(R-\d+)）/g) || [])
      .map((token) => token.replace(/[（）]/g, ""));
  const scheduleConflict = escalation?.type === "SCHEDULE_CONFLICT";
  const modules = spec.modules || [];
  const rows = modules.map((m) => `
    <tr class="clickable" ${inspectItem("module", m.id)}><td class="mono">${esc(m.id)}</td><td><b>${esc(m.name)}</b></td>
      <td class="mono">${(m.interfaces || []).length}</td><td class="mono">${esc(m.estimate_days)} 天</td>
      <td class="mono">${esc((m.write_paths || []).join(" ")) || "—"}</td>
      <td class="mono">${(m.acceptance_items || []).length} 项</td></tr>`).join("");
  const specAcceptance = Array.isArray(spec.acceptance) ? spec.acceptance : [];
  const acceptanceCard = specAcceptance.length ? `<div class="card spec-acceptance-card">
    <h4>${icon("check")}验收标准<span class="count">${specAcceptance.length} 项</span></h4>
    <div class="spec-acceptance-list">${specAcceptance.map((a) => `
      <div class="spec-acceptance-item">
        <div class="spec-acc-head"><span class="mono acc-id">${esc(a.id || "")}</span>
          ${a.requirement_id ? `<span class="badge kind">${esc(a.requirement_id)}</span>` : ""}
          ${a.parse_status ? `<span class="badge tone-slate">${esc(a.parse_status)}</span>` : ""}</div>
        <div class="spec-acc-body">${esc(detailText(a.criterion || a.raw || ""))}</div>
        ${a.expected ? `<div class="spec-acc-expected"><b>预期：</b>${esc(detailText(a.expected))}</div>` : ""}
      </div>`).join("")}</div>
  </div>` : "";
  const runId = (viewJobResult() && viewJobResult().run_id) || (viewRunDetail() && viewRunDetail().id);
  const specDocUrl = runId ? `/api/download?run_id=${encodeURIComponent(runId)}&artifact=spec-md` : "";
  const specJsonUrl = runId ? `/api/download?run_id=${encodeURIComponent(runId)}&artifact=spec-json` : "";
  const jobMarkdown = typeof viewJobResult()?.markdown === "string" ? viewJobResult().markdown : "";
  const runMarkdown = typeof viewRunDetail()?.markdown === "string" ? viewRunDetail().markdown : "";
  const specMarkdown = jobMarkdown || runMarkdown;
  const specDocBody = specMarkdown
    ? `<article class="md-doc">${renderMarkdownLite(specMarkdown)}</article>`
    : `<div class="doc-empty">${icon("file")}<b>设计规格文档</b><p>点击预览查看本次生成的设计规格 Markdown 正文，或直接下载。</p>${runId ? `<button class="btn ghost small" data-file-url="${specDocUrl}">预览 spec.md</button>` : ""}</div>`;
  const specPreview = runId ? `<section class="card doc-reader-card spec-preview-card" data-spec-preview>
    <header class="doc-reader-head">
      <div><h4>${icon("file")}设计规格预览<span class="count">${esc(spec.spec_id || spec.id || "")} v${esc(spec.version || "")} · spec.md</span></h4>
        <p class="muted">直接预览本次生成的设计规格正文，核对架构、模块、接口、共享资源与验收绑定。</p></div>
      <div class="doc-reader-tools">
        <button class="btn ghost small" data-file-url="${specDocUrl}">预览 spec.md</button>
        <a class="btn ghost small" href="${specDocUrl}" download>${icon("download")}下载 Markdown</a>
        <a class="btn ghost small" href="${specJsonUrl}" download>${icon("download")}下载 JSON</a>
      </div>
    </header>
    <div class="doc-panes"><div class="doc-pane" data-doc-pane="spec">${specDocBody}</div></div>
  </section>` : "";
  const signature = signatureOf(runId);
  const signatureLine = signature
    ? `<p class="sign-line">已签核：<b>${esc(signature.signer || "")}</b> · v${esc(signature.version ?? "—")} · ${esc(signature.at || "")}</p>`
    : `<p class="muted">尚未签核：确认规格时需填写真实确认人姓名，签核记录会显示在这里。</p>`;
  const docItems = demandPackItems(runId).filter((item) => item.available);
  const demandPack = docItems.length ? `<div class="card prd-card">
      <h4>${icon("prd")}需求三件套</h4>
      <ul class="doc-list">${docItems.map((item) => `<li data-doc="${item.key}">
        <div><b>${esc(item.label)}</b><div class="muted">${esc(item.hint)}</div></div>
        <button class="btn ghost small" data-file-url="${item.url}">预览</button>
        <a class="btn ghost small" href="${item.url}" download>下载</a></li>`).join("")}</ul>
    </div>` : "";
  const trace = S.traceReq ? requirementTrace(S.traceReq, runId, spec.version) : null;
  const traceCard = (() => {
    const reqs = (((viewRunDetail() || {}).snapshot || (viewJobResult() || {}).snapshot || {}).items || [])
      .filter((row) => row.type === "requirement").slice(0, 80);
    if (!reqs.length) return "";
    const picker = `<select class="tool" id="traceSelect" aria-label="选择需求">
        <option value="">选择一条需求查看追溯…</option>
        ${reqs.map((row) => `<option value="${esc(row.id)}" ${S.traceReq === row.id ? "selected" : ""}>${esc(row.id)} · ${esc(panClip(detailText(row.text), 40))}</option>`).join("")}
      </select>`;
    if (!trace) return `<div class="card"><h4>${icon("link")}单需求反向追溯</h4>
      <div class="body">${picker}<p class="muted">选择一条需求，展开它的验收标准、设计决定、相关任务与证据。</p></div></div>`;
    if (trace.loading || trace.error) return `<div class="card"><h4>${icon("link")}单需求反向追溯</h4>
      <div class="body">${picker}<p class="muted">${esc(trace.error || "正在读取追溯记录…")}</p></div></div>`;
    return `<div class="card"><h4>${icon("link")}单需求反向追溯 · ${esc(S.traceReq)}</h4>
      <div class="body">${picker}
        ${trace.requirement ? `<p><b>${esc(trace.requirement.id)}</b> ${esc(detailText(trace.requirement.text))}
          <span class="badge kind">${esc(trace.requirement.type || "requirement")}</span></p>` : ""}
        <div class="sect"><div class="st">验收标准（${trace.acceptance.length}）</div>
          ${trace.acceptance.length ? `<ul class="claim-list">${trace.acceptance.map((row) => `<li><span class="mono">${esc(row.id || "—")}</span>
            <span>${esc(detailText(row.criterion || row.criteria || row.text || row.check || ""))}</span>
            ${(row.verify || row.verification) ? `<span class="muted">验证：${esc(detailText(row.verify || row.verification))}</span>` : ""}</li>`).join("")}</ul>`
            : '<p class="muted">未提供：规格里没有绑定这条需求的验收项。</p>'}</div>
        <div class="sect"><div class="st">设计决定（${trace.decisions.length}）</div>
          ${trace.decisions.length ? `<ul class="claim-list">${trace.decisions.map((row) => `<li><span class="mono">${esc(row.id || "—")}</span>
            <span>${esc(detailText(row.choice || row.scope || ""))}</span></li>`).join("")}</ul>`
            : '<p class="muted">未提供：没有绑定这条需求的决策记录。</p>'}</div>
        <div class="sect"><div class="st">任务与证据（${trace.tasks.length}）</div>
          ${trace.tasks.length ? `<ul class="claim-list">${trace.tasks.map((row) => `<li><span class="mono">${esc(row.task_id)}</span>
            <span>${esc(row.name || "")}</span>${badge(row.status)}
            ${(row.evidence || []).length ? `<span class="muted">最新证据：${esc((row.evidence.at(-1).command || ""))} exit ${esc(row.evidence.at(-1).exit_code)}</span>` : '<span class="muted">无证据</span>'}</li>`).join("")}</ul>`
            : '<p class="muted">未提供：还没有任务引用这条需求。</p>'}</div>
      </div></div>`;
  })();
  const specVersions = ((getResult() || {}).history || {}).spec || [];
  const versionsText = specVersions.length > 1 ? ` · 版本 ${specVersions.map((v) => `v${v}`).join(" → ")}` : "";
  const exports = runId && !fullReplay() ? `<div class="row-actions">
      <a class="btn ghost" href="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=spec-md" download>导出规格 Markdown</a>
      <a class="btn ghost" href="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=spec-input" download>导出 JSON</a>
    </div>` : "";
  const specStatusText = SPEC_STATUS_LABEL[spec.status] || spec.status || "";
  const feedbackApplied = spec.status === "confirmed" && viewRunDetail()?.flow?.feedback?.id;
  const decisionsCard = collapsibleCard(
    "spec-decisions",
    "关键决策",
    spec.decisions,
    row => (row.id ? `<span class="mono acc-id">${esc(row.id)}</span>` : "")
      + (row.satisfies ? enumBadge(row.satisfies) : "")
      + (row.cost_days != null ? `<span class="badge kind">${esc(row.cost_days)} 天</span>` : "")
      + `<span class="acc-preview">${esc(panClip(row.choice || row.scope || "", 56))}</span>`
      + (row.requirement_ids?.length ? `<span class="badge tone-slate acc-tail">${esc(row.requirement_ids.join(", "))}</span>` : ""),
    row => detailFields([
      ["决策编号", row.id],
      ["范围", row.scope],
      ["决策内容", quoteVal(row.choice || row.text)],
      ["理由", row.reason],
      ...(row.satisfies ? [["满足程度", htmlVal(enumBadge(row.satisfies))]] : []),
      ...(row.cost_days != null ? [["预估工期", `${row.cost_days} 天`]] : []),
      ["关联需求", row.requirement_ids],
      ...(row.draft_ids?.length ? [["来源草案", row.draft_ids]] : []),
      ...(row.claim_ids?.length ? [["关联主张", row.claim_ids]] : []),
    ]),
    "无关键决策记录"
  );
  const notAdoptedCard = collapsibleCard(
    "spec-not-adopted",
    "未采纳意见",
    spec.not_adopted,
    row => typeof row === "string"
      ? `<span class="acc-preview">${esc(panClip(row, 68))}</span>`
      : `<span class="mono acc-id">${esc(detailText(row.id || row.claim || row.claim_id || "未采纳"))}</span>`
        + `<span class="acc-preview">${esc(panClip(row.reason || row.text || row.item || "", 60))}</span>`,
    row => typeof row === "string"
      ? `<div class="field-quote">${esc(row)}</div>`
      : detailFields([
          ["主张 / 意见", row.claim || row.claim_id || row.text || row.item],
          ["未采纳原因", quoteVal(row.reason)],
        ]),
    "无未采纳记录"
  );
  const escalationCard = escalation ? `<div class="card prd-card escalation-card" data-escalation-card="1"><h4>${icon("alert")}待人工决策 · ${esc(escalation.id)}（${esc(escalation.type || "")}）</h4>
      <p>${esc(escalation.question || "")}</p>
      ${Array.isArray(escalation.background) && escalation.background.length ? `<ul class="claim-list">${escalation.background.map((b) => `<li><span>${esc(b)}</span></li>`).join("")}</ul>` : ""}
      <div class="row-actions">${scheduleConflict ? (escalation.options || []).map((row) => `<button class="btn ${row.key === escalation.recommended ? "primary" : "ghost"}" data-answer="${esc(row.key)}">${esc(row.key)} · ${esc(row.label || row.text || "")}</button>`).join("") : ""}
      ${affectedReqs.map((rid) => `<button class="btn primary" data-edit-item="${esc(rid)}">自定义修订需求 ${esc(rid)}</button>`).join("")}</div>
      ${!scheduleConflict ? `<p class="muted">这是范围/价值冲突：A/B/C 选项不能直接提交，请点「自定义修订需求 ${esc(affectedReqs[0] || "")}」修改需求原文，保存后系统会升版并重新审查。</p>` : ""}</div>` : "";
  return `<div class="page">
    ${pageHero("设计规格", `${spec.spec_id || spec.id || ""} v${spec.version || ""} · ${modules.length} 个模块 · ${specStatusText}${versionsText}`, exports)}
    ${feedbackApplied ? `<div class="gate-banner confirmed" role="status">${icon("check")}<span><b>修改成功</b> · 人工建议已通过门禁，当前显示规格 v${esc(spec.version)}</span></div>` : ""}
    ${resumeBanner}
    ${specGateBanner(true, { showConfirmed: true })}
    <div class="stage-layout">
      <div class="stage-main">
        ${escalationCard}
        ${specPreview}
        ${stageDataCard("整体架构", `<p class="stage-prose">${esc(detailText(spec.architecture))}</p>`)}
        ${stageDataCard("自审查明细", auditDetails({ collapsible: true, hasEscalation: Boolean(escalation) }))}
        <div class="card"><h4>${icon("box")}模块清单<span class="count">${modules.length} 个</span></h4><div class="stage-table-scroll"><table class="grid"><thead><tr><th>模块</th><th>名称</th><th>接口</th><th>估时</th><th>写路径</th><th>验收</th></tr></thead><tbody>${rows}</tbody></table></div></div>
        ${acceptanceCard}
        ${decisionsCard}
        ${notAdoptedCard}
        ${stageDataCard("明确非目标", detailList("范围边界", spec.non_goals, row =>
          typeof row === "string" ? esc(row) : detailFields([["事项", row.item || row.text || row.scope], ["原因", row.reason]]), "无非目标记录"))}
      </div>
      <aside class="stage-side">
        ${feedbackCard(runId, "spec", spec)}
        ${demandPack}
        ${signatureLine}
        ${traceCard}
        ${(spec.open_items || []).length ? `<div class="card"><h4>${icon("alert")}未决项<span class="count">${spec.open_items.length}</span></h4>
          <ul class="claim-list">${spec.open_items.map((o) => `<li><span class="mono">${esc(o.id || "")}</span><span>${esc(o.question || "")}</span>${o.blocking ? `<span class="badge sev-blocking">阻断</span>` : `<span class="badge sev-minor">非阻断</span>`}</li>`).join("")}</ul></div>` : ""}
      </aside>
    </div>
  </div>`;
}

function arrangeTabs(active) {
  const coverage = active === "coverage";
  return `<div class="view-switch" role="tablist" aria-label="任务编排视图">
    <button type="button" class="view-switch-btn${active === "plan" ? " on" : ""}" role="tab" aria-selected="${active === "plan"}" data-stage="plan" data-plan-view="tasks">${icon("list")}任务列表</button>
    <button type="button" class="view-switch-btn${active === "graph" ? " on" : ""}" role="tab" aria-selected="${active === "graph"}" data-stage="graph">${icon("git-branch")}依赖图</button>
    <button type="button" class="view-switch-btn${coverage ? " on" : ""}" role="tab" aria-selected="${coverage}" data-plan-view="coverage">${icon("target")}需求覆盖</button>
  </div>`;
}
function requirementCoverageView() {
  const res = getResult() || {};
  const snap = viewRunDetail()?.snapshot ?? res.snapshot ?? {};
  const spec = currentSpecOf() || {};
  const requirements = (snap.items || []).filter((item) => item.type === "requirement");
  const constraints = (snap.items || []).filter((item) => item.type === "constraint");
  const opens = (snap.items || []).filter((item) => item.type === "open");
  const allTasks = tasks();
  const decisions = Array.isArray(spec.decisions) ? spec.decisions : [];
  const mapping = Array.isArray(spec.mapping) ? spec.mapping : [];
  const acceptance = Array.isArray(spec.acceptance) ? spec.acceptance : [];
  const byReq = (pairs) => {
    const map = new Map();
    for (const [reqId, value] of pairs) {
      if (!reqId || !value) continue;
      if (!map.has(reqId)) map.set(reqId, []);
      map.get(reqId).push(value);
    }
    return map;
  };
  const decisionMap = byReq(decisions.flatMap((d) => (d.requirement_ids || []).map((rid) => [rid, d.id])));
  const moduleMap = byReq(mapping.flatMap((row) => (row.module_ids || []).map((mid) => [row.requirement_id, mid])));
  const acceptanceMap = byReq(acceptance.flatMap((row) => {
    const ids = [row.requirement_id, ...(row.requirement_ids || [])].filter(Boolean);
    return ids.map((rid) => [rid, row.id]);
  }));
  const taskMap = byReq(allTasks.flatMap((t) => (t.requirement_refs || []).map((rid) => [rid, t])));
  const traceOf = (req) => ({
    linked: taskMap.get(req.id) || [],
    decisions: decisionMap.get(req.id) || [],
    modules: moduleMap.get(req.id) || [],
    acceptance: acceptanceMap.get(req.id) || [],
  });
  const traced = requirements.filter((req) => {
    const t = traceOf(req);
    return t.linked.length || t.decisions.length || t.modules.length || t.acceptance.length;
  });
  const untracedList = requirements.filter((req) => !traced.includes(req));
  const rowHtml = (req) => {
    const t = traceOf(req);
    const stateBadge = t.linked.length
      ? '<span class="badge passed">任务已引用</span>'
      : '<span class="badge kind">规格已承接</span>';
    const specTrace = [
      ...(t.decisions.length ? [`<span class="coverage-trace"><b>决策</b>${t.decisions.map((id) => `<span class="badge kind">${esc(id)}</span>`).join(" ")}</span>`] : []),
      ...(t.modules.length ? [`<span class="coverage-trace"><b>模块</b>${t.modules.map((id) => `<span class="badge kind">${esc(id)}</span>`).join(" ")}</span>`] : []),
      ...(t.acceptance.length ? [`<span class="coverage-trace"><b>验收</b>${t.acceptance.map((id) => `<span class="badge kind">${esc(id)}</span>`).join(" ")}</span>`] : []),
    ].join("") || '<span class="muted">—</span>';
    return `<tr>
      <td class="mono">${esc(req.id)}</td>
      <td>${esc(detailText(req.text))}</td>
      <td>${specTrace}</td>
      <td>${t.linked.length ? t.linked.map((task) => `<button class="btn ghost small" data-task-row="${esc(task.task_id)}">${esc(task.task_id)} ${esc(task.name)}</button>`).join(" ") : '<span class="muted">—</span>'}</td>
      <td>${stateBadge}${t.linked.length ? ` ${t.linked.map((task) => badge(task.status)).join(" ")}` : ""}</td>
    </tr>`;
  };
  const rows = traced.map(rowHtml).join("");
  const unlinkedTasks = allTasks.filter((t) => !(t.requirement_refs || []).length);
  const taskCovered = requirements.filter((req) => (taskMap.get(req.id) || []).length).length;
  const specOnly = traced.length - taskCovered;
  const untracedRows = untracedList.map((req) => `<li><span class="mono">${esc(req.id)}</span><span>${esc(detailText(req.text))}</span></li>`).join("");
  return `<div class="coverage-view">
    <div class="stat-strip">
      <span class="stat-chip">${icon("target")}需求条目 <b>${requirements.length}</b></span>
      <span class="stat-chip">${icon("check-circle")}已挂任务 <b>${taskCovered}</b></span>
      <span class="stat-chip">${icon("layers")}规格已承接（无直接任务） <b>${specOnly}</b></span>
      <span class="stat-chip">${icon("shield")}约束 <b>${constraints.length}</b> · 待澄清 <b>${opens.length}</b></span>
    </div>
    <section class="card"><h4>${icon("target")}需求 → 决策 / 模块 / 验收 → 任务追溯<span class="count">${traced.length} 条已挂接</span></h4>
      <p class="muted coverage-note">覆盖按「需求 → 规格决策/模块/验收 → 执行任务」的追溯链展示，不按条目数量直接折算通过率；没有直接任务的需求也可能已由规格决策或验收承接。信息抽取出的范围描述、重复裁决条目单独折叠，仅作核对，不等同于覆盖失败。</p>
      ${traced.length ? `<div class="stage-table-scroll"><table class="grid coverage-table"><thead><tr><th>需求</th><th>内容</th><th>规格承接</th><th>关联任务</th><th>追溯状态</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<p class="muted">${requirements.length ? "当前需求条目还没有挂接规格决策、模块或任务。" : "当前运行尚未提供需求快照，无法查看需求追溯。"}</p>`}
    </section>
    ${untracedList.length ? `<details class="card coverage-untraced"><summary>仅快照记录、未挂接规格或任务的条目（${untracedList.length} 条，供核对）</summary>
      <p class="muted coverage-note">这些条目来自讨论/澄清的自动抽取（如整体目标、范围描述或重复人工裁决），未进入规格映射或任务引用；按条目数不能判定覆盖失败。</p>
      <ul class="claim-list">${untracedRows}</ul>
    </details>` : ""}
    ${unlinkedTasks.length ? `<section class="card"><h4>${icon("alert")}未引用任何需求的任务<span class="count">${unlinkedTasks.length} 个</span></h4>
      <ul class="claim-list">${unlinkedTasks.map((t) => `<li><span class="mono">${esc(t.task_id)}</span><span>${esc(t.name)}</span>${badge(t.status)}</li>`).join("")}</ul></section>` : ""}
  </div>`;
}

function planFocusCard() {
  const p = viewState() || {};
  const all = tasks();
  const total = all.length;
  const failure = planFailureInfo();
  if (failure.failed) {
    const attempts = failure.attempts || [];
    const last = attempts.length ? attempts[attempts.length - 1] : null;
    const spec = currentSpecOf() || {};
    return `<section class="focus-card is-waiting plan-failed-card">
      <div class="focus-head">
        <div><p class="focus-eyebrow">关键观察</p>
          <h3>计划生成失败 <span class="badge failed">失败</span></h3>
          <p class="fail-reason">失败原因：${esc(failure.error || "任务计划校验未通过")}</p></div>
        ${S.mode === "live" ? '<button class="btn primary" type="button" data-recover-plan="1">从计划生成恢复</button>' : ""}
      </div>
      <div class="focus-facts">
        <div><span>已确认规格</span><b>${esc(spec.spec_id || "—")}${spec.version != null ? ` v${esc(spec.version)}` : ""}</b></div>
        <div><span>尝试次数</span><b>${attempts.length || 0}</b></div>
        <div><span>最近结果</span><b>${esc(last ? (last.status || "校验失败") : (failure.source === "client" ? "请求失败" : "校验失败"))}</b></div>
        <div><span>恢复范围</span><b>保留已确认规格，仅重跑计划生成</b></div>
      </div>
    </section>`;
  }
  if (!total) {
    const spec = currentSpecOf() || {};
    return `<section class="focus-card">
      <div class="focus-head"><div><p class="focus-eyebrow">关键观察</p>
        <h3>尚无有效任务计划</h3>
        <p class="muted">${spec.status === "confirmed" || (viewState() || {}).spec?.status === "confirmed"
          ? "规格已确认，等待生成任务计划" : "规格确认后才会生成任务计划"}</p></div></div>
    </section>`;
  }
  const done = all.filter((t) => t.status === "done").length;
  const running = all.filter((t) => ["running", "review"].includes(t.status)).length;
  const failed = all.filter((t) => ["failed", "blocked"].includes(t.status)).length;
  const pending = all.filter((t) => t.status === "pending").length;
  const percent = total ? Math.round((done / total) * 100) : 0;
  const waiting = p.waiting_on || null;
  const doneIds = new Set(all.filter((t) => t.status === "done").map((t) => t.task_id));
  const nextTasks = all.filter((t) => t.status === "pending"
    && (t.depends_on || []).every((dep) => doneIds.has(dep) || !all.some((row) => row.task_id === dep))).slice(0, 3);
  const review = p.plan_review;
  const issueCount = review && Array.isArray(review.issues) ? review.issues.length : 0;
  const reviewState = !review ? "未提供" : (issueCount ? (isPlanReviewHandled(p) ? `${issueCount} 项已处理` : `${issueCount} 项待处理`) : "无问题");
  const focusTask = waiting?.object_id ? taskById(waiting.object_id) : all.find((t) => ["running", "review"].includes(t.status));
  return `<section class="focus-card">
    <div class="focus-head">
      <div><p class="focus-eyebrow">关键观察</p>
        <h3>${done}/${total} 个任务完成 <span class="badge ${percent === 100 ? "done" : "running"}">${percent}%</span></h3></div>
      <div class="focus-mini"><span>${icon("play")}进行中 <b>${running}</b></span><span>${icon("alert")}失败/阻塞 <b>${failed}</b></span><span>${icon("clock")}待开始 <b>${pending}</b></span></div>
    </div>
    <div class="focus-progress"><i style="width:${percent}%"></i></div>
    <div class="focus-facts">
      <div><span>当前焦点</span><b>${focusTask ? `${esc(focusTask.task_id)} ${esc(focusTask.name)} · ${esc((STATUS[focusTask.status] || {}).text || focusTask.status)}` : "暂无进行中任务"}</b></div>
      <div><span>人工门</span><b>${waiting ? `${esc(humanGateTitle(waiting.gate_type))} · ${esc(waiting.object_id || "")}` : "无"}</b></div>
      <div><span>下一步可执行</span><b>${nextTasks.length ? nextTasks.map((t) => esc(t.task_id)).join(" / ") : (percent === 100 ? "全部完成" : "等待上游完成")}</b></div>
      <div><span>计划评审</span><b>${esc(reviewState)}</b></div>
    </div>
  </section>`;
}

function executionFocusCard(files, counts, evidenceDone) {
  const p = viewState() || {};
  const all = tasks();
  const total = all.length;
  if (!total) {
    const failure = planFailureInfo();
    return `<section class="focus-card">
      <div class="focus-head"><div><p class="focus-eyebrow">执行观察</p>
        <h3>尚无有效任务计划</h3>
        <p class="fail-reason">${failure.failed ? `计划生成失败：${esc(failure.error || "需从计划生成恢复")}` : "计划审批通过后才会开始执行任务"}</p></div>
        ${failure.failed && S.mode === "live" ? '<button class="btn primary" type="button" data-recover-plan="1">从计划生成恢复</button>' : ""}
      </div>
    </section>`;
  }
  const done = counts.done || 0;
  const percent = total ? Math.round((done / total) * 100) : 0;
  const waiting = p.waiting_on || null;
  const focusTask = waiting?.object_id ? taskById(waiting.object_id) : (all.find((t) => t.status === "running") || all.find((t) => t.status === "review"));
  const failedTasks = all.filter((t) => ["failed", "blocked"].includes(t.status));
  const nextPending = all.filter((t) => t.status === "pending").slice(0, 3);
  const allEvs = viewEvents();
  const iterStartSeq = Number(p.iteration_start_seq || 0);
  const evs = iterStartSeq > 1 ? allEvs.filter((e) => Number(e.seq || 0) >= iterStartSeq) : allEvs;
  const lastReadyIdx = Math.max(
    evs.map((e) => e.action).lastIndexOf("scaffold_ready"),
    evs.map((e) => e.action).lastIndexOf("task_dispatched")
  );
  const recentScaffoldDiag = evs
    .slice(lastReadyIdx + 1)
    .filter((e) => ["profile_validation_failed", "scaffold_failed"].includes(e.action) && e.detail)
    .slice(-1)[0] || null;
  const diagLabel = waiting?.gate_type === "scaffold_failed"
    ? formatEventAction("scaffold_failed")
    : (recentScaffoldDiag ? formatEventAction(recentScaffoldDiag.action) : "");
  const diagDetail = waiting?.gate_type === "scaffold_failed"
    ? String(waiting.detail || waiting.reason || recentScaffoldDiag?.detail || "").trim()
    : String(recentScaffoldDiag?.detail || "").trim();
  return `<section class="focus-card${waiting ? " is-waiting" : ""}">
    <div class="focus-head">
      <div><p class="focus-eyebrow">执行观察</p>
        <h3>${done}/${total} 个任务已完成 <span class="badge ${percent === 100 ? "done" : "running"}">${percent}%</span></h3></div>
      <div class="focus-mini"><span>${icon("refresh")}执行中 <b>${counts.running || 0}</b></span><span>${icon("alert")}失败 <b>${counts.failed || 0}</b></span><span>${icon("shield")}证据通过 <b>${evidenceDone}</b></span><span>${icon("package")}产物 <b>${files.length}</b></span></div>
    </div>
    <div class="focus-progress"><i style="width:${percent}%"></i></div>
    <div class="focus-facts">
      <div><span>当前焦点</span><b>${focusTask ? `${esc(focusTask.task_id)} ${esc(focusTask.name)} · ${esc((STATUS[focusTask.status] || {}).text || focusTask.status)}` : (waiting ? `${esc(humanGateTitle(waiting.gate_type))} · ${esc(waiting.object_id || "")}` : "暂无进行中任务")}</b></div>
      <div><span>人工门</span><b>${waiting ? `${esc(humanGateTitle(waiting.gate_type))} · ${esc(waiting.object_id || "")}` : "无"}</b></div>
      <div><span>失败任务</span><b>${failedTasks.length ? failedTasks.map((t) => esc(t.task_id)).join(" / ") : "无"}</b></div>
      <div><span>下一步</span><b>${nextPending.length ? nextPending.map((t) => esc(t.task_id)).join(" / ") : (percent === 100 ? "可前往交付验收" : "等待调度")}</b></div>
    </div>
    ${diagDetail ? `<div class="focus-diag" data-scaffold-diagnostic="1"><b>${esc(diagLabel)}</b>：${esc(diagDetail)}</div>` : ""}
  </section>`;
}

function pagePlan() {
  const p = viewState() || {};
  if (S.planView === "coverage") {
    return `<div class="page">
      ${pageHero("任务计划", p.plan_id ? `${p.plan_id} v${p.plan_version || ""} · 需求覆盖` : "需求与任务覆盖关系", arrangementButtons())}
      ${arrangeTabs("coverage")}
      ${requirementCoverageView()}
    </div>`;
  }
  const rows = tasks().map((t) => `
    <tr class="clickable" data-task-row="${esc(t.task_id)}" tabindex="0">
      <td class="mono">${esc(t.task_id)}</td><td><b>${esc(t.name)}</b></td>
      <td>${badge(t.status)}</td><td class="mono">${esc(t.kind || "code")}</td>
      <td class="mono">${esc((t.depends_on || []).join(", ") || "—")}</td>
      <td class="mono">${t.estimate_days != null ? esc(t.estimate_days) + " 天" : "—"}</td>
      <td class="mono">${(t.acceptance_items || []).length} 项</td></tr>`).join("");
  const review = p.plan_review;
  const issues = review && Array.isArray(review.issues) ? review.issues : [];
  const issueRows = issues.map((i) => `<li><span class="mono">${esc(i.code)}</span>${i.severity ? severityBadge(i.severity) : ""}${i.task_id ? `<span class="mono">${esc(i.task_id)}</span>` : ""}<span>${esc(i.message || "")}</span></li>`).join("");
  const failure = planFailureInfo();
  return `<div class="page">
    ${pageHero("任务计划", failure.failed
      ? "计划生成失败，可从计划生成恢复"
      : (p.plan_id
        ? `${p.plan_id} v${p.plan_version || ""} · ${tasks().length} 个任务`
        : "还没有计划：先导入规格或提交需求"), arrangementButtons())}
    ${arrangeTabs("plan")}
    ${failure.failed ? `<div class="gate-banner">${icon("alert")}<span><b>计划生成失败</b> · ${esc(failure.error || "任务计划校验未通过")}</span>${S.mode === "live" ? '<button class="btn primary small" type="button" data-recover-plan="1">从计划生成恢复</button>' : ""}</div>` : ""}
    ${planFocusCard()}
    <div class="stage-layout">
      <div class="stage-main">
        <div class="card"><h4>${icon("list")}任务清单<span class="count">${tasks().length} 个</span></h4><div class="stage-table-scroll"><table class="grid"><thead><tr><th>ID</th><th>任务</th><th>状态</th><th>kind</th><th>依赖</th><th>估时</th><th>验收</th></tr></thead><tbody>${rows || "<tr><td colspan=7 class=muted>没有任务</td></tr>"}</tbody></table></div></div>
      </div>
      <aside class="stage-side">
        ${p.analysis_summary || p.analysis ? stageDataCard("AI 拆解与依赖分析说明",
          `<p class="stage-prose">${esc(detailText(p.analysis_summary || p.analysis))}</p>`) : ""}
        ${issues.length ? `<div class="card"><h4>${icon("alert")}计划评审 <span class="pill ${isPlanReviewHandled(p) ? "done" : "waiting"}">${planReviewText(p, issues.length)}</span></h4><ul class="claim-list">${issueRows}</ul></div>` : ""}
      </aside>
    </div>
  </div>`;
}

function commandEvidenceDetail(entry) {
  return `<div class="command-evidence">
    ${detailFields([["产物编号", entry.artifact_id], ["命令", entry.command], ["退出码", entry.exit_code],
      ["耗时（ms）", entry.duration_ms], ["环境", entry.environment], ["SHA-256", entry.content_hash]])}
    <b>命令输出尾段</b><pre>${esc(entry.stdout_tail === "" ? "无输出" : detailText(entry.stdout_tail))}</pre>
  </div>`;
}

function showExecutionRisk() {
  const p = viewState();
  return progressStats().risky && (p.done > 0 || tasks().some(t => t.status === "done")
    || ["acceptance", "delivery"].includes(p.phase) || p.waiting_on?.gate_type?.startsWith("t_acc_")
    || ["delivery_pending", "completed", "blocked", "aborted", "error"].includes(p.status));
}

function executionViewTabs(active) {
  const tab = active || (S.execView || "board");
  const items = [["board", "任务看板", "layers"], ["list", "任务列表", "list"], ["events", "事件日志", "activity"]];
  return `<div class="view-switch" role="tablist" aria-label="执行监控视图">
    ${items.map(([key, label, ic]) => `<button type="button" class="view-switch-btn${tab === key ? " on" : ""}" role="tab" aria-selected="${tab === key}" data-exec-view="${key}">${icon(ic)}${label}</button>`).join("")}
  </div>`;
}
function executionBoardCard(t) {
  const ev = t.evidence?.at(-1);
  const failedReason = t.status === "failed" || t.status === "blocked" ? (latestEvidenceText(t) || t.last_error || "") : "";
  const progress = ev ? `${evidenceKind(ev)} · ${ev.exit_code != null ? "exit " + ev.exit_code : "进行中"}` : (t.status === "running" ? "正在执行" : "尚无执行证据");
  return `<article class="board-task-card" data-board-task="${esc(t.task_id)}">
    <header>${badge(t.status)}<span class="mono">${esc(t.task_id)}</span><span class="muted">${esc(t.suggested_role || t.kind || "")}</span></header>
    <b>${esc(t.name)}</b>
    <p class="muted">${esc(progress)}</p>
    ${failedReason ? `<p class="board-fail">${esc(String(failedReason).slice(0, 110))}</p>` : ""}
  </article>`;
}
function renderExecutionBoard() {
  const host = $("#view-board");
  const all = tasks();
  const columns = [
    { key: "pending", title: "待执行", hint: "尚未开始的任务" },
    { key: "running", title: "执行中", hint: "正在执行的任务" },
    { key: "attention", title: "需要处理", hint: "失败、阻塞、待复核或等待人工", match: (t) => ["failed", "blocked", "review"].includes(t.status) || ((viewState()?.waiting_on?.object_id === t.task_id)) },
    { key: "done", title: "已完成", hint: "已完成或已跳过", match: (t) => ["done", "skipped"].includes(t.status) },
  ];
  const html = `<div class="page execution-board-page">
    ${executionViewTabs("board")}
    ${executionFocusCard(deliveryWorkspaceFiles(), taskStatusCounts(), all.filter((t) => t.evidence?.length && evidenceState(t.evidence) === "passed").length)}
    <div class="task-board">
      ${columns.map((col) => {
        const rows = all.filter((t) => {
          if (col.match) return col.match(t);
          if (col.key === "pending") return t.status === "pending";
          if (col.key === "running") return t.status === "running";
          return false;
        });
        return `<section class="board-column ${col.key}">
          <header><b>${esc(col.title)}</b><span class="count">${rows.length}</span><small>${esc(col.hint)}</small></header>
          <div class="board-column-body">${rows.length ? rows.map(executionBoardCard).join("") : '<p class="muted board-empty">暂无任务</p>'}</div>
        </section>`;
      }).join("")}
    </div>
  </div>`;
  if (!setHTMLIfChanged(host, html)) return;
  host.querySelectorAll("[data-board-task]").forEach((card) => card.addEventListener("click", () => selectTask(card.dataset.boardTask)));
}
function pageExecutionEvents() {
  const all = viewEvents();
  const taskFilter = S.eventTaskFilter || "";
  const typeFilter = S.eventTypeFilter || "";
  const types = [...new Set(all.map((e) => e.action || e.type || "").filter(Boolean))].slice(0, 60);
  const taskIds = [...new Set(all.map((e) => e.object_id || "").filter(Boolean))].slice(0, 80);
  const filtered = all.filter((e) => (!taskFilter || e.object_id === taskFilter) && (!typeFilter || (e.action || e.type) === typeFilter));
  const visible = filtered.slice(-200).reverse();
  return `<div class="page execution-events-page">
    ${pageHero("执行与产物", `${filtered.length} 条事件 · 最多显示最近 200 条`)}
    ${executionViewTabs("events")}
    <div class="card event-log-card">
      <div class="event-filters">
        <label>任务 / 对象<select data-event-filter="task"><option value="">全部</option>${taskIds.map((id) => `<option value="${esc(id)}" ${taskFilter === id ? "selected" : ""}>${esc(id)}</option>`).join("")}</select></label>
        <label>事件类型<select data-event-filter="type"><option value="">全部</option>${types.map((type) => `<option value="${esc(type)}" ${typeFilter === type ? "selected" : ""}>${esc(formatEventAction(type))}</option>`).join("")}</select></label>
        <label class="inline-check"><input type="checkbox" data-event-follow ${S.eventFollow ? "checked" : ""} /> 跟随最新</label>
      </div>
      ${visible.length ? `<div class="event-log-scroll"><ul class="event-log-list">${visible.map((e) => `<li>
        <span class="mono">#${esc(e.seq ?? "—")}</span><span class="mono">${esc(e.ts ? fmtClock(e.ts) : "—")}</span>
        <span class="badge kind">${esc(formatEventAction(e.action || e.type || "事件"))}</span>
        ${e.object_id ? `<span class="disc-id">${esc(e.object_id)}</span>` : ""}
        <span class="event-detail">${esc(e.detail || e.summary || "")}</span></li>`).join("")}</ul></div>`
        : `<p class="muted">没有符合筛选条件的事件。</p>`}
    </div>
  </div>`;
}

function pageExecution() {
  if (S.execView === "events") return pageExecutionEvents();
  const rows = tasks().map((t) => {
    const ev = t.evidence?.at(-1);
    const kind = ev ? (ev.command || "").startsWith("codegen") ? "已生成" : (ev.command === "manual" ? "人工" : "命令") : "无";
    const codePath = ev && ev.stdout_tail ? (ev.stdout_tail.match(/^CODEGEN\s+(\S+)/) || [])[1] : "";
    const ops = [];
    if (S.mode === "live" && ["pending", "running"].includes(t.status)) {
      const paused = (viewState()?.paused_tasks || []).includes(t.task_id);
      ops.push(`<button class="btn ghost small" data-task-op="${paused ? "resume" : "pause"}" data-task-id="${esc(t.task_id)}">${paused ? "恢复" : "暂停"}</button>`);
    }
    const waiting = (viewState() || {}).waiting_on || null;
    const isTaskRecheckGate = Boolean(waiting && isRecheckGateType(waiting.gate_type) && waiting.object_id === t.task_id);
    if (isTaskRecheckGate) {
      if (S.mode === "live") ops.push(recheckGateButtons(waiting, true));
    } else if (S.mode === "live" && isTaskExecutionGate(waiting, t.task_id)) {
      ops.push(
        `<button class="btn primary small" data-task-op="approve" data-task-id="${esc(t.task_id)}">批准放行</button>`,
        `<button class="btn ghost small" data-task-op="return" data-task-id="${esc(t.task_id)}">退回</button>`,
        `<button class="btn ghost small" data-task-op="skip" data-task-id="${esc(t.task_id)}">跳过</button>`
      );
    } else if (t.status === "failed") {
      ops.push(S.retryingTask === t.task_id
        ? `<span class="badge blocked" data-retrying="${esc(t.task_id)}">正在返修…</span>`
        : `<button class="btn ghost small" data-task-op="retry" data-task-id="${esc(t.task_id)}">重试</button>`);
    }
    const instanceDone = ["completed", "blocked", "aborted"].includes((viewState() || {}).status);
    if (["done", "failed", "blocked", "skipped"].includes(t.status)) {
      ops.push(`<button class="btn ghost small${instanceDone ? " is-disabled" : ""}" data-reopen="${esc(t.task_id)}"
        title="${instanceDone ? "实例已交付，返工请重新发起运行" : "回到 pending 重新执行"}">重新打开</button>`);
    }
    const acceptanceCount = Array.isArray(t.acceptance_items) ? t.acceptance_items.length : 0;
    const evState = evidenceState(t.evidence || []);
    const evidenceLabel = ev
      ? `<span class="badge ${evState === "passed" ? "passed" : evState === "failed" ? "failed" : "unverified"}">${evidenceBadge(ev)}</span>`
      : '<span class="badge unverified">暂无证据</span>';
    return `<div class="exec-item"><div class="exec-row clickable" data-task-row="${esc(t.task_id)}" tabindex="0">
      ${badge(t.status)}
      <div class="exec-main"><b>${esc(t.task_id)} ${esc(t.name)}</b>
        <span>${esc(t.kind || "code")} 任务 · ${esc(kind)} · ${ev && ev.exit_code != null ? "exit " + ev.exit_code : "—"} · ${ev && ev.duration_ms != null ? ev.duration_ms + " ms" : "无耗时"}${acceptanceCount ? " · " + acceptanceCount + " 项验收" : ""}</span></div>
      ${evidenceLabel}
      ${codePath ? `<button class="btn ghost small" data-file="${esc(codePath)}">查看代码</button>` : ""}
      ${ops.join("")}
    </div>
    ${ev && (ev.command != null || ev.stdout_tail != null) ?
      pageDetails("execution-evidence-" + t.task_id, "查看最新命令与输出", commandEvidenceDetail(ev)) : ""}
    </div>`;
  }).join("");
  if (S.mode === "live" && !S.workspaceLoaded) loadWorkspace();
  const files = fullReplay() ? [] : ((S.workspace && S.workspace.files) || []);
  const stall = computeExecutionStall(viewState());
  const stallBanner = stall
    ? `<div class="gate-banner stall-banner" role="alert" data-stall-banner>${icon("alert")}<span data-stall-banner-text>${esc(executionStallMessage(stall))}</span></div>`
    : "";
  const rootDir = deliveryWorkspaceRoot();
  const counts = { done: 0, running: 0, failed: 0, blocked: 0, pending: 0, skipped: 0 };
  for (const t of tasks()) counts[t.status] = (counts[t.status] || 0) + 1;
  const evidenceDone = tasks().filter((t) => t.evidence?.length && evidenceState(t.evidence) === "passed").length;
  const passRate = tasks().length ? Math.round((counts.done || 0) / tasks().length * 100) : 0;
  return `<div class="page">
    ${pageHero("执行与产物", `${tasks().filter((t) => t.status === "done").length}/${tasks().length} 完成 · 产物 ${files.length} 个`, "")}
    ${executionViewTabs("list")}
    ${stallBanner}
    ${baselineApprovalCard()}
    ${S.retryError ? `<div class="gate-banner risk-banner" data-retry-error>${icon("alert")}<span>${esc(S.retryError)}</span></div>` : ""}
    ${S.retryingTask ? `<div class="gate-banner"><span>正在返修：<b>${esc(S.retryingTask)}</b> 已重新入队，等待执行结果…</span></div>` : ""}
    ${executionFocusCard(files, counts, evidenceDone)}
    ${statsChips()}
    ${showExecutionRisk() ? `<div class="gate-banner risk-banner">${icon("alert")}
      <span>交付前注意：${esc(deliveryRiskText() || "存在未验证项")}。确认交付前会要求二次确认。</span></div>` : ""}
    <div class="stage-layout">
      <div class="stage-main">
        <div class="card"><h4>${icon("play")}执行任务<span class="count">${tasks().length} 个</span></h4><div class="exec-list">${rows || "<p class=muted>还没有任务</p>"}</div></div>
      </div>
      <aside class="stage-side">
        ${deliveryFilesCard(files, rootDir)}
        <div class="card"><h4>${icon("clock")}最近事件</h4>
          <ul class="claim-list">${viewEvents().slice(-10).reverse().map((e) => `<li><span class="mono">#${e.seq}</span><span>${esc(formatEventAction(e.action))} · ${esc(e.detail || "")}</span></li>`).join("") || '<li class="muted">还没有事件</li>'}</ul>
        </div>
      </aside>
    </div>
  </div>`;
}

function isDeliveryReplay() {
  return S.mode === "replay" || Boolean(fullReplay());
}

function deliveryWorkspaceFiles() {
  if (isDeliveryReplay()) return [];
  if (S.workspace && Array.isArray(S.workspace.files)) return S.workspace.files;
  if (S.beta && Array.isArray(S.beta.files)) return S.beta.files;
  return [];
}

function deliveryWorkspaceRoot() {
  if (isDeliveryReplay()) return "";
  const raw = S.workspaceRoot || S.workspace?.root_dir || S.beta?.rootDir || "";
  return typeof raw === "string" ? raw.trim() : "";
}

function findWorkspaceFile(files, candidates) {
  const norm = (p) => String(p || "").replace(/\\/g, "/").replace(/^\.\//, "");
  for (const cand of candidates) {
    const target = norm(cand);
    if (!target) continue;
    const exact = files.find((row) => norm(row?.path) === target);
    if (exact) return exact.path;
    const lower = target.toLowerCase();
    const insensitive = files.find((row) => norm(row?.path).toLowerCase() === lower);
    if (insensitive) return insensitive.path;
  }
  return "";
}

function deliveryQuickRunCommand(manifest, rootDir, entryPath) {
  const examples = Array.isArray(manifest?.entrypoint?.usage_examples)
    ? manifest.entrypoint.usage_examples : [];
  const firstExample = examples.find((row) => typeof row === "string" && row.trim());
  const rawStart = manifest?.entrypoint?.start_command;
  const startCmd = Array.isArray(rawStart)
    ? rawStart.filter(Boolean).join(" ").trim()
    : (typeof rawStart === "string" ? rawStart.trim() : "");
  const fallbackCmd = entryPath && /\.py$/i.test(entryPath) ? `python ${entryPath}` : "python main.py";
  const baseCmd = (firstExample ? firstExample.trim() : "") || startCmd || fallbackCmd;
  if (!rootDir) return baseCmd;
  const rootText = String(rootDir);
  const safeRoot = rootText.replace(/"/g, '\\"');
  const isWindowsPath = /^[A-Za-z]:[\\/]/.test(rootText) || rootText.includes("\\");
  return isWindowsPath ? `cd "${safeRoot}"; ${baseCmd}` : `cd "${safeRoot}" && ${baseCmd}`;
}

function fileKindLabel(path) {
  const name = String(path || "").toLowerCase();
  if (name.endsWith("readme.md")) return { label: "说明文档", icon: "book", cls: "tone-slate" };
  if (name.endsWith("app_manifest.json") || name.endsWith("manifest.json")) return { label: "清单", icon: "prd", cls: "tone-green" };
  if (name.endsWith(".json")) return { label: "数据", icon: "file", cls: "tone-slate" };
  if (name.endsWith(".md")) return { label: "文档", icon: "book", cls: "tone-slate" };
  if (name.endsWith(".py") || name.endsWith(".js") || name.endsWith(".ts") || name.endsWith(".html") || name.endsWith(".css")) return { label: "代码", icon: "code", cls: "tone-indigo" };
  if (name.endsWith(".txt") || name.endsWith(".lock") || name.endsWith(".toml") || name.endsWith(".yaml") || name.endsWith(".yml")) return { label: "配置/文本", icon: "file", cls: "tone-slate" };
  return { label: "文件", icon: "file", cls: "tone-slate" };
}

function deliveryFilesCard(files, rootDir) {
  const replay = isDeliveryReplay();
  const rows = (files || []).map((row) => {
    const meta = fileKindLabel(row.path);
    return `<tr>
      <td><div class="file-main"><b title="${esc(row.path)}">${esc(row.path)}</b><span>${esc(meta.label)} · ${Number(row.size || 0).toLocaleString()} 字节</span></div></td>
      <td class="mono">${Number(row.size || 0).toLocaleString()} B</td>
      <td><div class="file-actions">
        <button type="button" class="btn ghost small" data-file="${esc(row.path)}">${icon("search")}在线预览</button>
        <button type="button" class="btn ghost small" data-download-file="${esc(row.path)}" ${replay ? "disabled" : ""}>${icon("download")}下载文件</button>
      </div></td>
    </tr>`;
  }).join("");
  const wsRun = S.workspace?.instance_id || S.workspace?.run_id || "";
  const currentRun = viewState()?.instance_id || "";
  const runMismatch = Boolean(wsRun && currentRun && wsRun !== currentRun);
  return `<section class="card delivery-center-card" data-delivery-files>
    <h4>${icon("package")}成品文件预览与下载<span class="count">${(files || []).length} 个文件</span>
      ${wsRun ? `<span class="badge kind" title="工作区产物所属运行">本次运行 ${esc(wsRun)}</span>` : ""}
      ${!replay && files && files.length ? `<span style="margin-left:auto"><a class="btn primary small" href="/api/workspace/download" download data-download-zip="1">${icon("download")}下载全部 (.zip)</a></span>` : ""}</h4>
    ${runMismatch ? `<div class="gate-banner risk-banner">${icon("alert")}<span>工作区产物属于运行 ${esc(wsRun)}，与当前运行 ${esc(currentRun)} 不一致，请先回到对应运行再下载或运行。</span></div>` : ""}
    ${files && files.length
      ? `<div class="stage-table-scroll"><table class="grid delivery-file-table"><thead><tr><th>文件</th><th>大小</th><th style="text-align:right">预览 / 下载</th></tr></thead><tbody>${rows}</tbody></table></div>
         <p class="muted" style="margin:10px 0 0">在线预览用于核对文本内容；下载文件可单独保存。整包 ZIP 会排除运行日志与中间状态文件。</p>`
      : `<div class="empty-inline">
          <span class="disc-avatar" style="background:#F1F5F9;color:#64748B;width:38px;height:38px;border-radius:11px">${icon("package")}</span>
          <div><b>工作区里还没有本次运行生成的文件</b>
          <p class="muted">任务执行或代码生成完成后，产物会出现在这里，可在线预览、单独下载或打包下载。${rootDir ? `当前工作区：<span class="mono">${esc(rootDir)}</span>` : ""}</p></div>
        </div>`}
  </section>`;
}

function runExampleInput(example) {
  const text = String(example || "").trim();
  const match = text.match(/(?:^|\s)(?:main\.py|cli\.py|app\.py)(?:\s+(.*))?$/i);
  let rest = match ? (match[1] || "") : text;
  rest = rest.trim();
  if ((rest.startsWith('"') && rest.endsWith('"')) || (rest.startsWith("'") && rest.endsWith("'"))) {
    rest = rest.slice(1, -1);
  }
  return rest;
}
function projectRunCard(files, rootDir) {
  const manifest = S.beta?.manifest || null;
  const appType = String(manifest?.app_type || "").toLowerCase();
  const hasIndex = (files || []).some((row) => row.path === "index.html" || row.path === "static/index.html");
  const entryPath = findWorkspaceFile(files || [], [manifest?.entrypoint?.path, "main.py", "app.py", "index.html"]);
  const isWeb = hasIndex || ["web", "static", "frontend", "site", "http"].includes(appType);
  const examples = Array.isArray(manifest?.entrypoint?.usage_examples) ? manifest.entrypoint.usage_examples : [];
  const state = S.runPreview || { loading: false, result: null, error: "", input: "" };
  const result = state.result || null;
  const defaultInput = state.input || (examples.length ? runExampleInput(examples[0]) : "");
  const canRun = Boolean(files && files.length);
  const typeLabel = isWeb ? "Web 应用" : (appType === "cli" || entryPath ? "命令行程序" : "未识别运行方式");
  const webUrl = result?.kind === "web" && result.url ? result.url : "";
  const consoleText = result && result.kind !== "web"
    ? [result.stdout || "", result.stderr ? (result.stdout ? "\n[stderr]\n" : "") + result.stderr : ""].join("").trim()
    : "";
  return `<section class="card project-run-card" data-project-run>
    <h4>${icon("play")}运行与实测<span class="count">${esc(typeLabel)}</span></h4>
    <p class="muted" style="margin:-4px 0 10px">直接运行当前成品，用真实输入验证行为；运行失败或没有输出时也会保留退出码与错误信息。</p>
    ${!canRun ? `<p class="muted">当前工作区没有可运行的成品文件。完成任务并生成产物后，这里会出现启动入口。</p>` : isWeb ? `
      <div class="run-toolbar">
        <button type="button" class="btn primary" data-run-project="1" ${state.loading ? "disabled" : ""}>${icon("play")}${state.loading ? "正在启动…" : (webUrl ? "重新启动页面" : "启动并打开页面")}</button>
        ${webUrl ? `<a class="btn ghost" href="${esc(webUrl)}" target="_blank" rel="noopener">${icon("external-link")}新窗口打开</a><button type="button" class="btn ghost" data-stop-project="1">停止预览</button>` : ""}
      </div>
      ${webUrl ? `<div class="run-web-preview"><iframe src="${esc(webUrl)}" title="成品页面预览" loading="lazy"></iframe></div>` : ""}
      ${result && result.kind === "web" && !result.ok ? `<p class="run-error">${esc(result.message || "启动失败")}</p>` : ""}
    ` : `
      <div class="run-toolbar">
        <input id="projectRunInput" class="run-input" type="text" value="${esc(defaultInput)}" placeholder="输入程序参数或内容，例如：3 + 4" aria-label="程序输入" />
        <button type="button" class="btn primary" data-run-project="1" ${state.loading ? "disabled" : ""}>${icon("play")}${state.loading ? "运行中…" : "运行程序"}</button>
        ${entryPath ? `<button type="button" class="btn ghost small" data-file="${esc(entryPath)}" title="查看入口源码">查看入口代码</button>` : ""}
      </div>
      ${examples.length ? `<div class="run-examples"><span class="muted">试试：</span>${examples.slice(0, 6).map((example) => {
        const arg = runExampleInput(example);
        return `<button type="button" class="run-example" data-run-example="${esc(arg)}">${esc(arg || example)}</button>`;
      }).join("")}</div>` : ""}
      ${result && result.kind !== "web" ? `<div class="run-console">
        <div class="run-console-head">
          <span class="badge ${result.ok ? "passed" : "failed"}">${result.ok ? "运行成功" : "运行失败"}</span>
          <span class="mono">exit ${esc(result.exit_code ?? "—")}</span>
          <span class="muted">${esc(result.duration_ms ?? "—")} ms</span>
        </div>
        <pre class="run-console-output">${esc(consoleText || "（程序没有输出）")}</pre>
      </div>` : ""}
      ${entryPath || result?.command ? `<details class="run-details"><summary>启动命令与入口信息</summary>
        ${result?.command ? `<div class="copy-row"><code class="mono" data-copy-source>${esc(Array.isArray(result.command) ? result.command.join(" ") : result.command)}</code><button class="btn ghost small" data-copy="${esc(Array.isArray(result.command) ? result.command.join(" ") : result.command)}">复制命令</button></div>` : ""}
        ${entryPath ? `<p class="muted">入口文件：<span class="mono">${esc(entryPath)}</span></p>` : ""}
      </details>` : ""}
    `}
    ${state.error ? `<p class="run-error">运行失败：${esc(state.error)}</p>` : ""}
  </section>`;
}

function deliveryGuideCard() {
  const replay = isDeliveryReplay();
  if (!replay && !S.workspaceLoaded) loadWorkspace();
  const files = deliveryWorkspaceFiles();
  const rootDir = deliveryWorkspaceRoot();
  const manifest = replay ? null : (S.beta?.manifest || null);
  const readmePath = findWorkspaceFile(files, [manifest?.entrypoint?.readme_path, "README.md"]);
  const entryPath = findWorkspaceFile(files, [manifest?.entrypoint?.path, "main.py"]);
  const canDownload = !replay && files.length > 0;
  const disabledReason = replay
    ? "回放模式下只读，无法下载当前成品压缩包"
    : "当前工作区暂无可下载的成品文件";
  const downloadAction = canDownload
    ? `<a class="btn primary delivery-download-btn" href="/api/workspace/download" download data-download-zip="1">${icon("download")}下载成品压缩包 (.zip)</a>`
    : `<button type="button" class="btn primary delivery-download-btn" disabled title="${esc(disabledReason)}">${icon("download")}下载成品压缩包 (.zip)</button>`;
  const previewButtons = [
    readmePath ? `<button type="button" class="btn subtle" data-file="${esc(readmePath)}">${icon("file")}查看 README.md</button>` : "",
    entryPath ? `<button type="button" class="btn subtle" data-file="${esc(entryPath)}">${icon("code")}查看入口代码</button>` : "",
  ].filter(Boolean).join("");
  const showQuickRun = !replay && (files.length > 0 || !!manifest || !!rootDir);
  const quickRunCmd = showQuickRun ? deliveryQuickRunCommand(manifest, rootDir, entryPath) : "";
  const rawCheck = manifest?.functional_check?.command;
  const checkCmd = Array.isArray(rawCheck) ? rawCheck.join(" ") : (typeof rawCheck === "string" ? rawCheck.trim() : "");
  const fileCountBadge = !replay && files.length
    ? `<span class="badge done">${files.length} 个文件</span>`
    : (replay ? '<span class="badge unverified">回放只读</span>' : '<span class="badge unverified">暂无成品文件</span>');
  return `<section class="card delivery-guide-card" data-delivery-guide>
    <div class="delivery-guide-head">
      <div class="delivery-guide-title">
        <h4>${icon("download")}获取与运行成品</h4>
        <p class="muted">下载干净的成品工程压缩包，或直接在本地终端进入成品目录运行；右侧文件列表可逐个预览与下载。</p>
      </div>
      ${fileCountBadge}
    </div>
    <div class="delivery-guide-actions">
      ${downloadAction}
      ${previewButtons}
    </div>
    <p class="delivery-guide-hint muted" data-download-hint>整包与单文件下载会先在页面内完整接收再保存；若 Edge/Chrome 在 100% 后仍显示 .crdownload 或提示「保留」，请在下载栏点「保留」等待系统安全扫描完成，这属于浏览器侧收尾而不是下载内容未完成。</p>
    ${!canDownload ? `<p class="delivery-guide-hint muted">${esc(disabledReason)}。${replay ? "" : "请先完成执行阶段任务并生成产物；当前交付页会持续读取工作区文件。"}</p>` : ""}
    ${(rootDir || quickRunCmd || checkCmd) ? `<div class="delivery-guide-details">
      ${rootDir ? `<div class="delivery-guide-block">
        <div class="delivery-guide-label">本地成品路径</div>
        <div class="copy-row delivery-copy-row">
          <code class="mono delivery-code-box" data-copy-source>${esc(rootDir)}</code>
          <button type="button" class="btn ghost small" data-copy="${esc(rootDir)}">复制路径</button>
        </div>
      </div>` : ""}
      ${quickRunCmd ? `<div class="delivery-guide-block">
        <div class="delivery-guide-label">快速运行命令</div>
        <div class="copy-row delivery-copy-row">
          <code class="mono delivery-code-box" data-copy-source>${esc(quickRunCmd)}</code>
          <button type="button" class="btn ghost small" data-copy="${esc(quickRunCmd)}">复制运行命令</button>
        </div>
      </div>` : ""}
      ${checkCmd ? `<div class="delivery-guide-block">
        <div class="delivery-guide-label">自动化检验命令（来自 app_manifest.json）</div>
        <div class="copy-row delivery-copy-row">
          <code class="mono delivery-code-box" data-copy-source>${esc(checkCmd)}</code>
          <button type="button" class="btn ghost small" data-copy="${esc(checkCmd)}">复制检验命令</button>
        </div>
      </div>` : ""}
    </div>` : ""}
  </section>`;
}

function finalReviewCard() {
  const review = finalReviewOf();
  if (!review) return "";
  const verdict = String(review.verdict || review.status || "");
  const labels = { passed: "通过", issues_found: "发现问题", manual_required: "需人工评审" };
  const tone = verdict === "passed" ? "passed" : (verdict === "manual_required" ? "unverified" : "failed");
  const counts = review.counts || {};
  const checked = Array.isArray(review.checked_acceptance) ? review.checked_acceptance : [];
  const findings = Array.isArray(review.findings) ? review.findings : [];
  const covered = checked.filter((row) => row && row.status === "covered").length;
  const reportMd = review.report_md || "reviews/final-review.md";
  const reportJson = review.report_json || "reviews/final-review.json";
  const accHtml = checked.length ? `<div class="fr-block"><div class="st">验收标准覆盖</div>
    <div class="fr-acc-list">${checked.map((row) => {
      const st = String((row && row.status) || "missing");
      const cls = st === "covered" ? "passed" : "failed";
      return `<div class="fr-acc-row"><span class="mono">${esc(row.acceptance_id || "—")}</span><span class="badge ${cls}">${esc(st === "covered" ? "covered" : st)}</span><span class="muted">${esc(row.evidence || "")}</span></div>`;
    }).join("")}</div></div>` : "";
  const findingsHtml = findings.length ? `<div class="fr-block"><div class="st">评审发现（${findings.length}）</div>
    <ul class="fr-findings">${findings.map((row) => {
      const severity = String(row.severity || "advisory");
      const refs = [...(row.acceptance_refs || []), ...(row.requirement_refs || [])].join(" · ");
      const loc = row.file ? `${row.file}${row.line ? ":" + row.line : ""}` : "";
      return `<li class="fr-finding ${esc(severity)}">
        <div class="fr-finding-head"><span class="badge ${severity === "blocking" ? "failed" : "unverified"}">${esc(severity === "blocking" ? "阻断" : "建议")}</span>
          <b>${esc(row.rule || "REVIEW")}</b>${loc ? `<span class="mono fr-loc">${esc(loc)}</span>` : ""}${refs ? `<span class="muted">${esc(refs)}</span>` : ""}</div>
        <p>${esc(row.evidence || "")}</p>
        ${row.suggestion ? `<p class="muted">建议：${esc(row.suggestion)}</p>` : ""}</li>`;
    }).join("")}</ul></div>` : '<p class="muted fr-empty">没有发现问题。</p>';
  const reviewerLabel = (review.reviewer && review.reviewer.provider)
    ? `${review.reviewer.provider}${review.reviewer.role ? " · " + review.reviewer.role : ""}` : "";
  return `<section class="card final-review-card" data-final-review>
    <header><h4>${icon("shield")}最终评审报告
      <span class="badge ${tone}">${esc(labels[verdict] || verdict || "未提供")}</span>
      <span class="count">blocking ${esc(counts.blocking ?? 0)} · advisory ${esc(counts.advisory ?? 0)}</span></h4>
      <span class="grow"></span>
      ${reviewerLabel ? `<span class="muted">${esc(reviewerLabel)}</span>` : ""}
      <button class="btn ghost small" data-file="${esc(reportMd)}">${icon("file")}查看完整报告</button>
      <button class="btn ghost small" data-file="${esc(reportJson)}">查看 JSON</button>
    </header>
    <p class="fr-summary">${esc(review.summary || "未提供评审摘要")}</p>
    ${counts.total != null || checked.length ? `<div class="stat-strip">
      <span class="stat-chip">阻断 <b class="${Number(counts.blocking || 0) ? "bad" : "ok"}">${esc(counts.blocking ?? 0)}</b></span>
      <span class="stat-chip">建议 <b>${esc(counts.advisory ?? 0)}</b></span>
      <span class="stat-chip">ACC 覆盖 <b>${covered}/${checked.length}</b></span>
      <span class="stat-chip">评审耗时 <b>${review.duration_ms != null ? esc((Number(review.duration_ms) / 1000).toFixed(1)) + "s" : "—"}</b></span>
    </div>` : ""}
    ${accHtml}
    ${findingsHtml}
  </section>`;
}

function verifyLogFiles() {
  if (isDeliveryReplay()) return [];
  return deliveryWorkspaceFiles().filter((row) => /^eval\/[^/]+\.log$/i.test(String((row && row.path) || "")));
}

function verificationExcerpt(content) {
  const lines = String(content || "").split(/\r?\n/).map((line) => line.trimEnd()).filter(Boolean);
  if (!lines.length) return "";
  const merged = [...new Set([...lines.slice(0, 3), ...lines.slice(-4)])];
  return merged.join("\n").slice(0, 600);
}

async function loadVerifyLogs(logs, key) {
  if (!S.verifyLogs || S.verifyLogs.key !== key) return;
  const items = await Promise.all(logs.map(async (row) => {
    try {
      const data = await getJson(`/api/file?path=${encodeURIComponent(row.path)}`);
      return { path: row.path, size: row.size, content: String(data.content || "") };
    } catch (error) {
      return { path: row.path, size: row.size, content: "", error: errorMessage(error) };
    }
  }));
  if (!S.verifyLogs || S.verifyLogs.key !== key) return;
  S.verifyLogs = { key, loading: false, items };
  render(true);
}

function verificationLogsCard() {
  if (isDeliveryReplay()) return "";
  const logs = verifyLogFiles();
  if (!logs.length) return "";
  const key = `${(viewState() || {}).instance_id || ""}|${logs.map((row) => `${row.path}:${row.size || ""}`).join("|")}`;
  if (!S.verifyLogs || S.verifyLogs.key !== key) {
    S.verifyLogs = { key, loading: true, items: logs.map((row) => ({ path: row.path, size: row.size, content: "" })) };
    void loadVerifyLogs(logs, key);
  }
  const state = S.verifyLogs || { loading: true, items: [] };
  const items = state.items || [];
  const rows = items.map((item) => {
    const content = String(item.content || "");
    const excerpt = state.loading && !content ? "读取中…" : (item.error ? `读取失败：${item.error}` : verificationExcerpt(content));
    return `<div class="verify-log-row">
      <div class="verify-log-head"><span class="mono">${esc(item.path || "")}</span><span class="grow"></span>
        <button class="btn ghost small" data-file="${esc(item.path || "")}">在线预览</button>
        <button class="btn ghost small" data-download-file="${esc(item.path || "")}">下载</button></div>
      ${excerpt ? `<pre class="verify-log-excerpt">${esc(excerpt)}</pre>` : ""}
    </div>`;
  }).join("");
  return `<section class="card verification-logs-card" data-verification-logs>
    <header><h4>${icon("check-circle")}验收校验日志 <span class="count">${logs.length} 个</span></h4></header>
    <p class="muted">干净目录独立复跑的验收命令输出，供验收成员复核；可在线预览或下载完整日志。</p>
    <div class="verify-log-list">${rows}</div>
  </section>`;
}

function deliveryNextAction(p) {
  const gate = p && p.delivery_gate;
  if (gate && gate.can_confirm === true) {
    return { label: "确认交付", hint: "交付清单等待人工确认", run: () => confirmDelivery(true) };
  }
  const reasons = gate && Array.isArray(gate.reasons) ? gate.reasons.filter(Boolean) : [];
  return {
    label: reasons.length ? `交付被阻断（${reasons.length} 项）` : "交付被阻断",
    hint: reasons.length ? reasons.slice(0, 2).join("；") : "尚未取得当前版本的有效 T-ACC 与最终语义评审结果",
    run: () => { S.deliveryTab = "result"; S.view = "process"; selectStage("delivery"); },
  };
}

function acceptanceLayersCard() {
  if (!fullReplay() && !S.betaLoaded && !S.betaLoading) loadBetaArtifacts();
  const p = viewState() || {};
  const all = tasks();
  const layerOf = (kind) => {
    const rows = all.filter((t) => (t.kind || "code") === kind);
    const done = rows.filter((t) => t.status === "done").length;
    const failed = rows.filter((t) => t.status === "failed").length;
    const blocked = rows.filter((t) => t.status === "blocked").length;
    const running = rows.filter((t) => t.status === "running").length;
    const skipped = rows.filter((t) => t.status === "skipped").length;
    const state = !rows.length ? "none"
      : (failed || blocked) ? "failed"
        : ((done + skipped) === rows.length ? "passed" : (running ? "running" : "waiting"));
    return { rows, done, failed, blocked, running, skipped, state };
  };
  const badge = (state, text) => {
    const cls = { passed: "passed", failed: "failed", running: "running", waiting: "waiting", none: "unverified" }[state] || "unverified";
    return `<span class="badge ${cls}">${esc(text)}</span>`;
  };
  const ids = (rows, states) => rows.filter((t) => states.includes(t.status)).map((t) => t.task_id).slice(0, 8).join("、");
  const code = layerOf("code");
  const tests = layerOf("test");
  const report = S.beta?.report || null;
  const webEvidence = S.beta?.webEvidence || null;
  const evidenceRows = Array.isArray(report?.evidence) ? report.evidence : [];
  const shots = [];
  const seenShots = new Set();
  const addShot = (value) => {
    const path = String(value || "").trim();
    if (!path || !/\.(png|jpe?g|webp|gif|svg)$/i.test(path) || seenShots.has(path)) return;
    seenShots.add(path);
    shots.push(path);
  };
  (Array.isArray(webEvidence?.screenshots) ? webEvidence.screenshots : []).forEach(addShot);
  evidenceRows.filter((row) => row && /\.(png|jpe?g|webp|gif|svg)$/i.test(String(row.path || "")))
    .forEach((row) => addShot(row.path));
  const checks = Array.isArray(report?.checks) ? report.checks : [];
  const passChecks = checks.filter((row) => row && row.status === "passed").length;
  const reportState = !report ? "none"
    : (report.status === "passed" ? "passed" : (["failed", "error"].includes(report.status) ? "failed" : "waiting"));
  const review = finalReviewOf();
  const reviewVerdict = String((review && (review.verdict || review.status)) || "");
  const reviewState = !review ? "none"
    : (reviewVerdict === "passed" ? "passed" : (reviewVerdict === "manual_required" ? "waiting" : "failed"));
  const reviewLabels = { passed: "通过", issues_found: "发现问题", manual_required: "需人工评审" };
  const reviewFindings = Array.isArray(review?.findings) ? review.findings.length : 0;
  const gate = p.delivery_gate || null;
  const canConfirm = gate?.can_confirm === true;
  const technicalVerified = gate?.technical_verified === true;
  const reasons = Array.isArray(gate?.reasons) ? gate.reasons.filter(Boolean) : [];
  const waiting = p.waiting_on || null;
  const allTasksDone = all.length > 0 && all.every((t) => ["done", "skipped"].includes(t.status));
  const anyTaskFailed = all.some((t) => ["failed", "blocked"].includes(t.status));
  const reportFailed = Boolean(report && ["failed", "error"].includes(report.status));
  const reviewFailed = Boolean(review && reviewVerdict && reviewVerdict !== "passed");
  const gateLayerState = (canConfirm || technicalVerified) ? (technicalVerified ? "passed" : "waiting")
    : ((anyTaskFailed || reportFailed || reviewFailed) ? "failed"
      : ((waiting || !allTasksDone) ? "waiting" : "failed"));
  const gateLayerLabel = canConfirm ? (technicalVerified ? "允许确认" : "可确认（未技术验收）")
    : (gateLayerState === "waiting" ? "暂不可确认" : "禁止确认");
  const showGateReasons = (!canConfirm || !technicalVerified) && reasons.length > 0;
  const row = (key, no, title, state, stateText, detailBody) => `<div class="acceptance-layer" data-acceptance-layer="${key}">
      <div class="acceptance-layer-head"><span class="step-no">${no}</span><b>${esc(title)}</b>${badge(state, stateText)}
        <span class="grow"></span></div>
      <div class="acceptance-layer-body">${detailBody}</div>
    </div>`;
  const codeBody = `<span class="muted">${code.rows.length ? `${code.done}/${code.rows.length} 个代码任务完成${code.failed ? `，失败：${esc(ids(code.rows, ["failed", "blocked"]))}` : ""}` : "还未生成代码任务"}</span>`;
  const testBody = `<span class="muted">${tests.rows.length ? `${tests.done}/${tests.rows.length} 个测试任务完成${tests.failed ? `，失败：${esc(ids(tests.rows, ["failed", "blocked"]))}` : ""}` : "还未生成模块测试任务"}</span>`;
  const shotsHtml = shots.length
    ? `<div class="tacc-shot-grid">${shots.slice(0, 12).map((path) => {
      const src = `/api/tacc/evidence?path=${encodeURIComponent(path)}`;
      return `<a class="tacc-shot" href="${esc(src)}" target="_blank" rel="noopener" title="${esc(path)}"><img src="${esc(src)}" alt="T-ACC 浏览器验收截图" loading="lazy" /></a>`;
    }).join("")}</div>`
    : `<span class="muted">暂无浏览器截图证据（CLI/尚未运行浏览器验收）</span>`;
  const taccBody = `<div class="tacc-layer-detail">
      <div><b>检查项：</b>${report ? `${passChecks}/${checks.length} 通过` : "尚未生成验收报告"}${report?.exit_code != null ? ` · exit ${esc(report.exit_code)}` : ""}</div>
      <div><b>HTTP 服务：</b>${webEvidence?.runtime?.url ? `<span class="mono">${esc(webEvidence.runtime.url)}</span>` : `<span class="muted">${webEvidence ? "未记录地址" : "未提供 Web 运行证据"}</span>`}${webEvidence ? ` · 控制台错误 ${Number((webEvidence.console_errors || []).length)} 条` : ""}</div>
      <div><b>浏览器截图：</b>${shots.length ? `${shots.length} 张` : "0 张"}</div>
      <div class="tacc-shots">${shotsHtml}</div>
    </div>`;
  const reviewBody = `<span class="muted">${review ? `${esc(reviewLabels[reviewVerdict] || reviewVerdict || "已生成")}${reviewFindings ? ` · 发现 ${reviewFindings} 项` : ""}${review.summary ? `：${esc(String(review.summary).slice(0, 120))}` : ""}` : "尚未生成最终语义评审结果"}</span>`;
  const formatGateReason = (reason) => {
    const raw = String(reason || "").trim();
    if (raw.length <= 160) return `<li>${esc(raw)}</li>`;
    const head = raw.startsWith("最终语义评审未通过") && review
      ? `最终语义评审未通过（${esc(reviewVerdict || "manual_required")}）：阻断 ${Number((review.counts || {}).blocking || 0)} 项、建议 ${Number((review.counts || {}).advisory || 0)} 项${Array.isArray(review.errors) && review.errors.length ? ` · 含 ${review.errors.length} 条评审异常` : ""}`
      : `${esc(raw.slice(0, 140))}…`;
    return `<li><div>${head}</div><details class="gate-reason-detail" style="margin-top:4px"><summary class="muted" style="cursor:pointer">展开完整阻断详情（${raw.length} 字）</summary><div class="muted" style="margin-top:4px;white-space:pre-wrap;word-break:break-word">${esc(raw)}</div></details></li>`;
  };
  const gateActionsHtml = (!canConfirm && review && reviewVerdict === "manual_required")
    ? `<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn ghost small" data-delivery-tab="evidence">查看评审报告与详情</button>
        ${S.mode === "live" ? '<button type="button" class="btn primary small" data-delivery-recheck="1">重新运行最终评审</button>' : ""}
      </div>`
    : "";
  const gateBody = `<div class="acceptance-gate-body">
      <p>${canConfirm
        ? (technicalVerified ? "当前版本的 T-ACC、最终语义评审与产物一致性检查均已通过，可以确认交付。"
          : "后端允许确认交付，但当前没有「技术验收通过」记录。请核对下列说明后再决定是否确认：")
        : (gateLayerState === "waiting" ? "当前版本暂不可确认交付：尚未完成前置阶段并取得当前版本的验收结果。确认按钮会被禁用，剩余阻断如下："
          : "当前版本不允许确认交付。确认按钮已禁用，请先消除以下阻断：")}</p>
      ${showGateReasons ? `<ul class="acceptance-gate-reasons">${reasons.map(formatGateReason).join("")}</ul>` : ""}
      ${gateActionsHtml}
      ${(!canConfirm && !reasons.length) ? `<p class="muted">尚未取得当前版本的有效验收结果。</p>` : ""}
      ${waiting ? `<p class="muted">当前等待人工门：${esc(waiting.gate_type || "")} · ${esc(waiting.object_id || "")}（正常等待，不是卡死）。</p>` : ""}
    </div>`;
  return `<section class="card acceptance-layers-card" data-acceptance-layers>
    <header><h4>${icon("layers")}验收状态分层</h4>
      <span class="muted">代码生成 → 模块测试 → T-ACC 独立验收 → 最终语义评审 → 交付确认</span></header>
    <div class="acceptance-layer-list">
      ${row("code", 1, "代码生成", code.state, `${code.done}/${code.rows.length || 0} 完成`, codeBody)}
      ${row("test", 2, "模块测试", tests.state, `${tests.done}/${tests.rows.length || 0} 完成`, testBody)}
      ${row("tacc", 3, "T-ACC 独立验收（HTTP + 浏览器）", reportState, report ? String(report.status || "已生成") : "未生成", taccBody)}
      ${row("review", 4, "最终语义评审", reviewState, review ? (reviewLabels[reviewVerdict] || reviewVerdict || "已生成") : "未生成", reviewBody)}
      ${row("delivery", 5, "是否允许确认交付", gateLayerState, gateLayerLabel, gateBody)}
    </div>
  </section>`;
}

function deliveryStatStrip(dlv, files, beta) {
  const report = beta?.report || null;
  const status = dlv?.status || "";
  const loadingReport = !fullReplay() && !S.betaLoaded && !beta;
  const reportBadge = loadingReport
    ? '<b class="muted">加载中…</b>'
    : report?.status === "passed"
    ? '<b class="ok">通过</b>'
    : report?.status === "failed" ? '<b class="bad">未通过</b>'
      : report ? `<b>${esc(report.status || "已生成")}</b>` : "<b>未生成</b>";
  return `<div class="stat-strip delivery-stat-strip">
    <span class="stat-chip">${icon("flag")}交付清单 ${dlv ? `<b>${esc(DLV_STATUS_LABEL[dlv.status] || dlv.status)}</b>` : "<b>尚未生成</b>"}</span>
    <span class="stat-chip">${icon("package")}成品文件 <b>${(files || []).length}</b> 个</span>
    <span class="stat-chip">${icon("download")}整包下载 ${(files || []).length ? "<b>可用</b>" : "<b>暂无文件</b>"}</span>
    <span class="stat-chip">${icon("shield")}T-ACC 验收 ${reportBadge}</span>
    <span class="stat-chip">${icon("list")}交付项 <b>${(dlv?.items || []).length}</b></span>
  </div>`;
}

function deliveryViewTabs(active) {
  const tab = active || S.deliveryTab || "result";
  const items = [["result", "验收结果", "shield"], ["files", "交付产物", "package"], ["evidence", "验收证据", "prd"]];
  return `<div class="view-switch" role="tablist" aria-label="交付验收视图">
    ${items.map(([key, label, ic]) => `<button type="button" class="view-switch-btn${tab === key ? " on" : ""}" role="tab" aria-selected="${tab === key}" data-delivery-tab="${key}">${icon(ic)}${label}</button>`).join("")}
  </div>`;
}
function pageDelivery() {
  if (!isDeliveryReplay() && !S.workspaceLoaded) loadWorkspace();
  const dlv = delivery();
  const files = deliveryWorkspaceFiles();
  const rootDir = deliveryWorkspaceRoot();
  const replay = isDeliveryReplay();
  const tab = ["result", "files", "evidence"].includes(S.deliveryTab) ? S.deliveryTab : "result";
  const guide = deliveryGuideCard();
  const fileCard = deliveryFilesCard(files, rootDir);
  const beta = betaCard();
  const summary = S.summary && !fullReplay() ? summaryBlock() : "";
  const tabs = deliveryViewTabs(tab);
  const pane = (key, body) => `<div class="delivery-pane" data-delivery-pane="${key}" ${tab === key ? "" : "hidden"}>${body}</div>`;
  if (!dlv) {
    const steps = [
      ["任务执行完成", "全部实现 / 测试任务到达终态并记录证据"],
      ["汇总交付清单", "系统生成 delivery_id 与逐任务验收结论"],
      ["人工确认交付", "核对成品、证据与风险后确认或退回"],
    ].map(([title, text], i) => `<div class="delivery-verify-step"><span class="step-no">${i + 1}</span><div><b>${esc(title)}</b><p>${esc(text)}</p></div></div>`).join("");
    const filesPane = `${projectRunCard(files, rootDir)}${guide}${fileCard}`;
    const resultPane = `${baselineApprovalCard()}
      ${!replay ? `<div class="stage-side" style="display:block">${deliveryGateCard()}</div>` : ""}
      <section class="card delivery-center-card">
        <h4>${icon("flag")}还没有交付记录</h4>
        <p class="muted" style="margin:0 0 10px">计划批准、全部任务终态并完成交付检查后，系统会自动生成交付清单；在此之前可以先在「交付产物」查看文件、下载成品包或查看验收报告。</p>
        <div class="delivery-verify-grid">${steps}</div>
      </section>`;
    const evidencePane = `${finalReviewCard()}${verificationLogsCard()}${beta}${summary}`;
    return `<div class="page delivery-page">
      ${pageHero("成品交付与验收", replay ? "回放模式下只读查看交付状态" : "验收结果、交付产物与验收证据")}
      ${deliveryStatStrip(null, files, S.beta)}
      ${acceptanceLayersCard()}
      ${tabs}
      ${pane("files", filesPane)}${pane("result", resultPane)}${pane("evidence", evidencePane)}
    </div>`;
  }
  const rows = (dlv.items || []).map((item) => {
    const task = taskById(item.task_id);
    const ev = task?.evidence;
    return `<tr class="clickable" data-task-row="${esc(item.task_id)}" tabindex="0">
      <td class="mono">${esc(item.task_id)}</td><td>${esc(task ? task.name : "")}</td>
      <td>${acceptanceBadge(item.acceptance || acceptanceOf(item, task))}${item.note ? `<div class="muted note">${esc(item.note)}</div>` : ""}</td>
      <td class="mono">${esc((item.artifact_ids || []).join(", "))}</td>
      <td>${ev?.length ? pageDetails("delivery-evidence-" + item.task_id, `${ev.length} 条证据`,
        ev.map(commandEvidenceDetail).join("")) : ev ? "0 条证据" : "未提供"}</td></tr>`;
  }).join("");
  const riskText = dlv.status === "draft" && progressStats().risky ? deliveryRiskText() : "";
  const rejectReason = dlv.status === "rejected"
    ? (dlv.reason
      || (dlv.decision_id && (decisions() || []).find((d) => d && d.decision_id === dlv.decision_id)?.reason)
      || "")
    : "";
  const pState = viewState() || {};
  const feedbackBanner = canOpenFeedbackDrawer(pState, dlv)
    ? `<div class="gate-banner" data-feedback-entry-banner>${icon("edit")}
        <span><strong>需要修改或优化成品？</strong>提交自然语言意见后，AI 会先规划局部返修范围与保护路径，批准后自动创建迭代前快照并执行返修。${pState.active_feedback_id ? ` <span class="badge tone-slate">当前反馈：${esc(pState.active_feedback_id)}（${esc(FEEDBACK_STATUS_LABEL[pState.feedback_status] || pState.feedback_status || "")}）</span>` : ""}${pState.rollback_required ? ` <span class="pill blocked">建议回滚检查点</span>` : ""}</span>
        <div class="gate-banner-actions">
          <button type="button" class="btn primary small" data-open-feedback="1">提意见 / 迭代优化</button>
        </div></div>`
    : "";
  const rejectedBanner = dlv.status === "rejected" && S.mode !== "replay"
    ? `<div class="gate-banner delivery-rejected-banner" data-delivery-rejected-banner>${icon("alert")}
        <span><span class="pill blocked">交付已退回 · 待返修</span>
          本次交付已被退回，实例已进入「阻塞（待返修）」状态，不会自动重跑任务。请点击「发起返修 / 变更」重新打开目标任务进行返修（后端会自动保存返修前检查点并重跑以生成新交付）。${rejectReason ? `<span class="fail-reason">退回理由：${esc(rejectReason)}</span>` : ""}</span>
        <div class="gate-banner-actions">
          <button type="button" class="btn primary small" data-open-feedback="1">提意见 / 迭代优化</button>
          <button type="button" class="btn ghost small" data-change="1">发起返修 / 变更</button>
        </div></div>`
    : "";
  const itemCount = (dlv.items || []).length;
  const passedItems = (dlv.items || []).filter((it) => (it.acceptance || acceptanceOf(it, taskById(it.task_id))) === "passed").length;
  const filesPane = `${projectRunCard(files, rootDir)}${guide}${fileCard}`;
  const resultPane = `${baselineApprovalCard()}
    ${deliveryGateCard()}
    ${riskText ? `<div class="gate-banner risk-banner">${icon("alert")}<span>交付风险：${esc(riskText)}。确认交付需二次确认。</span></div>` : ""}
    <div class="card"><h4>${icon("check-circle")}交付核对表<span class="count">${passedItems}/${itemCount} 项已通过</span></h4>
      <div class="stage-table-scroll"><table class="grid"><thead><tr><th>任务</th><th>名称</th><th>结论</th><th>产物</th><th>证据</th></tr></thead><tbody>${rows}</tbody></table></div></div>
    <div class="card"><h4>${icon("shield")}确认交付前核对</h4>
      <div class="delivery-verify-grid">
        <div class="delivery-verify-step"><span class="step-no">1</span><div><b>下载并运行成品</b><p>在「交付产物」下载 ZIP 解压后按启动命令运行，确认主流程可用。</p></div></div>
        <div class="delivery-verify-step"><span class="step-no">2</span><div><b>核对文件与证据</b><p>确认成品文件、任务结论和证据都已覆盖。</p></div></div>
        <div class="delivery-verify-step"><span class="step-no">3</span><div><b>查看 T-ACC 报告</b><p>在「验收证据」确认 functional_check、G1、防套壳、覆盖与基线检查通过。</p></div></div>
      </div>
    </div>`;
  const evidencePane = `${finalReviewCard()}${verificationLogsCard()}${beta}${summary}`;
  return `<div class="page delivery-page">
    ${pageHero("成品交付与验收", `${dlv.delivery_id} · ${DLV_STATUS_LABEL[dlv.status] || dlv.status} · ${files.length} 个成品文件`,
      ["passed", "unverified", "failed"].map(value => detailButton("delivery_bucket", value,
        {passed: "通过", unverified: "未验证", failed: "失败"}[value])).join(""))}
    ${deliveryStatStrip(dlv, files, S.beta)}
    ${feedbackBanner}
    ${acceptanceLayersCard()}
    ${rejectedBanner}
    ${tabs}
    ${pane("files", filesPane)}${pane("result", resultPane)}${pane("evidence", evidencePane)}
  </div>`;
}

/* 空 / 加载 / 错误三态 */
function renderOverlay() {
  const overlay = $("#overlay");
  const hasRun = !!(viewState() && viewState().total);
  const job = viewJob() || null;
  const jobRunning = !!(job && ["running", "queued", "pending", "starting", "awaiting_human"].includes(job.state));
  let show = false, title = "", text = "", retry = false, kind = "";
  if (S.mode === "live" && S.errors.progress && !S.progress) {
    show = true;
    kind = "error";
    title = "编排器不可用";
    const errMsg = String((S.errors.progress && S.errors.progress.message) || "连接编排器失败").trim();
    const suffix = /[。！？.!?]$/.test(errMsg) ? "" : "。";
    text = `${errMsg}${suffix}请确认编排器已启动（python modules/orchestrator/python/agent.py serve）。`;
    retry = true;
  } else if (job && job.state === "error" && !isReviewDefectsPendingJob(job)) {
    show = true;
    kind = "error";
    const info = jobFailureInfo(job);
    title = info.title;
    if (info.legacy) {
      const reason = String(info.message || "需求模块报错").trim() || "需求模块报错";
      const suffix = /[。！？.!?]$/.test(reason) ? "" : "。";
      text = reason.includes("重试") ? reason : `${reason}${suffix}可以点重试`;
      retry = true;
    } else {
      const parts = [info.message, `停止原因：${info.stopReason || "—"}`, `当前动作：${info.action || "—"}`];
      if (info.remaining.length) parts.push(`剩余核心问题 ${info.remaining.length} 项：${info.remaining.slice(0, 3).map((row) => row.text).join("；")}`);
      if (info.conflicts.length) parts.push(`冲突双方：${info.conflicts.slice(0, 2).map((row) => `${row.left || row.constraint || ""} ↔ ${row.right || ""}`).join("；")}`);
      parts.push(jobFailureFooter(info));
      text = parts.join("\n");
      retry = info.recoverable;
    }
  } else if (S.importing && S.mode === "live") {
    show = true;
    kind = "loading";
    title = S.importing.title || "正在分析规格…";
    text = `${S.importing.text || "后台正在处理，页面会自动刷新"}，请稍候，不要关闭页面。`;
    retry = false;
  } else if (jobRunning || (job && job.state === "done" && !hasRun) || Boolean(getResult())) {
    /* 需求分析进行中/刚完成待提交/已读档历史需求运行：空态会盖住进度，别显示 */
    show = false;
  }
  overlay.hidden = !show;
  if (overlay.dataset) overlay.dataset.kind = show ? kind : "";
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
  if (switchingSave) return;
  const generation = workspaceGeneration;
  S.workspaceLoaded = true;
  try {
    const workspace = await getJson("/api/workspace");
    if (generation !== workspaceGeneration) return;
    S.workspace = workspace;
    S.workspaceRoot = typeof workspace?.root_dir === "string" ? workspace.root_dir.trim() : "";
  } catch (error) {
    if (generation !== workspaceGeneration) return;
    S.workspace = null;
    S.workspaceRoot = "";
  }
  render();
}
/* U01：下载请求绑定当前工程 / 运行 / 修订（代次），过期时提示刷新并同步上下文。 */
function downloadBinding() {
  const p = viewState() || {};
  const runId = String(p.run_id || p.instance_id || S.progressRun || "").trim();
  const rawRevision = p.revision != null ? p.revision
    : (p.active_epoch != null ? p.active_epoch : (S.activeEpoch != null ? S.activeEpoch : ""));
  return {
    project_id: String(p.project_id || S.activeProjectId || "").trim(),
    run_id: runId,
    revision: rawRevision === "" || rawRevision == null ? "" : String(rawRevision),
  };
}
function downloadUrl(base, extra = {}) {
  const params = new URLSearchParams();
  const binding = downloadBinding();
  if (binding.project_id) params.set("project_id", binding.project_id);
  if (binding.run_id) params.set("run_id", binding.run_id);
  if (binding.revision) params.set("revision", binding.revision);
  Object.keys(extra || {}).forEach((key) => {
    const value = extra[key];
    if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
  });
  const query = params.toString();
  if (!query) return base;
  return base + (base.includes("?") ? "&" : "?") + query;
}
function downloadErrorInfo(status, body) {
  const rawErr = body && body.error;
  const errObj = rawErr && typeof rawErr === "object" ? rawErr : null;
  const code = errObj ? String(errObj.code || "") : (typeof rawErr === "string" ? rawErr : "");
  const message = (body && typeof body.message === "string" && body.message)
    || (errObj && typeof errObj.message === "string" && errObj.message)
    || (typeof rawErr === "string" ? rawErr : "")
    || code || `HTTP ${status}`;
  return { code, message };
}
function handleDownloadFailure(status, body) {
  const info = downloadErrorInfo(status, body);
  const stale = status === 409 || status === 412
    || /STALE|CONTEXT_CHANGED|VERSION|EXPIRED|RUN_MISMATCH|REVISION/i.test(info.code);
  if (stale) {
    toast(`页面已过期：${info.message}。已同步最新工程/运行信息，请核对后重试下载。`, "warn");
    void syncProjectContext({ forceReload: true, silent: true });
    return;
  }
  toast(`下载失败：${info.message}`, "error");
}
function saveBlob(blob, filename) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = filename || "download.bin";
  document.body.appendChild(link);
  link.click();
  setTimeout(() => { URL.revokeObjectURL(link.href); link.remove(); }, 0);
}
async function fetchDownloadUrl(url, fallbackName) {
  try {
    const response = await fetch(url, { headers: { Accept: "*/*" } });
    if (!response.ok) {
      let body = null;
      try { body = await response.json(); } catch { body = null; }
      handleDownloadFailure(response.status, body);
      return false;
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    let name = "";
    const utf8 = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    if (utf8) { try { name = decodeURIComponent(utf8[1]); } catch { name = ""; } }
    if (!name) {
      const plain = disposition.match(/filename="?([^";]+)"?/i);
      name = plain ? plain[1] : "";
    }
    saveBlob(blob, name || fallbackName || "download.bin");
    return true;
  } catch (error) {
    toast(`下载失败：${errorMessage(error)}`, "error");
    return false;
  }
}
function downloadWorkspaceZip() {
  return fetchDownloadUrl(downloadUrl("/api/workspace/download"), "ideaflow-delivery.zip");
}
async function downloadWorkspaceFile(path) {
  if (!path) return;
  try {
    const response = await fetch(downloadUrl("/api/file", { path }), { headers: { Accept: "application/json" } });
    if (!response.ok) {
      let body = null;
      try { body = await response.json(); } catch { body = null; }
      handleDownloadFailure(response.status, body);
      return;
    }
    const data = await response.json();
    saveBlob(new Blob([data.content || ""], { type: "text/plain;charset=utf-8" }), String(path).split("/").pop() || "file.txt");
    toast(`已下载 ${path}`, "ok");
  } catch (error) {
    toast(`下载失败：${errorMessage(error)}`, "error");
  }
}
function closeFileView() { $("#fileModal").hidden = true; }

async function openUrl(url) {
  FILE_VIEW.path = "";
  $("#fileModal").hidden = false;
  $("#fileTitle").textContent = "预览";
  $("#fileMeta").textContent = "加载中…";
  $("#fileBody").textContent = "";
  try {
    const response = await fetch(url, { headers: { Accept: "text/markdown, text/plain, */*" } });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const text = await response.text();
    const filename = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1];
    FILE_VIEW.path = filename || "preview.txt";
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
  if (!graphEdges().length && !graphTasks().length) { setHTMLIfChanged(host, ""); return; }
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
  const visibleEdges = graphEdges();
  visibleEdges.forEach((edge, index) => {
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
    const path = `M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`;
    const tip = `${edge.from} → ${edge.to}（${detailText(edge.type)}）：${detailText(edge.reason)}`;
    parts.push(`<g class="edge${dim ? " edge-dim" : ""}" data-edge="${index}" role="button" tabindex="0" aria-label="${esc(tip)}">
      <title>${esc(tip)}</title>
      <path class="edge-line" d="${path}" fill="none" stroke="${color}" stroke-width="${onCrit && !compact ? 2.4 : 1.6}" stroke-dasharray="${style.dash}" />
      ${compact ? "" : `<circle cx="${x2}" cy="${y2}" r="2.5" fill="${color}" />`}
      <path class="edge-hit" d="${path}" fill="none" stroke="transparent" stroke-width="14" />
    </g>`);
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
    const scopeKind = task.scope_kind || "file";
    const isFeatureTask = Boolean(task.feature_id || kind === "feature");
    const isHistoricalRetained = Boolean(task.historical_retained);
    const coarse = typeof task.estimate_days === "number" && task.estimate_days > (isFeatureTask ? 10 : 3);
    const evidenceState = acceptanceOf(null, task);
    const scopeTag = isFeatureTask
      ? ` · 特性${task.feature_id ? " " + esc(task.feature_id) : ""}`
      : (scopeKind === "package"
        ? ` · 包${Array.isArray(task.owned_paths) && task.owned_paths.length ? "(" + task.owned_paths.length + ")" : ""}`
        : (scopeKind === "asset_bundle" ? " · 资源包" : ""));
    const kindTag = (kind !== "code" ? ` · ${esc(kind)}` : "") + scopeTag + (isHistoricalRetained ? " · 历史保留" : "");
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
    parts.push(`<g class="node-card${dim ? " node-dim" : ""}" data-task="${esc(task.task_id)}" data-selected="${selected}" data-scope-kind="${esc(scopeKind)}"${isFeatureTask ? ' data-feature-task="1"' : ""}${isHistoricalRetained ? ' data-historical-retained="1"' : ""}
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
  const html = `
    <div class="graph-shell">
      <div class="graph-view-switch">${arrangeTabs("graph")}</div>
      <div class="graph-toolbar">
        <span class="title">依赖图 · 按层并排</span>
        ${arrangementButtons()}
        ${S.mode === "replay" ? '<span class="edit-hint">回放只读</span>' : ""}
        ${editing ? `<span class="edit-hint">${editing.mode === "add" ? `加边：先点起点，再点终点（类型 ${editing.type}）` : (editing.mode === "del" ? "删边：点击要删除的连线" : `改类型：点击连线，改为 ${editing.type}`)}</span>` : ""}
        ${editing ? `<button class="tool ${editing.mode === "add" ? "on" : ""}" data-editmode="add">加边</button>
          <button class="tool ${editing.mode === "del" ? "on" : ""}" data-editmode="del">删边</button>
          <button class="tool ${editing.mode === "type" ? "on" : ""}" data-editmode="type">改类型</button>
          <select class="tool" id="edgeType" aria-label="边类型">
            ${["force", "data", "resource"].map((t) => `<option value="${t}" ${editing.type === t ? "selected" : ""}>${EDGE_STYLE[t].label}</option>`).join("")}
          </select>` : ""}
        <span class="toolbar-break"></span>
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
  if (!setHTMLIfChanged(host, html)) return;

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
  $$("#view-graph [data-edge]").forEach((node) => {
    const activate = (ev) => {
      ev.stopPropagation();
      const edge = visibleEdges[Number(node.dataset.edge)];
      if (!edge) return;
      if (!S.editing) {
        S.selected = {type: "edge", id: JSON.stringify([edge.from, edge.to, edge.type]),
          from: edge.from, to: edge.to, edgeType: edge.type};
        renderInspector();
      } else if (S.editing.mode === "del") askDeleteEdge(edge);
      else if (S.editing.mode === "type") askChangeEdgeType(edge);
    };
    node.addEventListener("click", activate);
    node.addEventListener("keydown", ev => {
      if (["Enter", " "].includes(ev.key)) { ev.preventDefault(); activate(ev); }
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

/* 终态总结卡（文档 6.3 / 4.10 第 5 条）：coverage 可能是对象，也可能是 "not_applicable" 字符串 */
function gateWaitTable(rows) {
  if (!rows?.length) return `<p class="insp-empty">${rows ? "无记录" : "未提供"}</p>`;
  return `<div class="stage-table-scroll"><table class="grid gate-waits-table"><thead><tr>
      <th>门禁类型</th><th>对象</th><th>操作人</th><th>进入时间</th><th>退出时间</th><th>等待秒数</th>
    </tr></thead><tbody>${rows.map(row => `<tr>${[
      humanGateTitle(row.gate_type), row.object_id, row.actor, row.entered_at, row.exited_at, row.seconds
    ].map(value => `<td>${esc(detailText(value))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

function summaryBlock() {
  const p = viewState() || {};
  if (S.summaryState === "pending") {
    return `<section class="section"><header><h3>运行总结</h3></header>
      <div class="body"><p class="insp-empty">运行尚未进入终态（409 NOT_TERMINAL），总结要等全部任务结束或交付确认后生成。</p></div></section>`;
  }
  const s = fullReplay() || (S.mode === "replay" && !["completed", "blocked", "aborted"].includes(p.status))
    ? null : S.summary;
  if (!s) {
    const waitingDelivery = S.summaryState !== "error"
      && (p.status === "delivery_pending" || p.waiting_on?.gate_type === "delivery_confirm");
    return `<section class="section"><header><h3>运行总结</h3></header>
      <div class="body"><p class="insp-empty">${waitingDelivery
        ? "当前处于「交付确认」待确认状态；点击「确认交付」进入终态后将自动生成运行总结。"
        : `未提供：GET /api/summary 未返回${S.summaryState === "error" ? "（接口报错，见顶栏健康状态）" : ""}。`}</p></div></section>`;
  }
  const cov = s.coverage;
  let coverageText;
  if (cov == null) {
    coverageText = "未提供";
  } else if (cov === "not_applicable") {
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
      <span class="badge ${s.status === "completed" ? "passed" : "blocked"}">${esc(INSTANCE_LABEL[s.status] || s.status || "—")}</span>
      <span class="muted mono">${fmtDur(duration.seconds)}</span></header>
    <div class="body">
      <div class="board-cards" style="grid-template-columns:repeat(3,minmax(0,1fr))">
        ${kpi("周期", fmtDur(duration.seconds), `${fmtClock(duration.start)} → ${fmtClock(duration.end)}`)}
        ${kpi("返工", `${detailText(rework.returns)} 退回 / ${detailText(rework.retries)} 重试`, `变更 ${detailText(rework.changes)} 次`)}
        ${kpi("门禁等待", Array.isArray(s.gate_waits) ? `${gateWaits.length} 次` : "未提供", gateWaits.length ? `最长 ${fmtDur(Math.max(...gateWaits.map((g) => g.seconds || 0)))}` : "无")}
      </div>
      <div class="sect summary-gates"><h4>人工门审批留痕</h4>${gateWaitTable(s.gate_waits)}</div>
      <div class="sect" style="margin-top:16px"><div class="st">覆盖</div><p style="margin:4px 0 0">${coverageText}</p></div>
      <div class="sect" style="margin-top:12px"><div class="st">失败</div>
        ${failures.length ? `<div class="stage-table-scroll"><table class="grid"><thead><tr><th>任务</th><th>code</th><th>说明</th></tr></thead><tbody>
          ${failures.map((f) => `<tr><td class="mono">${esc(f.task_id)}</td><td class="mono">${esc(f.code || "—")}</td><td>${esc(f.detail || "")}</td></tr>`).join("")}
        </tbody></table></div>` : `<p class="insp-empty">${Array.isArray(s.failures) ? "无失败记录" : "未提供"}</p>`}</div>
      <div class="sect" style="margin-top:12px"><div class="st">未决项</div>
        ${openItems.length ? `<ul class="insp-list">${openItems.map((o) => `<li><span class="mono">${esc(o.id || "—")}</span>
          ${esc(o.question || textOf(o))}${o.blocking ? ' <span class="badge sev-blocking">阻断</span>' : ""}</li>`).join("")}</ul>`
          : `<p class="insp-empty">${Array.isArray(s.open_items) ? "无未决项" : "未提供"}</p>`}</div>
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
  const interventions = viewEvents().filter((e) => e.action === "human_gate_exited").length;
  const coverage = !fullReplay() && S.summary?.coverage;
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
  const logs = (viewJob() && Array.isArray(viewJob().logs)) ? viewJob().logs : null;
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
    : (viewJob() ? `job ${esc(viewJob().state)}` : "需求模块未提供");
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
    || (viewRunDetail() && viewRunDetail().consensus_matrix)
    || disc.consensus_matrix
    || null;
}

function stanceMatrixBlock() {
  const matrix = consensusMatrix();
  if (!matrix || !Array.isArray(matrix.cells) || !matrix.cells.length) {
    return `<section class="section"><header><h3>角色 × 方案立场矩阵</h3></header>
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
        if (!cell) return `<td><span class="badge unverified">未提供</span></td>`;
        const stance = cell.stance;
        const tip = [cell.reason, cell.condition ? `条件：${cell.condition}` : ""].filter(Boolean).join("；");
        return `<td title="${esc(tip)}">
          <span class="badge ${STANCE_CLASS[stance] || "unverified"}">${esc(STANCE_LABEL[stance] || stance || "未提供")}</span>
          <div class="muted stance-text">理由 · ${esc(detailText(cell.reason))}</div>
          <div class="muted stance-text">条件 · ${esc(detailText(cell.condition))}</div>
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
  return `<section class="section"><header><h3>角色 × 方案立场矩阵</h3><span class="grow"></span>
      ${consensus ? `<span class="badge ${CONSENSUS_CLASS[consensus.state] || "unverified"}"
        title="${esc(consensus.reason || "")}">${esc(consensus.label || consensus.state)}</span>` : ""}
      <span class="muted">${roles.length} 个角色 × ${options.length} 个方案 · 四态</span></header>
    <div class="body flush stage-table-scroll">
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
          <td>${o.blocking ? '<span class="badge sev-blocking">阻断</span>' : "非阻断"}</td><td>${esc(textOf(o))}</td></tr>`).join("")}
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
      ${enumBadge(question.status)}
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
          ${noEdit || !viewJob() ? "disabled" : ""} ${noEdit ? 'title="回放只读"' : ""}>改文本</button></td>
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
  return `<section class="section"><header><h3>设计规格与审查</h3><span class="grow"></span>
      <span class="muted">${esc(spec.id)} v${esc(spec.version)} · ${esc(spec.status)}</span>
      ${auditRows}
      ${S.mode === "live" ? (specHumanGate().ready ? specHandoffButton() : (specHumanGate().canSubmit ? specSubmitOnlyButton() : "")) : ""}</header>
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
    ? `<table class="grid"><thead><tr><th>规则</th><th>严重度</th><th>任务</th><th>说明</th></tr></thead><tbody>
        ${issues.map((i) => `<tr><td class="mono">${esc(i.code)}</td><td>${i.severity ? severityBadge(i.severity) : "—"}</td>
          <td class="mono">${esc(i.task_id || "—")}</td><td>${esc(i.message || "")}</td></tr>`).join("")}
       </tbody></table>`
    : (issues ? `<p class="insp-empty">计划评审无问题。</p>`
      : `<p class="insp-empty">未提供：Progress.plan_review 尚未返回（成员 4 的 T-12）。</p>`);
  return `<section class="section"><header><h3>任务计划</h3><span class="grow"></span>
      <span class="muted">${state.plan_id ? esc(state.plan_id) : "计划号未提供"}</span></header>
    <div class="body${rows ? " flush" : ""}">${rows ? `<table class="grid"><thead><tr><th>ID</th><th>任务</th><th>状态</th><th>kind</th><th>依赖</th><th>估时</th><th>验收</th></tr></thead><tbody>${rows}</tbody></table>` : `<p class="insp-empty">未提供：Progress.tasks 为空。</p>`}</div></section>
    <section class="section"><header><h3>计划评审${issues?.length ? " · " + planReviewText(state, issues.length) : ""}</h3></header>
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
  const canConfirm = items.length > 0 && p.delivery_gate?.can_confirm === true;
  const isPending = p.status === "delivery_pending";
  const dlvStatus = dlv ? dlv.status : (p.status === "completed" ? "confirmed" : "未提供");
  const isRejectedLive = Boolean(dlv && dlv.status === "rejected" && S.mode !== "replay");
  const fbBoardBtn = canOpenFeedbackDrawer(p, dlv)
    ? `<button type="button" class="btn primary small" data-open-feedback="1">提意见 / 迭代优化</button>`
    : "";
  const actions = isRejectedLive
    ? `<span class="pill blocked">交付已退回 · 待返修</span>
       ${fbBoardBtn}
       <button type="button" class="btn ghost small" data-change="1">发起返修 / 变更</button>`
    : (S.mode === "replay" || !isPending
      ? `<span class="muted">${S.mode === "replay" ? "回放只读"
        : (dlv && dlv.status === "confirmed" ? "交付已确认"
        : (dlv && dlv.status === "rejected" ? "交付已退回" : "未进入交付确认"))}</span>${fbBoardBtn}`
      : `<button class="btn primary" id="btnDeliveryOk" ${canConfirm ? "" : "disabled title=\"清单未齐\""}>确认交付</button>
         <button class="btn danger" id="btnDeliveryReturn">退回</button>${fbBoardBtn}`);
  const rejectedNotice = isRejectedLive
    ? `<div class="gate-banner delivery-rejected-banner delivery-board-rejected-hint" data-delivery-rejected-banner>${icon("alert")}
        <span>当前交付已退回，实例处于「阻塞（待返修）」状态，不会自动重跑任务。请点击「发起返修 / 变更」重新打开目标任务（后端会保存返修前检查点并重跑生成新交付）。</span>
        <div class="gate-banner-actions">
          <button type="button" class="btn primary small" data-change="1">发起返修 / 变更</button>
        </div></div>`
    : "";
  return `<section class="section"><header><h3>交付看板</h3><span class="grow"></span>
      <span class="muted">${dlv ? esc(dlv.delivery_id) + " · " + esc(dlvStatus) : "交付记录未提供"}${dlv && dlv.decided_by ? " · " + esc(dlv.decided_by) : ""}</span>
      ${actions}</header>
    ${deliveryGateCard()}
    <div class="body${rows ? " flush" : ""}">
      ${rejectedNotice}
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
  $$("#view-board [data-change]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      requestChange();
    });
  });
  const ok = $("#btnDeliveryOk");
  if (ok) ok.addEventListener("click", () => confirmDelivery(true));
  const ret = $("#btnDeliveryReturn");
  if (ret) ret.addEventListener("click", () => confirmDelivery(false));
  const answer = $("#btnAnswer");
  if (answer) answer.addEventListener("click", submitAnswer);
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
  const runId = (getResult() && (getResult().run_id || getResult().id)) || (viewJob() && viewJob().id) || runIdFromUrl();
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

/* ---------------------------------------------------------------- 7. 渲染：检查器 */
function inspectAttrs(type, id) {
  return `data-inspect-type="${esc(type)}" data-inspect-id="${esc(id)}"`;
}

function inspectItem(type, id) {
  return `${inspectAttrs(type, id)} tabindex="0" role="button"`;
}

function discussionData() {
  const detail = viewRunDetail();
  const result = viewJobResult() || detail;
  const disc = result?.discussion || detail?.discussion;
  const live = Boolean(result && result === viewJob()?.live_result);
  const board = live ? result.board : (detail?.board || result?.board);
  return {
    disc, board,
    claims: board?.claims || disc?.claims,
    objections: board?.objections || disc?.objections,
    responses: board?.responses || disc?.responses,
    options: board?.options || disc?.options,
    decisions: board?.decisions || disc?.decisions,
    events: live ? disc?.events : (detail?.events?.length ? detail.events : disc?.events),
    matrix: detail?.consensus_matrix || result?.consensus_matrix
  };
}

function detailText(value) {
  if (value == null || value === "") return "未提供";
  if (Array.isArray(value)) return value.length ? value.map(detailText).join("、") : "无";
  if (typeof value === "object") return Object.values(value).map(detailText).join(" · ") || "未提供";
  return String(value);
}

function stanceDetail(row) {
  return detailFields([
    ["候选方案", row.option],
    ["立场", htmlVal(`<span class="badge ${STANCE_CLASS[row.stance] || "unverified"}">${esc(STANCE_LABEL[row.stance] || row.stance || "未提供")}</span>`)],
    ["理由", row.reason],
    ["前提条件", row.condition],
  ]);
}

function renderFieldDd(value) {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    if (typeof value.__html === "string") return value.__html;
    if (typeof value.__quote === "string") return `<div class="field-quote">${esc(value.__quote)}</div>`;
  }
  if (isBlank(value)) return `<span class="muted">未提供</span>`;
  const text = detailText(value);
  if (typeof value === "string" && (text.length >= 48 || text.includes("\n"))) {
    return `<div class="field-quote">${esc(text)}</div>`;
  }
  return esc(text);
}

function detailFields(fields) {
  return `<dl class="inspect-fields">${fields.map(([label, value]) =>
    `<dt>${esc(label)}</dt><dd>${renderFieldDd(value)}</dd>`).join("")}</dl>`;
}

function detailList(title, rows, renderRow, empty = "无记录") {
  return `<section class="insp-section"><h4>${esc(title)}</h4>${rows?.length
    ? `<ul class="inspect-list">${rows.map(row => `<li>${renderRow(row)}</li>`).join("")}</ul>`
    : `<p class="insp-empty">${rows ? empty : "未提供"}</p>`}</section>`;
}

function detailButton(type, id, label) {
  return `<button type="button" class="btn ghost small inspect-link" ${inspectAttrs(type, id)}>${esc(label)}</button>`;
}

function discussionRoleName(id, data) {
  if (id === "synthesizer") return "综合者";
  return data.disc?.roles?.find(role => role.id === id)?.name
    || data.matrix?.roles?.find(role => role.id === id)?.name || id;
}

function claimDetail(row, data, linked = true) {
  return (linked ? detailButton("claim", row.id, row.id) : "") +
    detailFields([
      ["角色", discussionRoleName(row.role, data)],
      ["原文", quoteVal(row.text)],
      ["依据类型", htmlVal(evidenceTypeBadge(row.evidence))],
      ["理由", row.reason],
      ["关联假设", row.assumes],
    ]);
}

function objectionDetail(row, data, linked = true) {
  const target = data.claims?.find(claim => claim.id === row.target);
  const response = row.response || data.responses?.find(item => item.objection === row.id);
  const resOutcome = response?.position || response?.outcome || row.outcome;
  return (linked ? detailButton("objection", row.id, row.id) : "") +
    detailFields([
      ["提出人", discussionRoleName(row.role, data)],
      ["指向主张", row.target],
      ["主张作者", discussionRoleName(target?.role, data)],
      ["异议原文", quoteVal(row.text)],
      ["严重度", htmlVal(severityBadge(row.severity))],
      ["影响", row.consequence],
      ["状态", htmlVal(enumBadge(row.status))],
      ["回应方", discussionRoleName(response?.role, data)],
      ["回应结论", htmlVal(enumBadge(resOutcome))],
      ["回应原文", quoteVal(response?.argument || row.resolution)],
      ["回应依据", htmlVal(evidenceTypeBadge(response?.evidence))],
    ]);
}

function decisionDetail(row) {
  return detailFields([
    ["决策", row.id || row.scope],
    ["选择", quoteVal(row.choice || row.text)],
    ["范围", row.scope],
    ["理由", row.reason],
    ...(row.based_on?.length ? [["关联主张", row.based_on]] : []),
    ["关联需求", row.requirement_ids],
    ...(row.satisfies ? [["满足程度", htmlVal(enumBadge(row.satisfies))]] : []),
    ...(row.cost_days != null ? [["成本（天）", `${row.cost_days} 天`]] : []),
    ...(row.risk ? [["风险", row.risk]] : []),
    ...(row.tradeoffs ? [["取舍", row.tradeoffs]] : []),
  ]);
}

function roleStances(data, id) {
  const cells = data.matrix?.cells?.filter(row => row.role === id);
  if (cells?.length) return cells;
  const stances = (data.board?.stances || data.disc?.stances)?.[id];
  return stances ? Object.entries(stances).map(([option, stance]) => {
    const reasons = data.options?.find(row => row.id === option)?.stance_reasons?.[id];
    return {option, stance, ...reasons};
  }) : cells;
}

function roleDetail(id, data) {
  const role = data.disc?.roles?.find(row => row.id === id);
  const config = boundModel("requirements", id);
  const focusText = role?.focus || (id === "synthesizer" ? "整合主张并产出候选方案" : null);
  const overview = detailFields([["职责", focusText], ["绑定模型", config?.model || config?.name]]);
  if (id === "synthesizer") {
    return overview + detailList("候选方案", data.options, optionDetail)
      + detailList("关键决策", data.decisions, decisionDetail)
      + detailList("工作包", data.board?.work_packages || data.disc?.work_packages, row =>
        detailFields([["名称", row.name], ["交付物", row.deliverable],
          ["乐观 / 最可能 / 悲观工期", [row.optimistic, row.likely, row.pessimistic]]]))
      + detailList("未采纳主张", data.board?.not_adopted || data.disc?.not_adopted, row =>
        detailButton("claim", row.claim, row.claim) + detailFields([["理由", row.reason]]));
  }
  const claims = data.claims?.filter(row => row.role === id);
  const own = new Set(claims?.map(row => row.id));
  const objections = data.objections?.filter(row => row.role === id || own.has(row.target));
  return overview
    + detailList("提出的主张", claims, row => claimDetail(row, data))
    + detailList("提出或收到的异议与回应", objections, row => objectionDetail(row, data))
    + detailList("候选方案立场", roleStances(data, id), stanceDetail);
}

const SNAPSHOT_GROUP_LABEL = {requirement: "明确要求", constraint: "约束", open: "待澄清"};
const SUBSTEP_ALIASES = {guard: ["guard", "review"], critique: ["critique", "cross_review"]};

function substepDetail(id, data, result) {
  if (id === "snapshot-hash") {
    const snap = result.snapshot;
    const confirmedBy = snap?.confirmed_by || viewJob()?.confirmed_by || "";
    return detailFields([
      ["快照", snap?.snapshot_id || snap?.id],
      ["版本", snap?.version != null ? `v${snap.version}` : null],
      ["确认人", confirmedBy || null],
      ["SHA-256", snap?.hash],
    ]);
  }
  if (id === "snapshot-features") {
    return detailList("功能清单（快照 → 模块桥梁）", result.features?.features, featureDetail, "暂无功能清单");
  }
  if (id === "discussion-human") {
    const job = viewJob() || {};
    const pending = Array.isArray(job.pending_questions) ? job.pending_questions.filter(q => q && q.id) : [];
    const answered = Array.isArray(job.answered_questions) ? job.answered_questions : [];
    return detailList("待答澄清问题", pending, row => detailFields([
      ["编号", row.id],
      ["级别", row.blocking ? "阻断（必答）" : "非阻断（可选）"],
      ["问题", quoteVal(row.text || row.question)],
    ]), "无待答问题")
    + detailList("已答澄清记录", answered, row => detailFields([
      ["编号", row.question_id || row.id],
      ["答复", quoteVal(row.answer || row.text)],
      ["答复人", row.actor],
      ["时间", row.created_at],
    ]), "暂无已答记录");
  }
  if (id === "review-prd") {
    const rev = result.reviews || {};
    const runId = runIdOf();
    const verdict = typeof rev.verdict === "string" ? rev.verdict : (rev.verdict?.reason || "");
    const links = runId && !fullReplay()
      ? `<div class="row-actions">
          <button class="btn ghost small" data-file-url="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=prd">预览正式需求 PRD</button>
          <button class="btn ghost small" data-file-url="/api/download?run_id=${encodeURIComponent(runId)}&amp;artifact=proposal">预览讨论纪要 proposal.md</button>
        </div>`
      : "";
    return detailFields([
      ["推荐基线", currentSpecOf()?.base_draft || rev.verdict?.base_draft],
      ["裁决说明", verdict || null],
      ["正式需求 PRD", result.prd_markdown || result.files?.prd ? "已生成" : "待生成"],
      ["讨论纪要", result.files?.proposal ? "已生成" : "待生成"],
    ]) + links;
  }
  if (id === "spec-input") return detailFields([["基线", currentSpecOf()?.base_draft]]) +
    detailList("功能清单", result.features?.features, featureDetail);
  if (id === "spec-audit") return auditDetails({ collapsible: false });
  if (id === "spec-gate") {
    const p = viewState() || {};
    const spec = currentSpecOf() || p.spec || result.spec || null;
    const gate = specHumanGate();
    const runId = (typeof runIdOf === "function" ? runIdOf() : "") || result.run_id || viewRunDetail()?.id || "";
    const sig = (typeof signatureOf === "function" && runId) ? signatureOf(runId) : null;
    const specId = spec?.spec_id || p.spec_ref?.spec_id || p.spec?.spec_id || null;
    const specVer = spec?.version ?? p.spec?.version ?? p.spec_ref?.version ?? sig?.version ?? null;
    const specStatus = p.spec?.status || spec?.status || "";
    const specConfirmed = gate.state === "done" || specStatus === "confirmed";
    const signStatus = specConfirmed
      ? "已确认"
      : (gate.state === "waiting"
        ? "待人工确认"
        : (gate.state === "failed"
          ? "存在阻断"
          : (SPEC_STATUS_LABEL[specStatus] || gate.text || "待确认")));
    const confirmedBy = sig?.signer || spec?.confirmed_by || p.spec?.confirmed_by || viewRunDetail()?.confirmed_by || null;
    const confirmedAtRaw = sig?.at || spec?.confirmed_at || p.spec?.confirmed_at || viewRunDetail()?.confirmed_at || null;
    const confirmedAt = confirmedAtRaw ? String(confirmedAtRaw).slice(0, 19).replace("T", " ") : null;
    const audits = Array.isArray(result.audits) ? result.audits : [];
    const lastAudit = audits.length ? audits[audits.length - 1] : null;
    const ac = p.spec?.audit_counts || gate.audit?.counts || lastAudit?.counts || result.audit?.counts || null;
    const auditSummary = ac
      ? `阻断 ${ac.blocking || 0} · 重要 ${ac.major || 0} · 轻微 ${ac.minor || 0}`
      : null;
    const rawHash = spec?.hash || p.spec_ref?.hash || p.spec?.hash || result.spec?.hash || null;
    const hashClean = rawHash ? String(rawHash).replace(/^sha256:/i, "") : "";
    const hashDisplay = rawHash
      ? (hashClean.length > 16 ? `sha256:${hashClean.slice(0, 16)}…` : String(rawHash))
      : null;
    const handedOff = Boolean(p.spec && (p.total || tasks().length));
    const handoffStatus = handedOff
      ? "需求模块 → 编排器 已通过"
      : (specConfirmed ? "已签核 · 待编排交接" : "待规格签核交接");
    return detailFields([
      ["规格 ID", specId],
      ["版本", specVer != null ? `v${specVer}` : null],
      ["签核状态", signStatus],
      ["确认人", confirmedBy],
      ["确认时间", confirmedAt],
      ["自审查计数", auditSummary],
      ["SHA-256 哈希", hashDisplay],
      ["编排交接", handoffStatus],
    ]) + `<div class="row-actions"><button type="button" class="btn ghost small" data-stage="spec">前往设计规格页 ↗</button></div>`;
  }
  if (id === "plan-hash") {
    const p = viewState() || {};
    const ref = p.spec_ref || p.spec || currentSpecOf() || result.spec;
    const gate = specHumanGate();
    const specConfirmed = gate.state === "done" || ref?.status === "confirmed";
    const handedOff = Boolean(p.spec && (p.total || tasks().length));
    const statusText = S.handoffError === "SPEC_AUDIT_MISMATCH"
      ? "校验失败"
      : (handedOff ? "需求模块 → 编排器 已通过" : (specConfirmed ? "已签核 · 待编排交接" : "待规格签核交接"));
    const rawHash = ref?.hash || null;
    const hashClean = rawHash ? String(rawHash).replace(/^sha256:/i, "") : "";
    const hashDisplay = rawHash
      ? (hashClean.length > 16 ? `sha256:${hashClean.slice(0, 16)}…` : String(rawHash))
      : null;
    return detailFields([
      ["规格编号", ref?.spec_id],
      ["版本", ref?.version != null ? `v${ref.version}` : null],
      ["SHA-256", hashDisplay],
      ["交接状态", statusText],
    ]) + `<div class="row-actions"><button type="button" class="btn ghost small" data-stage="plan">前往任务计划页 ↗</button></div>`;
  }
  if (id === "plan-split") return detailList("已拆分任务", viewState().tasks, row =>
    detailButton("task", row.task_id, `${row.task_id} ${row.name}`) +
    detailFields([["类型", row.kind], ["交付物", row.deliverable], ["验收项", row.acceptance_items]]));
  if (id === "plan-review") return detailList("计划评审项", viewState().plan_review?.issues, row =>
    detailFields([["类型", row.code], ["严重度", htmlVal(severityBadge(row.severity))], ["任务", row.task_id], ["说明", row.message]]));
  const accepted = SUBSTEP_ALIASES[id] || [id];
  const events = data.events?.filter(event => accepted.includes(event.stage || event.substage));
  const logs = detailList("真实阶段事件", events, row =>
    detailFields([["事件", row.action], ["来源角色", discussionRoleName(row.actor, data)], ["详情", row.detail], ["时间", row.ts]]));
  if (id === "diverge") return logs + detailList("共享主张池", data.claims, row => claimDetail(row, data));
  if (id === "critique" || id === "respond") return logs + detailList("异议与回应",
    id === "respond" ? data.objections?.filter(row => row.response || data.responses?.some(response => response.objection === row.id)) : data.objections,
    row => objectionDetail(row, data));
  if (id === "synthesize") return logs + roleDetail("synthesizer", data);
  if (id === "sign") {
    const signers = data.matrix?.roles || data.disc?.roles;
    return logs + detailList("六角色签署立场", signers, role =>
      detailButton("role", role.id, discussionRoleName(role.id, data)) +
      detailList("候选方案立场", roleStances(data, role.id), stanceDetail));
  }
  if (id === "guard") {
    const consensus = data.board?.consensus || data.disc?.consensus;
    return logs + detailFields([["伪共识检查", data.board?.pseudo_check?.note],
      ["共识结论", consensus?.label || consensus?.state], ["结论依据", consensus?.reason]])
      + detailList("整合复核", data.board?.reviews || data.disc?.reviews, row =>
        detailFields([["复核人", discussionRoleName(row.role, data)], ["主张", row.claim], ["结论", htmlVal(enumBadge(row.verdict))], ["说明", row.note]]))
      + (runIdOf() ? `<button class="btn ghost small" data-file-url="/api/download?run_id=${encodeURIComponent(runIdOf())}&amp;artifact=prd">查看同源 PRD</button>` : "");
  }
  return logs;
}

function inspectorHeader(type, title, subHtml = "") {
  const typeLabel = INSPECT_TYPE_LABEL[type] || "对象详情";
  return `<div class="insp-topbar">
      <span class="badge insp-type-badge">${esc(typeLabel)}</span>
      <button type="button" class="btn ghost small insp-back-btn" data-insp-reset="1">← 返回运行概览</button>
    </div>
    <div class="insp-title">${esc(title)}</div>
    ${subHtml ? `<div class="insp-sub">${subHtml}</div>` : ""}`;
}

function renderContentInspector(sel) {
  const {type, id} = sel;
  const result = {...viewJobResult(), ...viewRunDetail()};
  const data = discussionData();
  let title = id, body;
  switch (type) {
    case "role":
      title = id === "synthesizer" ? "综合者 · synthesizer" : `${discussionRoleName(id, data)} · ${id}`;
      body = roleDetail(id, data);
      break;
    case "substep":
      title = PAN_SUBSTEPS.find(step => step.key === id)?.label ||
        ({"spec-input":"基线与功能清单", "spec-audit":"确定性自审查", "spec-gate":"硬门 1 · 规格确认",
          "snapshot-hash":"SHA-256 快照签发",
          "snapshot-features":"功能清单（快照 → 模块桥梁）", "discussion-human":"人工澄清与待答问题",
          "review-prd":"同源 PRD 与讨论纪要",
          "plan-hash":"规格 SHA-256 校验", "plan-split":"任务拆分", "plan-review":"计划评审"}[id] || id);
      body = substepDetail(id, data, result);
      break;
    case "claim": {
      const row = data.claims?.find(item => item.id === id);
      if (row) body = claimDetail(row, data, false)
        + detailList("关联异议", data.objections?.filter(item => item.target === id), item => objectionDetail(item, data))
        + detailList("关联决策", data.decisions?.filter(item => (item.based_on || []).includes(id)), decisionDetail);
      break;
    }
    case "objection": {
      const row = data.objections?.find(item => item.id === id);
      if (row) body = objectionDetail(row, data, false)
        + (row.target ? detailButton("claim", row.target, `查看 ${row.target}`) : "")
        + detailList("关联决策", data.decisions?.filter(item => (item.based_on || []).some(ref => ref === id || ref === row.target)), decisionDetail);
      break;
    }
    case "snap_group":
    case "snap_item": {
      const snap = result.snapshot;
      const items = snap?.items?.filter(item => type === "snap_group" ? item.type === id : item.id === id);
      title = SNAPSHOT_GROUP_LABEL[id] || id;
      body = detailList("快照条目", items, row => detailFields([["编号", row.id], ["条目原文", quoteVal(row.text)],
        ["优先级", priorityText(row.priority) || row.priority], ["来源", row.source?.section], ["来源摘录", row.source?.excerpt], ["验收", row.acceptance]]));
      break;
    }
    case "draft": {
      const drafts = result.drafts?.filter(row => id === "all" || row.group === id || row.draft_id === id);
      title = id === "all" ? "方案草案" : `方案草案 · ${id}`;
      body = drafts?.map(row => detailFields([["方案", row.group], ["目标", row.objective], ["摘要", row.summary],
        ["承诺工期（天）", row.commit_days ?? row.estimate?.commit_days], ["被否需求", row.declined_requirements]])
        + detailList("全部决策", row.decisions, decisionDetail) + draftDeclines(row)).join("");
      const tradeoffs = result.tradeoffs ?? viewJobResult()?.tradeoffs ?? viewRunDetail()?.tradeoffs;
      body = (body || "") + detailList("A/B 取舍", tradeoffs?.items, row =>
        detailFields([["关联需求", row.requirement_id], ["A 的选择", row.a?.choice], ["B 的选择", row.b?.choice],
          ["工期差（天）", row.delta_days], ["取舍说明", row.summary]]));
      break;
    }
    case "review_group": {
      const groups = Object.entries(result.reviews?.drafts || {}).filter(([group]) => id === "all" || group === id);
      title = id === "all" ? "多维加权评分" : `${id} · 评分明细`;
      const verdict = result.reviews?.verdict;
      body = detailFields([["基线选择", verdict?.base_draft], ["裁决理由", verdict?.reason]]) + groups.map(([group, row]) => detailFields([["评审方案", group], ["加权总分", row.weighted], ["结论", row.summary]])
        + detailList("评分维度", row.criteria, criterion => detailFields([
          ["维度", criterion.label || criterion.key], ["评审人", criterion.reviewer], ["权重", criterion.weight],
          ["得分", criterion.score], ["理由", criterion.reason]])) + disagreementDetails(row.disagreements)).join("");
      break;
    }
    case "edge": {
      const edge = edges().find(row => row.from === sel.from && row.to === sel.to && row.type === sel.edgeType);
      title = edge ? `${edge.from} → ${edge.to}` : "依赖边";
      if (edge) body = detailFields([
        ["起点编号", edge.from], ["起点任务", taskById(edge.from)?.name],
        ["终点编号", edge.to], ["终点任务", taskById(edge.to)?.name],
        ["依赖类型", EDGE_STYLE[edge.type]?.label || edge.type], ["依赖理由", edge.reason]
      ]);
      break;
    }
    case "module": {
      const modules = currentSpecOf()?.modules?.filter(row => id === "all" || row.id === id);
      title = id === "all" ? "设计规格 · 模块拆解" : modules?.[0]?.name || id;
      body = detailList("模块详情", modules, row => detailFields([["模块", row.id], ["名称", row.name],
        ["职责", row.responsibility], ["写路径", row.write_paths], ["估时（天）", row.estimate_days], ["关联需求", row.requirement_ids]])
        + detailList("完整接口", row.interfaces, iface => typeof iface === "string" ?
          detailFields([["名称", iface], ["输入", null], ["输出", null]]) :
          detailFields([["名称", iface.name], ["输入", iface.input ?? iface.inputs], ["输出", iface.output ?? iface.outputs]]))
        + detailList("全部验收项", row.acceptance_items, item => esc(detailText(item))));
      break;
    }
    case "delivery_bucket": {
      const matches = delivery()?.items?.filter(row => (row.acceptance || acceptanceOf(row, taskById(row.task_id))) === id);
      title = {passed: "已通过", unverified: "未验证", failed: "失败"}[id] || id;
      body = detailList("交付任务", matches, row => {
        const task = taskById(row.task_id);
        return detailButton("task", row.task_id, `${row.task_id} ${task?.name || ""}`)
          + detailFields([["交付备注", row.note], ["产物编号", row.artifact_ids]])
          + detailList("命令证据", task?.evidence, evidence => detailFields([
            ["命令", evidence.command], ["退出码", evidence.exit_code], ["耗时（ms）", evidence.duration_ms], ["输出摘要", evidence.stdout_tail]]));
      });
      break;
    }
  }
  $("#inspector").innerHTML = `${inspectorHeader(type, title)}${body || '<p class="insp-empty">未提供</p>'}`;
}

function selectInspection(el) {
  const {inspectType: type, inspectId: id} = el.dataset;
  if (type === "task") { selectTask(id); return; }
  S.selected = {type, id};
  renderInspector();
  document.querySelectorAll("[data-inspect-type]").forEach(node => {
    node.classList.toggle("inspect-selected", node.dataset.inspectType === type && node.dataset.inspectId === id);
  });
}

function renderInspector() {
  const sel = S.selected;
  const panel = $("#inspector");
  const open = Boolean(sel);
  document.body.classList.toggle("inspector-open", open);
  if (!panel) return;
  if (!open) { panel.innerHTML = ""; return; }
  if (sel.type === "stage") { renderStageInspector(sel.id); return; }
  if (sel.type === "task") { renderTaskInspector(sel.id); return; }
  renderContentInspector(sel);
}

/* 默认检查器：运行概览（不选对象时也有信息，不显示空框） */
function renderRunOverview() {
  const p = viewState() || {};
  const stages = computeStages();
  const done = stages.filter((s) => s.state === "done").length;
  const gates = gateSummary();
  const visibleEvents = viewEvents();
  const recent = visibleEvents.slice(-5).reverse();
  $("#inspector").innerHTML = `
    <div class="insp-topbar"><span class="badge kind">运行概览</span></div>
    <div class="insp-title">${esc(p.instance_id || viewRunDetail()?.id || "未绑定运行")}</div>
    <div class="insp-sub">${esc(INSTANCE_LABEL[p.status] || p.status || "—")} · ${done}/9 阶段完成</div>
    <div class="insp-section"><h4>运行</h4>
      <dl class="insp-kv">
        <dt>计划</dt><dd class="mono">${esc(p.plan_id || "未提供")}${p.plan_version != null ? " v" + esc(p.plan_version) : ""}</dd>
        <dt>规格</dt><dd class="mono">${esc(p.spec_version || "未提供")}</dd>
        <dt>模式</dt><dd>${esc(p.mode || "未提供")}</dd>
        <dt>进度</dt><dd>${esc(p.done ?? 0)}/${esc(p.total ?? 0)} · ${esc(p.percent ?? 0)}%</dd>
        <dt>人工门</dt><dd>${p.waiting_on ? esc(GATE_LABEL[p.waiting_on.gate_type] || p.waiting_on.gate_type) + "：" + esc(p.waiting_on.object_id) : "无"}</dd>
      </dl>
      ${p.waiting_on && isRecheckGateType(p.waiting_on.gate_type) && S.mode === "live"
        ? `<div class="insp-actions">${recheckGateButtons(p.waiting_on, true)}</div>` : ""}
    </div>
    <div class="insp-section"><h4>质量门禁</h4>
      <ul class="insp-list">${gates.map((g) => `<li>${esc(g.label)}：${g.state === "ok" ? "通过" : g.state === "warn" ? "待处理" : "未提供"}
        <span class="muted">${esc(g.detail)}</span></li>`).join("")}</ul>
    </div>
    <div class="insp-section"><h4>最近事件</h4>
      ${recent.length ? `<ul class="insp-list">${recent.map((e) => `<li>
        <span class="mono">#${e.seq} ${fmtClock(e.ts)}</span> ${esc(formatEventAction(e.action))}
        ${e.detail ? `<div class="muted">${esc(detailText(e.detail))}</div>` : ""}</li>`).join("")}</ul>`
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

function eventsForStage(events, stageKey) {
  // Live events lack phase. Carry the last known stage forward in sequence order.
  let context = null;
  return events.filter(e => {
    const action = e.action || "";
    const direct = (action.startsWith("t_acc_") || action.startsWith("scaffold_")
      || action.startsWith("profile_")
      || action.startsWith("manifest_") || action.startsWith("assembly_")) ? "execution" : ACTION_STAGE[action];
    const explicit = e.stage || e.phase;
    const gate = ["human_gate_entered", "human_gate_exited", "decision_recorded"].includes(action);
    const stage = direct || explicit || (gate && (e.gate_type ? gateStage(e.gate_type) : context || viewState().phase));
    if (stage) context = stage;
    return stage === stageKey;
  });
}

function renderStageInspector(stageKey) {
  const stage = computeStages()[STAGE_INDEX[stageKey]];
  const cond = STAGE_COND[stageKey] || {};
  const related = eventsForStage(viewEvents(), stageKey).slice(-8).reverse();
  const waiting = (viewState() || {}).waiting_on || null;
  const showRecheckActions = stageKey === "execution" && S.mode === "live"
    && waiting && isRecheckGateType(waiting.gate_type);
  const host = $("#inspector");
  const sourceNote = stage.src === "req"
    ? (viewJob() ? "数据来自 /api/job（需求模块）"
      : (!reqMissing()
        ? "已从运行目录恢复需求产物（/api/run）"
        : ((loadRunContext() || {}).entry === "idea"
          ? "需求分析结果已不在服务端内存（重启会丢失），运行详情仍可查看；需要重建请重新发起需求分析"
          : "本次从规格入口进入，需求分析未参与（无 /api/job）")))
    : "数据来自 /api/progress（编排器）";
  host.innerHTML = `
    ${inspectorHeader("stage", stage.name, `${esc(STAGE_STATE_LABEL[stage.state] || stage.state)} · ${esc(stage.meta)}`)}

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
      <p class="insp-hint">${stageOps(stageKey)}</p>
      ${showRecheckActions ? `<div class="insp-actions">${recheckGateButtons(waiting, true)}</div>` : ""}</div>

    <div class="insp-section"><h4>本阶段事件</h4>
      ${related.length
        ? `<ul class="insp-list">${related.map((e) => `<li>
            <span class="mono">#${e.seq} ${fmtClock(e.ts)}</span> ${esc(formatEventAction(e.action))}
            <div class="muted">${esc(detailText(e.detail))}</div></li>`).join("")}</ul>`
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
    host.innerHTML = `${inspectorHeader("task", taskId, "任务不在当前快照中")}
      <div class="insp-section"><p class="insp-hint">可能已被变更删除，或当前阶段尚未生成任务。</p></div>`;
    return;
  }
  const evidence = Array.isArray(task.evidence) ? task.evidence : null;
  const related = viewEvents()
    .filter((e) => e.object_id === task.task_id || task.artifact_ids?.includes(e.object_id)).reverse();
  const relatedDecisions = (decisions() || []).filter((d) => d.target_id === task.task_id);
  const liveState = viewState() || {};
  const isGateObject = liveState.waiting_on
    && liveState.waiting_on.object_id === task.task_id;
  const isRecheckGate = Boolean(isGateObject && isRecheckGateType(liveState.waiting_on.gate_type));
  const baseOps = OP_MATRIX[task.status] || [];
  const ops = isTaskExecutionGate(liveState.waiting_on, task.task_id)
    ? Array.from(new Set([...baseOps, "approve", "return", "skip", "terminate"]))
    : baseOps;
  const paused = (liveState.paused_tasks || []).includes(task.task_id);
  const canPause = !paused && ["pending", "running"].includes(task.status) && S.mode === "live";
  const canResume = paused && S.mode === "live";

  host.innerHTML = `
    ${inspectorHeader("task", task.name, `${esc(task.task_id)} · ${esc((task.design_refs || [])[0] || "M-未提供")} · ${badge(task.status)}`)}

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
          ? `<span class="mono">${task.write_paths.map(esc).join("<br>")}</span>` : ((task.kind || "code") === "code" ? "默认按任务号落盘" : "—（该任务不写文件）")}</dd>
        <dt>估时</dt><dd>${task.estimate_days != null ? esc(task.estimate_days) + " 天" : MISSING}</dd>
        <dt>kind</dt><dd>${missingIf(task.kind)}</dd>
        <dt>执行尝试</dt><dd class="mono">${esc(task.execution?.dispatch_id || "历史记录未提供")}</dd>
        <dt>进程状态</dt><dd>${esc(task.execution?.process_state || "未提供")}</dd>
        <dt>证据状态</dt><dd>${task.evidence_current ? "本轮证据已记录；以项目验收为准" : "需要本轮验证"}</dd>
        ${task.change_context ? `<dt>变更目的</dt><dd>${esc(task.change_context.summary || "")}</dd>` : ""}
        <dt>时间</dt><dd class="mono">${fmtClock(task.started_at)} → ${fmtClock(task.finished_at)}</dd>
      </dl>
    </div>

    <div class="insp-section"><h4>产物与证据</h4>
      ${(task.artifact_ids || []).length
        ? `<ul class="insp-list">${task.artifact_ids.map((id) => `<li class="mono">${esc(id)}</li>`).join("")}</ul>`
        : `<p class="insp-empty">产物未提供</p>`}
      ${evidence && evidence.length
        ? evidence.map(commandEvidenceDetail).join("")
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
            ${esc(e.action)}<div class="muted">${esc(detailText(e.detail))}</div></li>`).join("")}</ul>`
        : `<p class="insp-empty">无该任务事件</p>`}
    </div>

    <div class="insp-section"><h4>操作</h4>
      <div class="insp-actions">
        ${isRecheckGate
          ? (S.mode === "live"
            ? recheckGateButtons(liveState.waiting_on, false)
            : `<button class="btn primary" disabled title="回放只读">${String(liveState.waiting_on.gate_type || "").startsWith("t_acc_") ? "重新验收" : "重新检查"}</button>`)
          : `${["approve", "return", "retry", "skip"].map((op) => {
          const allowed = ops.includes(op);
          return `<button class="btn ${op === "approve" ? "primary" : (op === "return" ? "ghost" : "ghost")}"
            data-op="${op}" ${allowed && S.mode === "live" ? "" : "disabled"}
            title="${allowed ? "" : opReason(task, op)}">${OP_LABEL[op]}</button>`;
        }).join("")}
        ${canPause ? `<button class="btn ghost" data-op="pause">暂停</button>` : ""}
        ${canResume ? `<button class="btn ghost" data-op="resume">恢复</button>` : ""}
        <button class="btn danger" data-op="terminate" ${ops.includes("terminate") && S.mode === "live" ? "" : "disabled"}
          title="${ops.includes("terminate") ? "" : opReason(task, "terminate")}">终止</button>`}
      </div>
      <p class="insp-hint">${S.mode === "replay" ? "回放只读：所有写操作已禁用。"
        : (isRecheckGate
          ? `当前人工门对象：${esc(humanGateTitle(liveState.waiting_on.gate_type))}（点击「${String(liveState.waiting_on.gate_type || "").startsWith("t_acc_") ? "重新验收" : "重新检查"}」触发重新检查；不支持任务级 retry）。`
          : (isGateObject ? `当前人工门对象：${esc((liveState.waiting_on.gate_type))}` : "按钮可用性由对象状态决定（文档表 9）；禁用时有原因提示。"))}</p>
    </div>`;

  $$("#inspector [data-op]").forEach((btn) => {
    btn.addEventListener("click", () => onTaskOp(btn.dataset.op, task));
  });
}

function opReason(task, op) {
  if (S.mode === "replay") return "回放只读";
  const waiting = (viewState() || {}).waiting_on || null;
  if (isTaskExecutionGate(waiting, task.task_id)
    && ["approve", "return", "skip", "terminate"].includes(op)) return "";
  const allowed = OP_MATRIX[task.status] || [];
  if (allowed.includes(op)) return "";
  return `${STATUS[task.status] ? STATUS[task.status].text : task.status} 状态不允许「${OP_LABEL[op]}」`;
}

/* ---------------------------------------------------------------- 8. 渲染：状态栏与回放条 */
function renderStatusbar() {
  $("#statusPaused").hidden = !isPaused();
  const p = viewState() || {};
  const req = (S.health && S.health.requirements) || null;
  const orch = (S.health && S.health.orchestrator) || null;
  const backendOk = Boolean(orch && orch.ok && (!req || req.ok));
  const backendText = backendOk
    ? '<span class="ok">●</span> 后端在线'
    : (orch && orch.ok
      ? '<span class="warn">●</span> 后端部分不可用'
      : '<span class="bad">●</span> 后端不可用');
  const backendEl = $("#sbBackend");
  setHTMLIfChanged(backendEl, backendText);
  if (backendEl) {
    backendEl.title = `编排器 ${orch && orch.ok ? (orch.upstream || "在线") : "不可用"} · 需求模块 ${req && req.ok ? "在线" : "不可用"}`;
  }

  const storage = p.storage || (!fullReplay() && S.summary?.storage);
  const storageEl = $("#sbStorage");
  if (storageEl) {
    storageEl.hidden = !storage || storage === "未启用";
    storageEl.textContent = storage ? `存储 ${storage}` : "";
  }
  const planEl = $("#sbPlan");
  if (planEl) {
    const hasPlan = Boolean(p.plan_id);
    planEl.hidden = !hasPlan;
    const phaseLabel = p.phase ? ` · 阶段 ${p.phase}` : "";
    planEl.textContent = hasPlan
      ? `计划 ${p.plan_id}${p.plan_version != null ? " v" + p.plan_version : ""}${phaseLabel}` : "";
  }
  /* 规格用 Progress.spec（编排器当前装配），缺失时才用需求模块的结果 */
  const liveSpec = p.spec || null;
  const specResult = (getResult() || {}).spec || null;
  const specId = (liveSpec && liveSpec.spec_id)
    || (specResult && (specResult.id || specResult.spec_id)) || "";
  const specStatus = (liveSpec && liveSpec.status) || (specResult && specResult.status);
  const specEl = $("#sbSpec");
  if (specEl) {
    specEl.hidden = !specId;
    specEl.textContent = specId
      ? `规格 ${specId}`
        + `${liveSpec && liveSpec.version != null ? " v" + liveSpec.version : ""}`
        + `${specStatus ? " · " + specStatus : ""}` : "";
  }

  const gates = gateSummary();
  const ok = gates.filter((g) => g.state === "ok").length;
  const warn = gates.filter((g) => g.state === "warn").length;
  const unknown = gates.filter((g) => g.state === "unknown").length;
  const gatesEl = $("#sbGates");
  if (gatesEl) {
    gatesEl.hidden = ["discussion", "snapshot", "draft", "review"].includes(S.stage);
  }
  setHTMLIfChanged($("#sbGates"), `质量门禁：<span class="${warn ? "warn" : "ok"}">${ok} 通过</span>`
    + (warn ? ` · <span class="warn">${warn} 待处理</span>` : "")
    + (unknown ? ` · <span class="muted">${unknown} 未提供</span>` : ""));

  const stall = computeExecutionStall(p);
  let stallEl = $("#statusStall");
  if (!stallEl && stall) {
    const bar = document.querySelector(".statusbar");
    const syncEl = $("#sbSync");
    if (bar && typeof bar.insertBefore === "function" && typeof document.createElement === "function") {
      stallEl = document.createElement("span");
      stallEl.id = "statusStall";
      stallEl.className = "stall-badge";
      bar.insertBefore(stallEl, syncEl || null);
    }
  }
  if (stallEl) {
    stallEl.hidden = !stall;
    if (stall) {
      stallEl.textContent = `⚠ 疑似卡住 · ${stall.minutes}分${stall.seconds}秒无进展`;
      stallEl.title = executionStallMessage(stall);
    } else {
      stallEl.textContent = "";
      stallEl.title = "";
    }
  }

  const stale = S.lastSync ? (Date.now() - S.lastSync) / 1000 : null;
  setHTMLIfChanged($("#sbSync"), S.mode === "replay"
    ? `回放位置 seq ${esc(S.replay ? S.replay.seq : "—")} / ${replayMax()}`
    : (stale == null ? "同步 —"
      : `<span class="${stale > 15 ? "bad" : stale > 5 ? "warn" : "ok"}">同步 ${stale.toFixed(1)}s 前</span>`));
}

function renderReplayBar() {
  const banner = $("#replayBanner");
  if (banner) {
    if (S.mode === "replay" && S.replay) {
      const max = replayMax();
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
  const maxSeq = replayMax();
  const range = $("#replayRange");
  range.max = String(maxSeq);
  range.value = String(S.replay ? S.replay.seq : 0);
  const seq = S.replay?.seq;
  const replay = fullReplay();
  const action = replay?.action || (seq === 0 ? "初始态" : viewEvents().find(event => event.seq === seq)?.action);
  const stage = replay && STAGES[STAGE_INDEX[replay.stage]];
  $("#replayPos").textContent = [`seq ${seq ?? "—"} / ${maxSeq}`, stage?.label, action].filter(Boolean).join(" · ");
  for (const button of $("#replayMilestones").querySelectorAll("button")) {
    const marker = replay?.index.milestones?.[button.dataset.replayMilestone];
    button.hidden = marker == null;
    button.onclick = marker == null ? null : () => enterReplay(marker);
  }
}

/* ---------------------------------------------------------------- 9. 交互 */
function selectTask(taskId) {
  S.selected = { type: "task", id: taskId };
  render();
}
function selectStage(stageKey) {
  if (stageKey !== "discussion") S.feedbackDiscussion = null;
  S.stage = stageKey;
  S.view = stageKey === "graph" ? "graph" : "process";
  S.selected = null;
  history.replaceState(null, "", `#stage=${stageKey}&view=${S.view}`);
  render();
}
function selectView(view) {
  if (view === "records") { S.view = "records"; S.selected = null; history.replaceState(null, "", "#view=records"); void loadRecords(true); render(); return; }
  if (view === "overview") { S.view = "overview"; S.selected = null; history.replaceState(null, "", "#view=overview"); render(); return; }
  if (view === "panorama") { S.view = "panorama"; S.selected = null; render(); return; }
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
    ? `<table class="grid"><thead><tr><th>规则</th><th>严重度</th><th>任务</th><th>说明</th></tr></thead><tbody>
        ${issues.map((i) => `<tr><td class="mono">${esc(i.code)}</td><td>${i.severity ? severityBadge(i.severity) : "—"}</td>
          <td class="mono">${esc(i.task_id || "—")}</td><td>${esc(i.message || "")}</td></tr>`).join("")}
       </tbody></table>`
    : `<p class="insp-empty">计划评审无问题${review ? "" : "（Progress.plan_review 未提供）"}。</p>`;
  return `<section class="section"><header>
      <h3>计划审批${isPlanGate ? " · 等待批准" : ""}</h3>${issues.length ? `<span class="pill ${isPlanReviewHandled(p) ? "done" : "waiting"}">计划评审 · ${planReviewText(p, issues.length)}</span>` : ""}<span class="grow"></span>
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

/* t_acc_* / scaffold_failed 人工门操作：approve 触发重新验收/重新检查，reject 需理由中止 */
async function onRecheckGateOp(op, gate) {
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  const waiting = (viewState() || {}).waiting_on || null;
  const activeGate = (waiting && isRecheckGateType(waiting.gate_type)) ? waiting : gate;
  if (!activeGate || !isRecheckGateType(activeGate.gate_type)) {
    toast("当前没有待处理的验收/装配人工门", "error");
    return;
  }
  const gt = String(activeGate.gate_type || "");
  const isTacc = gt.startsWith("t_acc_");
  const objectId = activeGate.object_id || gt;
  if (op === "approve") {
    const label = isTacc ? "重新验收" : "重新检查";
    await sendEvent({
      type: "human_op",
      action: "approve",
      operator: "web",
      reason: "人工确认重新检查",
    }, label);
    return;
  }
  if (op === "reject") {
    openModal({
      title: `${isTacc ? "驳回 / 中止验收" : "驳回 / 中止装配"}：${objectId}`,
      hint: "驳回并中止后，当前实例将进入 blocked 状态；必须填写理由。",
      needReason: true,
      requireText: true,
      reasonLabel: "理由（必填）",
      onOk: async (reason) => {
        await sendEvent({
          type: "human_op",
          action: "reject",
          operator: "web",
          reason,
        }, isTacc ? "驳回验收" : "驳回装配");
      },
    });
  }
}

/* 人工操作：审批 / 退回 / 重试 / 跳过 / 暂停 / 恢复 / 终止 */
function onTaskOp(op, task) {
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  const waiting = (viewState() || {}).waiting_on || null;
  if (waiting && isRecheckGateType(waiting.gate_type) && waiting.object_id === task.task_id) {
    if (op === "retry") {
      toast("当前处于验收/装配人工门，请点击「重新验收 / 重新检查」触发重检", "error");
      return;
    }
    if (["approve", "reject", "return", "terminate"].includes(op)) {
      onRecheckGateOp(op === "approve" ? "approve" : "reject", waiting);
      return;
    }
  }
  const label = OP_LABEL[op] || op;
  /* 任务级「退回」在编排器里是 reject（plan 级退回才带 return_to） */
  const action = op === "return" ? "reject" : op;
  const needReason = ["return", "skip", "terminate"].includes(op);
  openModal({
    title: `${label}：${task.task_id} ${task.name}`,
    hint: op === "approve" ? "批准后该任务进入 done，下游解锁。"
      : op === "return" ? "退回会把任务置为 blocked，并级联阻塞下游。"
        : op === "terminate" ? "终止后该任务不再推进；已产生的产物保留。"
          : op === "retry" ? "重试会把任务重新入队。"
          : op === "pause" ? "暂停后等待恢复，已经开始的命令会自然收尾。"
            : op === "resume" ? "允许该任务继续推进。" : "跳过会阻塞其下游。",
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
      if (op === "retry") {
        /* 第 5 项：重试要有明确的「正在返修」状态；失败必须报错，不能静默 */
        S.retryingTask = task.task_id;
        S.retryError = "";
        render();
        try {
          await postJson("/api/events", packet);
          toast(`重试 ${task.task_id} 已提交，正在返修…`, "ok");
          await pollProgress();
        } catch (error) {
          const message = errorMessage(error);
          S.retryError = `${task.task_id} 重试失败：${message}`;
          S.retryingTask = "";
          render();
          toast(S.retryError, "error");
          throw new Error(message);
        } finally {
          setTimeout(() => {
            if (S.retryingTask === task.task_id) { S.retryingTask = ""; render(); }
          }, 6000);
        }
        return;
      }
      await sendEvent(packet, `${label} ${task.task_id}`);
    },
  });
}

function confirmDelivery(ok) {
  const dlv = delivery();
  if (S.mode === "replay") { toast("回放只读", "error"); return; }
  if (ok && viewState()?.delivery_gate?.can_confirm !== true) {
    toast((viewState()?.delivery_gate?.reasons || ["请先取得当前版本的验收结果"]).join("；"), "error");
    return;
  }
  if (ok) {
    /* OLD-02：有未验证项或真实产物为 0 时，交付确认必须二次确认（防止零源码假绿） */
    const risk = progressStats().risky ? deliveryRiskText() : "";
    if (risk) {
      openModal({
        title: "交付存在风险，需要二次确认",
        hint: `当前：${risk}。确认后实例进入 completed，风险会写入决策记录。`,
        needReason: false,
        requireText: true,
        textLabel: "如仍要交付，请输入「确认交付」四个字",
        textValue: "",
        reasonLabel: "备注（可选）",
        onOk: async (note, text) => {
          if ((text || "").trim() !== "确认交付") throw new Error("请输入「确认交付」四个字以确认");
          await sendEvent({
            type: "human_op", action: "approve", target_type: "delivery",
            object_id: dlv ? dlv.delivery_id : undefined, operator: "web",
            reason: [note, `风险二次确认：${risk}`].filter(Boolean).join("；"), priority: "high",
          }, "确认交付");
        },
      });
      return;
    }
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
  const affectedHint = affected.length ? ` 当前未完成任务：${affected.join("、")}。` : "";
  openModal({
    title: "退回交付（不会自动返修）",
    hint: `退回后会将本次交付标记为「已退回」，实例转入「阻塞（待返修）」状态，不会自动重跑任务（旧产物保留）。${affectedHint}退回后请点击「发起返修 / 变更」重新打开目标任务进行返修（后端会自动保存返修前检查点并重跑以生成新交付）。`,
    needReason: true, requireText: true, reasonLabel: "退回理由（必填）",
    onOk: async (reason) => sendEvent({
      type: "human_op", action: "reject", target_type: "delivery",
      object_id: dlv ? dlv.delivery_id : undefined, operator: "web",
      reason, priority: "high",
    }, "驳回交付"),
  });
}

async function sendEvent(packet, label) {
  try {
    if (packet.target_type === "delivery") {
      await postJson("/api/delivery/confirm", {delivery_id: packet.object_id, action: packet.action,
        reason: packet.reason, operator: packet.operator, evidence_hash: viewState()?.delivery_gate?.evidence_hash});
    } else {
      await postJson("/api/events", packet);
    }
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
  const { title, hint, content, confirmLabel, needReason, requireReason, reasonLabel, reasonPlaceholder, requireText, textLabel, textValue, onOk } = opts;
  const reasonRequired = requireReason !== undefined
    ? Boolean(requireReason)
    : Boolean(requireText && needReason !== false);
  $("#modalTitle").textContent = title;
  $("#modalHint").textContent = hint || "";
  $("#modalReasonField").hidden = needReason === false;
  $("#modalReasonLabel").textContent = reasonLabel || "理由";
  $("#modalReason").value = "";
  $("#modalReason").placeholder = reasonPlaceholder || (reasonRequired ? "写清原因，会写入决策记录" : "可选填写备注，会写入决策记录");
  const previewField = $("#modalPreview");
  if (previewField) {
    previewField.hidden = !content;
    previewField.innerHTML = content || "";
  }
  const textField = $("#modalTextField");
  if (textField) textField.remove();
  if (textValue !== undefined || (requireText && needReason === false)) {
    const wrap = document.createElement("label");
    wrap.className = "field";
    wrap.id = "modalTextField";
    wrap.innerHTML = `<span>${esc(textLabel || "文本")}</span><textarea id="modalText" rows="4"></textarea>`;
    $("#modalReasonField").before(wrap);
    wrap.querySelector("textarea").value = textValue ?? "";
  }
  $("#modalError").hidden = true;
  $("#modalOk").hidden = !onOk;
  $("#modalOk").textContent = confirmLabel || "确认";
  const cancelButton = $("#modalCancel");
  if (cancelButton) cancelButton.textContent = onOk ? "取消" : "关闭";
  $("#modalOk").disabled = false;
  modalHandler = onOk ? async () => {
    const reason = $("#modalReason").value.trim();
    const textEl = $("#modalText");
    const text = textEl ? textEl.value.trim() : undefined;
    if (reasonRequired && !reason) { showModalError("理由必填"); return; }
    if (textEl && !text) { showModalError("文本不能为空"); return; }
    $("#modalOk").disabled = true;
    try {
      await onOk(reason, text);
      closeModal();
    } catch (error) {
      showModalError(errorMessage(error));
    } finally {
      $("#modalOk").disabled = false;
    }
  } : null;
  $("#modal").hidden = false;
  setTimeout(() => {
    if ($("#modal").hidden) return;
    const textInput = $("#modalText");
    if (textInput) textInput.focus();
    else if (!$("#modalReasonField").hidden) $("#modalReason").focus();
    else cancelButton?.focus();
  }, 30);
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
  return params.get("job") || params.get("job_id") || S.jobId || "";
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
  if (view && ["overview", "records", "process", "graph", "board", "panorama"].includes(view)) S.view = view;
  return replay;
}

/* ---------------------------------------------------------------- 新建运行：入口 1 / 入口 2 */
const NR = { jobId: "", tab: "idea", busy: false, fileRead: null };
let specHandoffBusy = false;

function setNrTab(tab) {
  NR.tab = tab === "spec" ? "spec" : "idea";
  $("#nrTabIdea").classList.toggle("on", NR.tab === "idea");
  $("#nrTabSpec").classList.toggle("on", NR.tab === "spec");
  $("#nrPaneIdea").hidden = NR.tab !== "idea";
  $("#nrPaneSpec").hidden = NR.tab !== "spec";
  $("#newRunHint").textContent = NR.tab === "idea"
    ? "入口 1：需求文本 → 讨论 → 规格 → 计划。"
    : "入口 2：导入已审定的规格 JSON 或需求模块导出的 Markdown，校验后生成计划。";
}

function serverHasLlmConfig() {
  const payload = S.health && S.health.requirements && S.health.requirements.payload;
  return !!(payload && (payload.llm_configured || payload.mode === "live"));
}

function reqHasCliConfig() {
  return !!(S.health && S.health.requirements && S.health.requirements.payload && S.health.requirements.payload.cli_configured);
}

function useReqCliBackend(live) {
  if (!live) return false;
  const defaultId = models.bindings?.requirements?.default;
  if (defaultId) {
    const profile = Array.isArray(models.profiles)
      ? models.profiles.find(p => p && p.id === defaultId)
      : null;
    if (profile) return profile.mode === "cli";
    return false;
  }
  return reqHasCliConfig() && (!serverHasLlmConfig() || orchBackend === "cli");
}

function openNewRun(tab) {
  if (NR.busy) return;
  setNrTab(tab || "idea");
  NR.fileRead = null;
  $("#nrSpecName").textContent = "没有选择文件";
  const st = viewState() || {};
  const running = st.status && st.status !== "created";
  const proj = activeProject();
  const newProjBox = $("#nrNewProject");
  const projNameInput = $("#nrProjectName");
  const projNameField = $("#nrProjectNameField");
  if (newProjBox) newProjBox.checked = Boolean(running || S.job || runIdFromUrl() || !S.activeProjectId);
  if (projNameInput) projNameInput.value = "";
  if (projNameField && newProjBox) projNameField.hidden = !newProjBox.checked;
  $("#nrInstance").textContent = running
    ? `当前工程「${proj?.name || "未命名工程"}」（${st.instance_id || ""} · ${INSTANCE_LABEL[st.status] || st.status}）。勾选上方“新建隔离工程”会保留当前工程并切到新空间；取消勾选则会重置当前工程。`
    : `当前工程「${proj?.name || "未命名工程"}」处于空闲状态，可直接启动或新建独立工程。`;
  $("#nrIdea").value = "";
  $("#nrConfirmedBy").value = "";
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

function createEmptyProgress() {
  return {
    status: "created",
    phase: "",
    done: 0,
    total: 0,
    failed: 0,
    blocked: 0,
    running: 0,
    pending: 0,
    skipped: 0,
    tasks: [],
    edges: [],
    layers: [],
    decisions: [],
    delivery: null,
    waiting_on: null,
    plan_id: null,
    plan_version: null,
    plan_review: null,
    graph_id: null,
    spec: null,
    event_log: [],
    next_since: 0,
  };
}

function isCleanOrchestratorState() {
  const raw = S.progress || (typeof viewState === "function" ? viewState() : null);
  if (!raw || raw.status !== "created") return false;
  if (Number(raw.total) > 0) return false;
  if (Array.isArray(raw.tasks) && raw.tasks.length > 0) return false;
  if (raw.plan_id || raw.spec || raw.delivery) return false;
  if (Array.isArray(S.events) && S.events.length > 0) return false;
  return true;
}

async function resetPreviousRun(status) {
  if (isCleanOrchestratorState()) return;
  const raw = S.progress || (typeof viewState === "function" ? viewState() : null) || {};
  const label = raw.status ? (INSTANCE_LABEL[raw.status] || raw.status) : "检查残留状态";
  if (status) status.textContent = `重置上一轮（${label}）…`;
  const resetRes = await postJson("/api/reset", {});
  workspaceGeneration++;
  jobLoading = false;
  S.mode = "live";
  S.betaLoaded = false;
  S.betaLoading = false;
  S.beta = null;
  S.verifyLogs = null;
  S.records = null;
  S.recordsAt = 0;
  S.progress = (resetRes && typeof resetRes.progress === "object" && resetRes.progress)
    ? resetRes.progress
    : createEmptyProgress();
  S.liveSpec = null;
  S.liveSpecKey = "";
  S.liveSpecLoading = "";
  S.runPreview = null;
  S.events = [];
  S.cursor = 0;
  S.progressRun = "";
  S.cursorForReplay = 0;
  S.replay = null;
  S.job = null;
  S.jobResult = null;
  S.runDetail = null;
  S.workspace = [];
  S.workspaceRoot = "";
  S.workspaceLoaded = false;
  S.lastDoneCount = 0;
  S.lastWorkspaceKey = "";
  S.summary = null;
  S.summaryState = "";
  S.handoffError = "";
  S.planVersion = null;
  S.selected = null;
  const url = new URL(location.href);
  url.searchParams.delete("job");
  url.searchParams.delete("run");
  history.replaceState(null, "", url);
  render(true);
}

function formatApiError(error, fallback = "请求失败") {
  const body = (error && error.body && typeof error.body === "object") ? error.body : null;
  const rawErr = body && body.error;
  const errObj = rawErr && typeof rawErr === "object" ? rawErr : null;
  const rawCode = (error && error.code)
    || (errObj && errObj.code)
    || (typeof rawErr === "string" ? rawErr : "");
  const code = typeof rawCode === "string"
    ? rawCode.trim()
    : (rawCode && typeof rawCode === "object" && typeof rawCode.code === "string" ? rawCode.code.trim() : "");
  const msg = String(
    (body && typeof body.message === "string" && body.message.trim())
    || (errObj && typeof errObj.message === "string" && errObj.message.trim())
    || (error && typeof error.message === "string" && !error.message.startsWith("[object") && error.message.trim())
    || ""
  ).trim();
  const details = (body && body.details && typeof body.details === "object" ? body.details : null)
    || (errObj && errObj.details && typeof errObj.details === "object" ? errObj.details : null)
    || {};
  const http = error && error.status ? `HTTP ${error.status}` : "";
  let headline = "";
  if (code && msg) {
    headline = (code === msg || msg.includes(code)) ? msg : `${code}: ${msg}`;
  } else {
    headline = msg || code || fallback;
  }
  let text = [headline, http].filter(Boolean).join(" · ");
  const extraParts = [];
  if (Array.isArray(details.errors) && details.errors.length) {
    for (const item of details.errors.slice(0, 5)) {
      const s = typeof item === "string"
        ? item.trim()
        : (item && (item.message || item.code)
          ? [item.code, item.message].filter(Boolean).join(": ")
          : (typeof detailText === "function" ? detailText(item) : String(item ?? "")));
      if (s && !text.includes(s)) extraParts.push(s);
    }
  }
  if (typeof details.hint === "string" && details.hint.trim() && !text.includes(details.hint.trim())) {
    extraParts.push(details.hint.trim());
  }
  if (extraParts.length) text += `\n${extraParts.join("\n")}`;
  return { code, details, text };
}

async function startNewRun() {
  if (NR.busy) return;
  NR.busy = true;
  S.importing = null;
  $("#nrStart").disabled = true;
  $("#nrError").hidden = true;
  const status = $("#nrStatus");
  try {
    // 文件读取是异步的：等它落地，否则点太快会提交空文本
    if (NR.fileRead) { try { await NR.fileRead; } catch { /* 失败已在弹窗提示 */ } NR.fileRead = null; }
    const live = $("#nrLive").checked;
    const idea = $("#nrIdea").value.trim();
    const specText = $("#nrSpec").value.trim();
    const createNewProject = Boolean(
      $("#nrNewProject") && $("#nrNewProject").checked && typeof createIsolatedProject === "function"
    );
    const customProjectName = ($("#nrProjectName") ? $("#nrProjectName").value : "").trim();
    const defaultProjectName = customProjectName
      || (idea ? idea.replace(/\s+/g, " ").slice(0, 28) : "导入规格工程");
    if (NR.tab === "spec" || (!idea && specText)) {
      if (!specText) throw new Error("请选择规格文件或粘贴规格内容");
      let requestText = specText;
      try { JSON.parse(specText); } catch {
        requestText = JSON.stringify({ spec_markdown: specText });
      }
      S.importing = { title: "正在校验规格及审查记录…", text: "后台正在校验规格与审查记录", at: Date.now() };
      status.textContent = "正在校验规格及审查记录…";
      render(true);
      await postRawJson("/api/validate-spec", requestText);
      S.importing = { title: "正在分析规格并生成任务计划…", text: "后台正在拆解任务、分析依赖并生成计划（通常 1–2 分钟）", at: Date.now() };
      status.textContent = "正在分析规格并生成任务计划（约 1–2 分钟）…";
      render(true);
      // 原样发送粘贴/读到的文本：JSON 往返会把 0.0 变成 0，正文哈希就对不上了
      if (createNewProject) {
        status.textContent = "创建完全隔离的新工程…";
        await createIsolatedProject(defaultProjectName, "");
      } else {
        await resetPreviousRun(status);
      }
      status.textContent = "正在分析规格并生成任务计划（约 1–2 分钟）…";
      await postRawJson("/api/start", requestText);
      S.importing = null;
      S.handoffError = "";
      saveRunContext("spec");
      NR.busy = false;
      closeNewRun();
      await refreshAfterStart();
      if (typeof refreshProjects === "function") await refreshProjects();
      return;
    }
    if (!idea) throw new Error("请输入需求文本，或切到入口 2 粘贴规格");
    const confirmedBy = $("#nrConfirmedBy").value.trim();
    if (live && !models.bindings.requirements?.default && !serverHasLlmConfig() && !reqHasCliConfig())
      throw new Error("请在模型配置中心绑定需求模块的默认模型");
    let allocatedRunId = "";
    if (createNewProject) {
      status.textContent = "创建完全隔离的新工程…";
      const createdProj = await createIsolatedProject(defaultProjectName, idea);
      allocatedRunId = createdProj?.project?.req_run_id || "";
    } else {
      await resetPreviousRun(status);
    }
    status.textContent = "需求基线闭环中：审查 → 修订 → 复核 → 门禁 → 快照/PRD/规格…";
    const payload = { idea, flow: "spec", live, await_answers: false,
      require_snapshot_confirmation: true };
    if (confirmedBy) payload.confirmed_by = confirmedBy;
    if (allocatedRunId) payload.run_id = allocatedRunId;
    if (useReqCliBackend(live)) payload.backend = "cli";
    const created = await postJson("/api/generate", payload);
    const jobId = created && created.job_id;
    if (!jobId) throw new Error("需求模块没有返回 job_id");
    if (S.activeProjectId && typeof patchJson === "function") {
      try {
        const patch = { req_job_id: jobId, idea };
        if (allocatedRunId) patch.req_run_id = allocatedRunId;
        await patchJson(`/api/projects/${encodeURIComponent(S.activeProjectId)}`, patch);
      } catch { /* 不阻塞需求启动 */ }
    }
    NR.jobId = jobId;
    S.jobId = jobId;
    S.job = { id: jobId, state: "queued", live, logs: [] };
    S.jobResult = null;
    S.runDetail = null;
    S.traceReq = "";
    S.traceResponse = null;
    // 立刻把 job 写进地址栏并关闭弹窗，切到「讨论」阶段由统一轮询实时展示进度与自动提交
    const url = new URL(location.href);
    url.searchParams.set("job", jobId);
    url.searchParams.delete("run");
    history.replaceState(null, "", url);
    saveRunContext("idea");
    NR.busy = false;
    $("#nrStart").disabled = false;
    closeNewRun();
    selectStage("discussion");
    toast(createNewProject ? "已创建隔离工程并启动需求分析" : "需求分析已启动，正在实时刷新进度", "ok");
    await Promise.all([
      loadJob(true),
      typeof refreshProjects === "function" ? refreshProjects() : Promise.resolve(),
      typeof refreshReqRuns === "function" ? refreshReqRuns() : Promise.resolve(),
    ]);
  } catch (error) {
    S.importing = null;
    render(true);
    const formatted = formatApiError(error, "启动失败");
    const { code, details } = formatted;
    let text = formatted.text;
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
  S.events = [];
  S.cursor = 0;
  S.progressRun = "";
  await pollProgress();
  await loadHealth();
  render();
}

async function runProjectPreview(overrideInput) {
  if (S.mode === "replay") { toast("回放只读，不能启动程序", "error"); return; }
  const inputEl = $("#projectRunInput");
  const input = overrideInput != null ? String(overrideInput) : (inputEl ? inputEl.value : "");
  S.runPreview = { loading: true, result: null, error: "", input };
  render(true);
  try {
    const payload = input && !(S.beta?.manifest?.app_type === "web") ? { input } : {};
    const result = await postJson("/api/project/run", payload);
    S.runPreview = { loading: false, result, error: "", input };
    render(true);
    toast(result.kind === "web" ? "成品页面已启动" : (result.ok ? "程序运行完成" : "程序运行失败，请查看输出"), result.ok ? "ok" : "warn");
  } catch (error) {
    S.runPreview = { loading: false, result: null, error: errorMessage(error), input };
    render(true);
    toast(`运行失败：${errorMessage(error)}`, "error");
  }
}
async function stopProjectPreview() {
  try {
    await postJson("/api/project/stop", {});
    if (S.runPreview && S.runPreview.result) {
      S.runPreview = { ...S.runPreview, result: { ...S.runPreview.result, url: "" } };
    }
    render(true);
    toast("已停止本地预览", "ok");
  } catch (error) {
    toast(`停止失败：${errorMessage(error)}`, "error");
  }
}
function bindStaticEvents() {
  document.addEventListener("change", (ev) => {
    const select = ev.target.closest("#traceSelect");
    if (!select) return;
    S.traceReq = select.value || "";
    render(true);
  });
  document.addEventListener("keydown", ev => {
    const taskRow = ev.target.closest("#view-process [data-task-row]");
    if (taskRow && ev.target === taskRow && ["Enter", " "].includes(ev.key)) {
      ev.preventDefault();
      selectTask(taskRow.dataset.taskRow);
      return;
    }
    const item = ev.target.closest("[data-inspect-type]");
    if (!item || ev.target.closest("button, a, summary, input, select") || !["Enter", " "].includes(ev.key)) return;
    ev.preventDefault();
    selectInspection(item);
  });
  bindSaveControls();
  const projectSel = $("#projectSel");
  if (projectSel) {
    projectSel.addEventListener("change", () => {
      const targetId = projectSel.value;
      if (targetId && targetId !== S.activeProjectId) {
        void switchProject(targetId);
      }
    });
  }
  const runSel = $("#runSel");
  if (runSel) {
    runSel.addEventListener("change", () => {
      const val = runSel.value || "";
      if (val.startsWith("run:")) {
        const rid = val.slice(4);
        const url = new URL(location.href);
        url.searchParams.delete("job");
        url.searchParams.delete("job_id");
        url.searchParams.set("run", rid);
        history.replaceState(null, "", url);
        S.jobId = "";
        S.job = null;
        S.jobResult = null;
        S.runDetail = null;
        saveRunContext("idea");
        void loadJob(true).then(() => render(true));
      } else if (val.startsWith("orch:")) {
        const url = new URL(location.href);
        url.searchParams.delete("run");
        url.searchParams.delete("run_id");
        history.replaceState(null, "", url);
        S.runDetail = null;
        render(true);
      }
    });
  }
  const nrNewProject = $("#nrNewProject");
  if (nrNewProject) {
    nrNewProject.addEventListener("change", () => {
      const field = $("#nrProjectNameField");
      if (field) field.hidden = !nrNewProject.checked;
    });
  }
  const primaryBtn = $("#primaryAction");
  if (primaryBtn) primaryBtn.addEventListener("click", runPrimaryAction);
  document.addEventListener("click", (ev) => {
    const more = $("#topMore");
    if (more && more.open && !ev.target.closest("#topMore")) more.open = false;
  });
  document.addEventListener("change", (ev) => {
    const eventFilter = ev.target.closest("[data-event-filter]");
    if (eventFilter) {
      if (eventFilter.dataset.eventFilter === "task") S.eventTaskFilter = eventFilter.value;
      else S.eventTypeFilter = eventFilter.value;
      render(true);
      return;
    }
    const follow = ev.target.closest("[data-event-follow]");
    if (follow) { S.eventFollow = follow.checked; return; }
  });
  document.addEventListener("click", event => {
    if (event.target.closest("[data-run-project]")) { runProjectPreview(); return; }
    if (event.target.closest("[data-stop-project]")) { stopProjectPreview(); return; }
    const runExample = event.target.closest("[data-run-example]");
    if (runExample) { runProjectPreview(runExample.dataset.runExample); return; }
    const navClick = event.target.closest("[data-nav]");
    if (navClick) {
      const nav = navClick.dataset.nav;
      if (nav === "overview" || nav === "records") { selectView(nav); return; }
      if (nav === "models") { const target = $("#btnModels"); if (target) target.click(); return; }
    }
    const planViewBtn = event.target.closest("[data-plan-view]");
    if (planViewBtn) { S.planView = planViewBtn.dataset.planView === "coverage" ? "coverage" : "tasks"; if (S.stage !== "plan") selectStage("plan"); else render(true); return; }
    const execViewBtn = event.target.closest("[data-exec-view]");
    if (execViewBtn) {
      S.execView = execViewBtn.dataset.execView;
      S.view = S.execView === "board" ? "board" : "process";
      if (S.stage !== "execution") { S.stage = "execution"; S.selected = null; }
      history.replaceState(null, "", `#stage=execution&view=${S.view}`);
      render(true);
      return;
    }
    const deliveryTab = event.target.closest("[data-delivery-tab]");
    if (deliveryTab) { S.deliveryTab = deliveryTab.dataset.deliveryTab; render(true); return; }
    const deleteRunBtn = event.target.closest("[data-delete-record-run]");
    if (deleteRunBtn) {
      const runId = deleteRunBtn.dataset.deleteRecordRun;
      if (runId && window.confirm(`删除需求历史运行「${runId}」？这将移除该运行目录及其产物，不可恢复。`)) {
        api(`/api/run?id=${encodeURIComponent(runId)}`, { method: "DELETE" })
          .then(() => { toast(`已删除历史运行 ${runId}`, "ok"); S.records = null; void loadRecords(true); })
          .catch((error) => toast(`删除失败：${errorMessage(error)}`, "error"));
      }
      return;
    }
    const deleteSaveBtn = event.target.closest("[data-delete-record-save]");
    if (deleteSaveBtn) {
      const saveId = deleteSaveBtn.dataset.deleteRecordSave;
      if (saveId && window.confirm(`删除工作流存档「${saveId}」？不可恢复。`)) {
        api(`/api/saves?id=${encodeURIComponent(saveId)}`, { method: "DELETE" })
          .then(() => { toast("已删除存档", "ok"); S.records = null; void loadRecords(true); })
          .catch((error) => toast(`删除失败：${errorMessage(error)}`, "error"));
      }
      return;
    }
    const loadRecordSave = event.target.closest("[data-load-record-save]");
    if (loadRecordSave) { const saveId = loadRecordSave.dataset.loadRecordSave; if (saveId) void loadSavedWorkspace(saveId).then(() => toast("已读取存档", "ok")).catch((error) => toast(errorMessage(error), "error")); return; }
    const boardTask = event.target.closest("[data-board-task]");
    if (boardTask) { selectTask(boardTask.dataset.boardTask); return; }
    if (event.target.closest("[data-run-primary]")) { runPrimaryAction(); return; }
    if (event.target.closest("[data-resume-project]")) { void resumeProject(); return; }
    if (event.target.closest("[data-open-checkpoints]")) { const target = $("#btnSaves"); if (target) target.click(); return; }
    if (event.target.closest("[data-refresh-records]")) { S.records = null; void loadRecords(true); return; }
    if (event.target.closest("[data-open-saves]")) { const target = $("#btnSaves"); if (target) target.click(); return; }
    if (event.target.closest("[data-view-panorama]")) { selectView("panorama"); return; }
    if (event.target.closest("[data-load-record-save]")) {
      const saveId = event.target.closest("[data-load-record-save]").dataset.loadRecordSave;
      if (saveId) { const dialog = $("#savesDialog"); const target = $("#btnSaves"); if (target) target.click(); }
      return;
    }
    if (event.target.closest("[data-open-record-run]")) {
      const runId = event.target.closest("[data-open-record-run]").dataset.openRecordRun;
      if (runId) { const url = new URL(location.href); url.searchParams.set("run", runId); url.hash = "#stage=snapshot"; location.href = url.toString(); }
      return;
    }
    if (event.target.closest("[data-spec-revision]")) { requestSpecRevision(); return; }
    if (event.target.closest("[data-feedback-discussion-back]")) {
      selectStage(S.feedbackDiscussion?.returnStage || "spec");
      return;
    }
    const snapshotConfirmBtn = event.target.closest("[data-confirm-snapshot]");
    if (snapshotConfirmBtn) {
      confirmSnapshot(snapshotConfirmBtn.dataset.confirmSnapshot || runIdOf(),
        snapshotConfirmBtn.dataset.snapshotVersion,
        snapshotConfirmBtn.dataset.snapshotHash);
      return;
    }
    const changeAction = event.target.closest("[data-change-compose],[data-change-refresh]");
    if (changeAction) {
      const runId = changeAction.dataset.changeCompose || changeAction.dataset.changeRefresh;
      if (changeAction.dataset.changeCompose) composeChangeRequest(runId);
      else void loadFeedback(runId, true);
      return;
    }
    const previewAction = event.target.closest(
      "[data-change-confirm],[data-change-supplement],[data-change-withdraw]");
    if (previewAction) {
      const changeId = previewAction.dataset.changeConfirm
        || previewAction.dataset.changeSupplement || previewAction.dataset.changeWithdraw;
      const runId = previewAction.dataset.changeRun
        || previewAction.closest("[data-change-requests-card]")?.dataset.changeRequestsCard
        || runIdOf();
      const actionName = previewAction.dataset.changeConfirm ? "confirm_change"
        : (previewAction.dataset.changeSupplement ? "supplement_change" : "withdraw_change");
      if (actionName === "supplement_change") {
        composeChangeSupplement(runId, changeId);
        return;
      }
      const requestPayload = {run_id: runId, action: actionName,
        change_request_id: changeId, actor: "界面用户"};
      if (actionName === "confirm_change") {
        requestPayload.preview_id = previewAction.dataset.previewId || "";
        requestPayload.source_version = Number(previewAction.dataset.sourceVersion);
        requestPayload.source_hash = previewAction.dataset.sourceHash || "";
      }
      previewAction.disabled = true;
      postJson(FEEDBACK_ENDPOINT, requestPayload)
        .then(async (response) => {
          await loadFeedback(runId, true);
          const dispatched = await activateChangeResume(response, runId);
          const message = actionName === "confirm_change"
            ? (dispatched ? (response?.existing ? "恢复任务已在执行" : "已确认修改预览，恢复任务已启动")
              : "已确认修改预览")
            : (actionName === "supplement_change" ? "已提交补充说明" : "已撤回人工输入");
          toast(message, "ok");
        })
        .catch(async (error) => {
          await loadFeedback(runId, true);
          const detail = error?.body?.error || {};
          if (detail.job_id) await activateChangeResume(detail, runId);
          else await pollProgress();
          toast(errorMessage(error), "error");
        })
        .finally(() => { previewAction.disabled = false; });
      return;
    }
    const feedbackAction = event.target.closest("[data-feedback-compose],[data-feedback-refresh],[data-feedback-apply],[data-feedback-view]");
    if (feedbackAction) {
      const runId = feedbackAction.closest("[data-feedback-run]").dataset.feedbackRun;
      if (feedbackAction.dataset.feedbackCompose) composeFeedback(runId, feedbackAction.dataset.feedbackCompose);
      else if (feedbackAction.dataset.feedbackView) openFeedbackDiscussion(runId, feedbackAction.dataset.feedbackView);
      else if (feedbackAction.dataset.feedbackApply) {
        feedbackAction.disabled = true;
        postJson(FEEDBACK_ENDPOINT, {run_id: runId, action: "apply", feedback_id: feedbackAction.dataset.feedbackApply})
          .then((row) => {
            if (runIdOf() === runId) openFeedbackDiscussion(runId, row.id, row);
          }).catch((error) => toast(errorMessage(error), "error"))
          .finally(() => { feedbackAction.disabled = false; });
      } else void loadFeedback(runId, true);
      return;
    }
    if (event.target.closest("[data-delivery-recheck]")) {
      const button = event.target.closest("button");
      button.disabled = true;
      postJson("/api/delivery/check", {}).then(() => pollProgress()).catch(error => toast(error.message, "error"))
        .finally(() => { button.disabled = false; });
      return;
    }
    const button = event.target.closest("[data-export-arrangement]");
    if (button) exportArrangement(button.dataset.exportArrangement);
  });
  $("#btnGlobalPause").onclick = toggleGlobalPause;
  $("#btnLive").addEventListener("click", exitReplay);
  $("#btnReplayMode").addEventListener("click", () => enterReplay());
  $("#btnReplayExit").addEventListener("click", exitReplay);
  let replayTimer = null;
  $("#replayRange").addEventListener("input", (ev) => {
    const seq = Number(ev.target.value);
    clearTimeout(replayTimer);
    replayTimer = setTimeout(() => { if (S.mode === "replay") enterReplay(seq); }, 200);
  });
  $("#replayRange").addEventListener("change", (ev) => {
    clearTimeout(replayTimer);
    if (S.mode === "replay") enterReplay(Number(ev.target.value));
  });
  $("#replayPrev").addEventListener("click", () => enterReplay(Math.max(0, (S.replay ? S.replay.seq : replayMax()) - 1)));
  $("#replayNext").addEventListener("click", () => enterReplay(Math.min(replayMax(), (S.replay ? S.replay.seq : 0) + 1)));
  $("#replayJump").addEventListener("click", () => enterReplay(0, 1));
  $("#stageList").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-stage]");
    if (btn) selectStage(btn.dataset.stage);
  });

  document.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-discussion-timeline]")) {
      openDiscussionTimeline();
      return;
    }
    const inspReset = ev.target.closest("[data-insp-reset]");
    if (inspReset) {
      S.selected = null;
      document.querySelectorAll(".inspect-selected").forEach((node) => node.classList.remove("inspect-selected"));
      render();
      return;
    }
    const toggleAllBtn = ev.target.closest("[data-toggle-all]");
    if (toggleAllBtn) {
      const group = toggleAllBtn.dataset.toggleAll;
      const expand = toggleAllBtn.dataset.expand === "1";
      document.querySelectorAll(`details[data-acc-group="${CSS.escape(group)}"]`).forEach((el) => { el.open = expand; });
      return;
    }
    const inspect = ev.target.closest("[data-inspect-type]");
    if (inspect && !ev.target.closest("summary, [data-edit-item], [data-toggle-all]")) {
      const enclosingDetails = ev.target.closest("details");
      if (!enclosingDetails || enclosingDetails.contains(inspect)) {
        selectInspection(inspect);
        return;
      }
    }
    const inspStageBtn = ev.target.closest("#inspector [data-stage]");
    if (inspStageBtn) { selectStage(inspStageBtn.dataset.stage); return; }
    const planBtn = ev.target.closest("[data-plan-op]");
    if (planBtn) { planOp(planBtn.dataset.planOp); return; }
    const deliverBtn = ev.target.closest("[data-deliver]");
    if (deliverBtn) { confirmDelivery(deliverBtn.dataset.deliver === "ok"); return; }
    const gateBtn = ev.target.closest("[data-gate-op]");
    if (gateBtn) {
      onRecheckGateOp(gateBtn.dataset.gateOp, {
        gate_type: gateBtn.dataset.gateType,
        object_id: gateBtn.dataset.gateObject,
      });
      return;
    }
    const taskBtn = ev.target.closest("[data-task-op]");
    if (taskBtn) {
      const task = taskById(taskBtn.dataset.taskId);
      if (task) onTaskOp(taskBtn.dataset.taskOp, task);
      return;
    }
    const downloadZipBtn = ev.target.closest("[data-download-zip]");
    if (downloadZipBtn) { ev.preventDefault(); downloadWorkspaceZip(); return; }
    const downloadFileBtn = ev.target.closest("[data-download-file]");
    if (downloadFileBtn) { downloadWorkspaceFile(downloadFileBtn.dataset.downloadFile); return; }
    const fileBtn = ev.target.closest("[data-file]");
    if (fileBtn) { openFile(fileBtn.dataset.file); return; }
    const docTab = ev.target.closest("[data-doc-tab]");
    if (docTab) {
      const reader = docTab.closest("[data-doc-reader]");
      if (reader) {
        reader.querySelectorAll("[data-doc-tab]").forEach((btn) => {
          const active = btn === docTab;
          btn.classList.toggle("on", active);
          btn.setAttribute("aria-selected", active ? "true" : "false");
        });
        reader.querySelectorAll("[data-doc-pane]").forEach((pane) => {
          pane.hidden = pane.dataset.docPane !== docTab.dataset.docTab;
        });
      }
      return;
    }
    const urlBtn = ev.target.closest("[data-file-url]");
    if (urlBtn) { openUrl(urlBtn.dataset.fileUrl); return; }
    const editBtn = ev.target.closest("[data-edit-item]");
    if (editBtn) { editSnapshotItem(editBtn.dataset.editItem); return; }
    const reconcileBtn = ev.target.closest("[data-reconcile-spec]");
    if (reconcileBtn) { previewDiscussionAnswers(reconcileBtn); return; }
    const answerBtn = ev.target.closest("[data-answer]");
    if (answerBtn) { answerEscalation(answerBtn.dataset.answer); return; }
    const optionBtn = ev.target.closest("[data-pending-option]");
    if (optionBtn) {
      answerPendingOption(optionBtn.dataset.pendingId, optionBtn.dataset.pendingOption,
        optionBtn.dataset.pendingText);
      return;
    }
    const pendingBtn = ev.target.closest("[data-answer-pending]");
    if (pendingBtn) { answerPendingItem(pendingBtn.dataset.answerPending); return; }
    const skipOptionalBtn = ev.target.closest("[data-skip-optional]");
    if (skipOptionalBtn) { skipOptionalPending(); return; }
    const copyBtn = ev.target.closest("[data-copy]");
    if (copyBtn) {
      const text = copyBtn.dataset.copy || "";
      if (navigator.clipboard && text) navigator.clipboard.writeText(text).then(() => toast("已复制", "ok")).catch(() => toast("复制失败，请手动选择", "error"));
      else toast("浏览器不允许自动复制，请手动选择", "warn");
      return;
    }
    if (ev.target.closest("[data-beta-reload]")) { loadBetaArtifacts(true); toast("正在重新读取体检单", "ok"); return; }
    if (ev.target.closest("[data-repair-request]")) { submitRepairRequest(); return; }
    const traceBtn = ev.target.closest("[data-trace-req]");
    if (traceBtn) { S.traceReq = traceBtn.dataset.traceReq; selectStage("spec"); return; }
    const continueBtn = ev.target.closest("[data-continue-discussion]");
    if (continueBtn) { continueDiscussion(); return; }
    const reopenBtn = ev.target.closest("[data-reopen]");
    if (reopenBtn) { reopenTask(reopenBtn.dataset.reopen); return; }
    const openFbBtn = ev.target.closest("[data-open-feedback]");
    if (openFbBtn) { openFeedbackDrawer(); return; }
    const approveBaselineBtn = ev.target.closest("[data-approve-baseline]");
    if (approveBaselineBtn) { void submitBaselineApproval(); return; }
    const changeBtn = ev.target.closest("[data-change]");
    if (changeBtn) { requestChange(); return; }
    const submitBtn = ev.target.closest("[data-confirm-spec-handoff]");
    if (submitBtn) { confirmSpecAndSubmit(); return; }
    const submitConfirmedBtn = ev.target.closest("[data-submit-confirmed-spec]");
    if (submitConfirmedBtn) { submitConfirmedSpecToOrchestrator(); return; }
    const recoverPlanBtn = ev.target.closest("[data-recover-plan]");
    if (recoverPlanBtn) { recoverPlanGeneration(); return; }
    const retryJobBtn = ev.target.closest("[data-retry-job]");
    if (retryJobBtn) { retryFailedJob(); return; }
    const retryMoreRoundsBtn = ev.target.closest("[data-retry-more-rounds]");
    if (retryMoreRoundsBtn) {
      const targetRounds = Number(retryMoreRoundsBtn.dataset.retryMoreRounds);
      const currentRounds = Number(S.job && S.job.max_rounds) || 6;
      retryFailedJob(Math.max(1, (Number.isFinite(targetRounds) ? targetRounds : currentRounds + 2) - currentRounds));
      return;
    }
    const nrBtn = ev.target.closest("[data-nr]");
    if (nrBtn) { openNewRun(nrBtn.dataset.nr); return; }
    const taskRow = ev.target.closest("#view-process [data-task-row]");
    if (taskRow && !ev.target.closest("button, a, summary, details, input, select")) selectTask(taskRow.dataset.taskRow);
  });
  $("#fileClose").addEventListener("click", closeFileView);
  $("#fileDownload").addEventListener("click", downloadFileView);
  $("#fileModal").addEventListener("click", (ev) => {
    if (ev.target.id === "fileModal") closeFileView();
  });
  const fbModal = $("#feedbackModal");
  if (fbModal) {
    fbModal.addEventListener("click", (ev) => {
      if (ev.target.id === "feedbackModal") { closeFeedbackDrawer(); return; }
      const modeTab = ev.target.closest("[data-fb-mode]");
      if (modeTab) { switchFeedbackMode(modeTab.dataset.fbMode); return; }
      const rmBtn = ev.target.closest("[data-fb-remove-item]");
      if (rmBtn) {
        const idx = Number(rmBtn.dataset.fbRemoveItem);
        if (S.feedbackForm.items.length > 1 && idx >= 0 && idx < S.feedbackForm.items.length) {
          S.feedbackForm.items.splice(idx, 1);
          renderFeedbackFormItems();
        }
        return;
      }
      if (ev.target.closest("[data-fb-confirm]")) { void confirmActiveFeedback(); return; }
      if (ev.target.closest("[data-fb-discard]")) { void discardActiveFeedback(); return; }
      const rbBtn = ev.target.closest("[data-fb-rollback]");
      if (rbBtn) { void rollbackFromFeedback(rbBtn.dataset.fbRollback); return; }
      const selBtn = ev.target.closest("[data-fb-select]");
      if (selBtn) {
        S.feedbackForm.activeFeedbackId = selBtn.dataset.fbSelect;
        void refreshFeedbackDrawer();
        return;
      }
    });
    fbModal.addEventListener("input", (ev) => {
      const target = ev.target;
      if (target && target.dataset && target.dataset.fbField != null) {
        const idx = Number(target.dataset.fbIdx);
        if (S.feedbackForm.items[idx]) S.feedbackForm.items[idx][target.dataset.fbField] = target.value;
      } else if (target && target.id === "fbManualReason") {
        S.feedbackForm.manualReason = target.value;
      }
    });
    fbModal.addEventListener("change", (ev) => {
      const target = ev.target;
      if (target && target.dataset && target.dataset.fbField != null) {
        const idx = Number(target.dataset.fbIdx);
        if (S.feedbackForm.items[idx]) S.feedbackForm.items[idx][target.dataset.fbField] = target.value;
      } else if (target && target.matches && target.matches("[data-fb-manual-task]")) {
        const checked = Array.from(fbModal.querySelectorAll("[data-fb-manual-task]:checked")).map((el) => el.value);
        S.feedbackForm.manualSelectedIds = checked;
      }
    });
  }
  const fbAddItem = $("#fbAddItem");
  if (fbAddItem) fbAddItem.addEventListener("click", () => {
    S.feedbackForm.items.push(newBlankFeedbackItem());
    renderFeedbackFormItems();
  });
  const fbSubmitPlan = $("#fbSubmitPlan");
  if (fbSubmitPlan) fbSubmitPlan.addEventListener("click", () => { void submitFeedbackPlan(); });
  const fbManualSubmit = $("#fbManualSubmit");
  if (fbManualSubmit) fbManualSubmit.addEventListener("click", () => { void submitManualFeedbackRepair(); });
  const fbRefresh = $("#fbRefresh");
  if (fbRefresh) fbRefresh.addEventListener("click", () => { void refreshFeedbackDrawer(); });
  const fbClose = $("#fbClose");
  if (fbClose) fbClose.addEventListener("click", closeFeedbackDrawer);
  $("#view-process").addEventListener("click", (ev) => {
    const phaseBtn = ev.target.closest("[data-nav-phase]");
    if (phaseBtn) {
      const phase = BUSINESS_PHASES.find((item) => item.key === phaseBtn.dataset.navPhase);
      if (phase) {
        const stages = displayStages().filter((row) => phase.stages.includes(row.key));
        const target = stages.find((row) => ["running", "waiting", "failed", "blocked"].includes(row.state))?.key
          || [...stages].reverse().find((row) => row.state !== "pending")?.key || phase.stages[0];
        selectStage(target);
      }
      return;
    }
    const row = ev.target.closest("[data-stage]");
    if (row) selectStage(row.dataset.stage);
  });
  $("#view-process").addEventListener("input", (ev) => {
    const target = ev.target;
    if (!target || !target.dataset) return;
    if (target.dataset.baselineApprovedBy !== undefined) {
      S.baselineApprovalForm.approvedBy = target.value;
    } else if (target.dataset.baselineApproverToken !== undefined) {
      S.baselineApprovalForm.approverToken = target.value;
    } else if (target.dataset.baselineReason !== undefined) {
      S.baselineApprovalForm.reason = target.value;
    }
  });
  const genBarEl = $("#generationBar");
  if (genBarEl) {
    genBarEl.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-gen-view]");
      if (!btn) return;
      S.generationView = btn.dataset.genView === "pending" ? "pending" : "active";
      renderGenerationAndRecoveryBars();
    });
  }
  $("#view-graph").addEventListener("click", (ev) => {
    const row = ev.target.closest("[data-stage]");
    if (row) selectStage(row.dataset.stage);
  });
  $("#view-process").addEventListener("input", (ev) => {
    const target = ev.target;
    if (!target || !target.dataset) return;
    if (target.dataset.baselineApprovedBy !== undefined) {
      S.baselineApprovalForm.approvedBy = target.value;
    } else if (target.dataset.baselineReason !== undefined) {
      S.baselineApprovalForm.reason = target.value;
    }
  });
  document.querySelector(".rail").addEventListener("click", (ev) => {
    const entry = ev.target.closest("[data-obs]");
    if (!entry || entry.disabled) return;
    if (entry.dataset.obs === "gates") {
      const gates = gateSummary();
      toast(gates.map((g) => `${g.label}${g.state === "ok" ? "✓" : g.state === "warn" ? "△" : "?"}（${g.detail}）`).join(" · "), "ok");
    } else if (entry.dataset.obs === "replay") {
      enterReplay();
    }
  });
  $("#overlayRetry").addEventListener("click", () => retryFailedJob());
  $("#modalCancel").addEventListener("click", closeModal);
  $("#modalOk").addEventListener("click", () => { if (modalHandler) modalHandler(); });
  $("#modal").addEventListener("click", (ev) => { if (ev.target.id === "modal") closeModal(); });
  $("#todoChip").addEventListener("click", () => {
    if (S.mode === "live" && specHumanGate().ready) { selectStage("spec"); return; }
    const reqPendingNow = (viewJob() && Array.isArray(viewJob().pending_questions))
      ? viewJob().pending_questions.filter((row) => row && row.id) : [];
    if (reqPendingNow.length) { selectStage("discussion"); return; }
    const waiting = stageWaitingGate();
    if (!waiting) { if (viewState().status === "delivery_pending") selectStage("delivery"); return; }
    const target = { plan_approval: "graph", task_failed: "execution",
      task_execution: "execution", delivery_confirm: "delivery",
      baseline_approval: "delivery" }[waiting.gate_type] || "execution";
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
    const params = new URLSearchParams(location.hash.replace(/^#/, ""));
    const hashView = params.get("view");
    const stage = params.get("stage");
    if (hashView === "overview" || hashView === "records") { selectView(hashView); return; }
    if (hashView === "panorama") { selectView("panorama"); return; }
    if (stage && STAGE_INDEX[stage] != null && stage !== S.stage) selectStage(stage);
  });
  window.addEventListener("resize", () => { if (S.stage === "graph" || S.view === "panorama") render(true); });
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
  bindInteractionGuards();
  bindStaticEvents();
  bindModelControls();
  await refreshModels();
  /* OLD-03：刷新后按上次的运行上下文恢复（URL 里没有参数时） */
  const restored = restoreRunContext();
  const replayAt = readHash();
  await loadHealth();
  await Promise.all([refreshProjects(), refreshReqRuns()]);
  await pollProgress();
  await loadJob();
  void loadRecords(true);
  saveRunContext(restored ? (loadRunContext() || {}).entry : undefined);
  if (!S.stage) {
    const stages = computeStages();
    const current = stages.find((s) => ["running", "waiting", "failed", "blocked"].includes(s.state))
      || stages.find((s) => s.state !== "done" && s.state !== "pending") || stages[0];
    S.stage = current.key;
    S.selected = null;
    if (!location.hash) S.view = "overview";
  }
  if (S.progress && ["completed", "blocked", "aborted"].includes(S.progress.status)) {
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
    if (S.view === "records") void loadRecords(true);
  });
  setInterval(loadHealth, 5000);
  setInterval(() => {
    const age = $("#syncAge");
    if (age && S.lastSync) {
      age.textContent = `同步 ${((Date.now() - S.lastSync) / 1000).toFixed(1)}s 前`;
    }
    const elapsedEl = $("#handoffElapsed");
    if (elapsedEl && handoffTrack && handoffTrack.stage !== "error" && handoffTrack.stage !== "ready") {
      const sec = Math.max(0, Math.round((Date.now() - handoffTrack.startedAt) / 1000));
      elapsedEl.textContent = `${sec}s${sec > 90 ? " · 较慢，请稍候" : ""}`;
    }
    const stallNow = computeExecutionStall(viewState());
    const stallBannerText = $("[data-stall-banner-text]");
    if (stallBannerText && stallNow) stallBannerText.textContent = executionStallMessage(stallNow);
    const stallPill = $("[data-stall-pill]");
    if (stallPill && stallNow) {
      stallPill.textContent = `疑似卡住 · ${stallNow.minutes}分${stallNow.seconds}秒`;
      stallPill.title = executionStallMessage(stallNow);
    }
    const statusStall = $("#statusStall");
    if (statusStall && stallNow) {
      statusStall.hidden = false;
      statusStall.textContent = `⚠ 疑似卡住 · ${stallNow.minutes}分${stallNow.seconds}秒无进展`;
      statusStall.title = executionStallMessage(stallNow);
    }
  }, 1000);
}
const modelRoles = {
  requirements: {
    default: "模块默认",
    ba: "业务分析",
    user: "用户代表",
    tech: "技术架构",
    innovation: "创新视角",
    risk: "风险控制",
    skeptic: "质疑者",
    synthesizer: "综合评审",
    feature: "功能归纳",
    "group-A": "草案 A",
    "group-B": "草案 B",
  },
  orchestrator: {
    default: "模块默认",
    codegen: "代码生成",
    deps: "依赖分析",
    spec_parse: "规格解析",
    plan_review: "计划评审",
    impact: "变更影响",
    product_profile: "产品画像",
    repair: "工程返修",
    final_review: "最终评审",
  },
};
const DEFAULT_CLI_PROTOCOLS = [
  "agy-jsonl", "codex-jsonl", "claude-jsonl", "gemini-jsonl",
  "workbuddy-jsonl", "qwen-jsonl", "opencode-jsonl", "json",
];
const DEFAULT_CLI_EFFORTS = ["", "low", "medium", "high", "xhigh"];
const CLI_EFFORT_LABELS = {
  "": "默认（由模型决定）",
  low: "低（low）",
  medium: "中（medium）",
  high: "高（high）",
  xhigh: "极高（xhigh）",
};
const CLI_COMMAND_HINT = "填程序名（如 agy）或完整 .exe 路径，支持空格附带固定参数";
const CLI_BOT_PRESETS = {
  agy: {
    label: "Antigravity (agy)",
    name: "Antigravity (agy)",
    cli_config: {
      command: ["agy"],
      protocol: "agy-jsonl",
      model: "gemini-4-hydrogen-medium",
      reasoning_effort: "",
      timeout_seconds: 180,
      max_retries: 1,
      reuse_session: false,
      isolated_workspace: true,
      env_allowlist: [],
    },
  },
  codex: {
    label: "Codex",
    name: "Codex",
    cli_config: {
      command: ["codex"],
      protocol: "codex-jsonl",
      model: "",
      reasoning_effort: "",
      timeout_seconds: 180,
      max_retries: 1,
      reuse_session: false,
      isolated_workspace: true,
      env_allowlist: [],
    },
  },
  claude: {
    label: "Claude Code",
    name: "Claude Code",
    cli_config: {
      command: ["claude"],
      protocol: "claude-jsonl",
      model: "",
      reasoning_effort: "",
      timeout_seconds: 180,
      max_retries: 1,
      reuse_session: false,
      isolated_workspace: true,
      env_allowlist: [],
    },
  },
  gemini: {
    label: "Gemini CLI",
    name: "Gemini CLI",
    cli_config: {
      command: ["gemini"],
      protocol: "gemini-jsonl",
      model: "",
      reasoning_effort: "",
      timeout_seconds: 180,
      max_retries: 1,
      reuse_session: false,
      isolated_workspace: true,
      env_allowlist: [],
    },
  },
};
let orchBackend = "";
let backendPreferenceChecked = false;
let models = { profiles: [], bindings: {}, sync: {} };
let draftModels, modelStep = 1;
const probeResults = new Map();
const discoveredModels = new Map();
function isCliProfile(p) {
  return Boolean(p && p.mode === "cli");
}
function availableCliProtocols() {
  if (Array.isArray(draftModels?.cli_protocols) && draftModels.cli_protocols.length) return draftModels.cli_protocols;
  if (Array.isArray(models?.cli_protocols) && models.cli_protocols.length) return models.cli_protocols;
  return DEFAULT_CLI_PROTOCOLS;
}
function availableCliEfforts() {
  if (Array.isArray(draftModels?.cli_efforts) && draftModels.cli_efforts.length) return draftModels.cli_efforts;
  if (Array.isArray(models?.cli_efforts) && models.cli_efforts.length) return models.cli_efforts;
  return DEFAULT_CLI_EFFORTS;
}
function cliDiscoverSig(cfg) {
  return `${String(cfg?.protocol || "")}|${formatCliCommand(cfg?.command)}`;
}
function formatCliCommand(cmd) {
  return Array.isArray(cmd) ? cmd.join(" ") : String(cmd || "");
}
function parseCliCommand(raw) {
  return String(raw || "").trim().split(/\s+/).filter(Boolean);
}
function ensureCliConfig(p) {
  const raw = (p && typeof p.cli_config === "object" && p.cli_config) ? p.cli_config : {};
  const cmd = Array.isArray(raw.command) ? raw.command.slice() : parseCliCommand(raw.command);
  const cfg = {
    command: cmd,
    protocol: String(raw.protocol || "agy-jsonl"),
    model: String(raw.model || ""),
    reasoning_effort: String(raw.reasoning_effort || ""),
    timeout_seconds: Number.isFinite(Number(raw.timeout_seconds)) && Number(raw.timeout_seconds) > 0 ? Number(raw.timeout_seconds) : 180,
    max_retries: Number.isFinite(Number(raw.max_retries)) && Number(raw.max_retries) >= 0 ? Number(raw.max_retries) : 1,
    reuse_session: Boolean(raw.reuse_session),
    isolated_workspace: raw.isolated_workspace !== false,
    env_allowlist: Array.isArray(raw.env_allowlist) ? raw.env_allowlist.slice() : [],
  };
  if (p) p.cli_config = cfg;
  return cfg;
}
function createCliProfile(presetKey) {
  const preset = presetKey && CLI_BOT_PRESETS[presetKey];
  const uid = (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2, 8)}`;
  if (preset) {
    return {
      id: `cli-${presetKey}-${uid.slice(0, 8)}`,
      name: preset.name,
      mode: "cli",
      cli_config: {
        ...preset.cli_config,
        command: preset.cli_config.command.slice(),
        env_allowlist: preset.cli_config.env_allowlist.slice(),
      },
      has_key: false,
      api_key_masked: "",
    };
  }
  return {
    id: `cli-${uid}`,
    name: "",
    mode: "cli",
    cli_config: {
      command: ["agy"],
      protocol: "agy-jsonl",
      model: "",
      reasoning_effort: "",
      timeout_seconds: 180,
      max_retries: 1,
      reuse_session: false,
      isolated_workspace: true,
      env_allowlist: [],
    },
    has_key: false,
    api_key_masked: "",
  };
}
function profileDisplayName(p) {
  if (!p) return "";
  const isCli = isCliProfile(p);
  const tag = isCli ? "[CLI]" : "[API]";
  return `${tag} ${p.name || (isCli ? "新 CLI Bot" : "新模型")}`;
}
function modelDiscoverSig(p) {
  return `${(p.base_url || "").trim()}|${p.api_key ? "new:" + p.api_key.length : (p.has_key ? "saved:" + p.id : "")}`;
}
function canDiscoverModels(p) {
  return !isCliProfile(p) && /^https?:\/\/[^/\s]+/i.test((p.base_url || "").trim()) && Boolean(p.api_key || p.has_key);
}
function renderModelPicker(select, currentModel, list) {
  if (!select) return;
  if (!list || !list.length) {
    select.hidden = true;
    select.innerHTML = "";
    return;
  }
  select.hidden = false;
  select.innerHTML = `<option value="">选择探测到的模型（共 ${list.length} 个）</option>` +
    list.map(id => `<option value="${esc(id)}" ${id === currentModel ? "selected" : ""}>${esc(id)}</option>`).join("");
}
function boundModel(module, role="default") {
  const group = models.bindings[module] || {};
  return models.profiles.find(p => p.id === (group[role] || group.default));
}
function updateModelSummary() {
  const button = $("#btnModels");
  const reqBound = boundModel("requirements");
  const orchBound = boundModel("orchestrator");
  const profileCount = Array.isArray(models.profiles) ? models.profiles.length : 0;
  const cliCount = Array.isArray(models.profiles) ? models.profiles.filter(p => p && p.mode === "cli").length : 0;
  const countSuffix = profileCount ? (cliCount ? `（${profileCount} 配置 / ${cliCount} CLI）` : `（${profileCount} 配置）`) : "";
  button.textContent = "模型配置 · 编排 " + (orchBackend || "未知").toUpperCase() + countSuffix;
  button.classList.toggle(
    "model-ready",
    Boolean(reqBound || reqHasCliConfig()) && Boolean(orchBound || orchBackend === "cli") && Object.values(models.sync || {}).every(Boolean)
  );
  const labelOf = (p) => !p ? "" : (p.mode === "cli" ? `[CLI] ${p.name || "CLI Bot"}` : (p.name || ""));
  const orchLabel = labelOf(orchBound);
  const model = orchBackend === "cli" ? (orchLabel || "由 CLI 配置决定")
    : orchBackend === "api" ? (orchLabel || "未分配")
      : orchBackend === "mock" ? "离线模拟" : "未知";
  $("#specBindingSummary").textContent = `编排后端：${(orchBackend || "未知").toUpperCase()} · 模型：${model}`;
  const reqDefault = labelOf(reqBound) || (reqHasCliConfig() ? "cli" : "未分配");
  const orchDefault = orchLabel || (orchBackend === "api" ? "未分配" : (orchBackend || "未知"));
  $("#bindingSummary").textContent = ["需求默认：" + reqDefault, "编排默认：" + orchDefault].join(" · ");
}
async function refreshModels() {
  try {
    models = await getJson("/api/llm/config");
    const health = await getJson("/api/health").catch(() => ({}));
    orchBackend = health.backend || orchBackend;
    const profiles = Array.isArray(models.profiles) ? models.profiles : [];
    const cliProfiles = profiles.filter((p) => p && p.mode === "cli");
    const apiReady = profiles.some((p) => p && p.mode !== "cli" && (p.has_key || p.api_key));
    const orchDefaultId = models.bindings?.orchestrator?.default;
    const orchDefault = profiles.find((p) => p && p.id === orchDefaultId);
    const cliPreferred = Boolean(orchDefault && orchDefault.mode === "cli");
    if (!backendPreferenceChecked && cliProfiles.length && (cliPreferred || !apiReady) && orchBackend === "api") {
      backendPreferenceChecked = true;
      orchBackend = "cli";
      postJson("/api/llm/config", { backend: "cli" }).catch(() => {});
    }
    updateModelSummary();
  }
  catch (e) { toast("读取模型配置失败：" + e.message, "error"); }
}
function profileOptions(current, empty) {
  return '<option value="">' + empty + '</option>' + draftModels.profiles.map(p =>
    `<option value="${esc(p.id)}" ${p.id===current?"selected":""}>${esc(profileDisplayName(p))}</option>`).join("");
}
function renderModelPanel() {
  const panel = $("#modelsPanel");
  $("#modelsDialog").querySelectorAll("[data-model-step]").forEach(b=>b.classList.toggle("primary",Number(b.dataset.modelStep)===modelStep));
  if (modelStep === 2) {
    panel.innerHTML = `<div class="model-bulk"><label>编排后端
      <select id="orchBackend" ${orchBackend === "mock" || S.mode === "replay" ? "disabled" : ""}>
        <option value="api">API</option><option value="cli">CLI Bot</option>
        ${orchBackend === "mock" ? '<option value="mock">Mock</option>' : ""}
      </select></label><span class="muted">支持在下方为每个需求/编排角色自由绑定任意 API 模型或本地 CLI Bot；编排后端选 CLI Bot 时保存会自动同步本机 CLI 配置并热生效。</span></div>
      <div class="model-bulk"><label>Agentic 执行模型（Route B）
        <select id="agenticProfile"><option value="">跟随默认 CLI Bot</option>${draftModels.profiles.filter(p => isCliProfile(p)).map(p => `<option value="${esc(p.id)}" ${p.id === (draftModels.agentic_profile || "") ? "selected" : ""}>${esc(profileDisplayName(p))}</option>`).join("")}</select></label>
        <span class="muted">仅列出本机 CLI Bot；默认使用你选的配置（当前为 WorkBuddy/codebuddy）。</span></div>
      <div class="model-bulk"><label>一键全部设为 <select id="bulkProfile">${profileOptions("", "选择配置")}</select></label> <button id="applyBulk" class="btn">应用</button></div><div class="binding-grid">` +
      Object.entries(modelRoles).map(([m, roles])=>`<section><h3>${m==="requirements"?"需求模块（产品与架构部）":"编排器（研发与测试部）"}</h3>`+
      Object.entries(roles).map(([r,label])=>`<label>${label}<select data-module="${m}" data-role="${r}">${profileOptions(draftModels.bindings[m]?.[r],r==="default"?"未分配":"跟随模块默认")}</select></label>`).join("")+"</section>").join("")+"</div>";
    const backend = $("#orchBackend");
    const agenticSel = $("#agenticProfile");
    if (agenticSel) agenticSel.onchange = () => { draftModels.agentic_profile = agenticSel.value; };
    backend.value = orchBackend;
    backend.onchange = async () => {
      backend.disabled = true;
      try {
        const result = await postJson("/api/llm/config", {backend: backend.value});
        orchBackend = result.backend;
        updateModelSummary();
        $("#modelFeedback").textContent = "编排后端已切换为 " + orchBackend.toUpperCase();
      } catch (error) {
        backend.value = orchBackend;
        $("#modelFeedback").textContent = errorMessage(error);
      } finally { backend.disabled = false; }
    };
    panel.querySelectorAll("[data-module]").forEach(el=>el.onchange=()=>{draftModels.bindings[el.dataset.module][el.dataset.role]=el.value;});
    $("#applyBulk").onclick=()=>{
      const pid=$("#bulkProfile").value;
      if (!pid) return;
      for (const [m,roles] of Object.entries(modelRoles)) for (const r of Object.keys(roles)) draftModels.bindings[m][r]=r==="default"?pid:"";
      renderModelPanel();
    };
    return;
  }
  const protocols = availableCliProtocols();
  const efforts = availableCliEfforts();
  panel.innerHTML = draftModels.profiles.map((p,i)=>{
    if (isCliProfile(p)) {
      const cfg = ensureCliConfig(p);
      const disc = discoveredModels.get(p.id);
      const list = disc?.list || [];
      const statusText = probeResults.get(p.id) || disc?.status || "未测试";
      const protoList = protocols.includes(cfg.protocol) ? protocols : [cfg.protocol, ...protocols];
      const protoOptions = protoList.map(proto => {
        const label = (proto === "agy-jsonl" || proto === "codex-jsonl") ? `${proto}（推荐）` : proto;
        return `<option value="${esc(proto)}" ${proto === cfg.protocol ? "selected" : ""}>${esc(label)}</option>`;
      }).join("");
      const effortList = efforts.includes(cfg.reasoning_effort) ? efforts : [...efforts, cfg.reasoning_effort];
      const effortOptions = effortList.map(eff => {
        const label = CLI_EFFORT_LABELS[eff] || eff;
        return `<option value="${esc(eff)}" ${eff === cfg.reasoning_effort ? "selected" : ""}>${esc(label)}</option>`;
      }).join("");
      return `<section class="profile-row profile-row-cli" data-profile="${i}" data-profile-mode="cli">`+
        `<div class="profile-row-head"><span class="profile-kind-badge kind-cli">CLI Bot</span><span class="muted">本地命令行代理 · 自动同步本机配置</span></div>`+
        `<div class="profile-fields">`+
        `<label>配置名称<input data-field="name" type="text" autocomplete="off" placeholder="如 Antigravity (agy)" value="${esc(p.name ?? "")}"></label>`+
        `<label>通信协议<select data-cli-field="protocol">${protoOptions}</select></label>`+
        `<label title="${esc(CLI_COMMAND_HINT)}">可执行命令<input data-cli-field="command" type="text" autocomplete="off" title="${esc(CLI_COMMAND_HINT)}" placeholder="如 agy 或完整 .exe 路径（可附固定参数）" value="${esc(formatCliCommand(cfg.command))}"><small class="field-hint">${esc(CLI_COMMAND_HINT)}</small></label>`+
        `<label>模型名（可选）<input data-cli-field="model" type="text" autocomplete="off" placeholder="如 gemini-4-hydrogen-medium 或点击探测模型" value="${esc(cfg.model ?? "")}"><select class="model-picker" aria-label="可用模型下拉" ${list.length?"":"hidden"}></select></label>`+
        `<label>思考强度<select data-cli-field="reasoning_effort">${effortOptions}</select></label>`+
        `<label>超时（秒）<input data-cli-field="timeout_seconds" type="number" min="1" value="${esc(cfg.timeout_seconds)}"></label>`+
        `<label>重试次数<input data-cli-field="max_retries" type="number" min="0" value="${esc(cfg.max_retries)}"></label>`+
        `</div><div class="profile-card-actions"><button class="btn cli-discover" type="button">探测模型</button> <button class="btn probe" type="button">测试连通</button> <span class="probe-result">${esc(statusText)}</span> <button class="btn remove" type="button">删除</button></div></section>`;
    }
    const disc = discoveredModels.get(p.id);
    const list = disc?.list || [];
    const statusText = probeResults.get(p.id) || disc?.status || "未测试";
    return `<section class="profile-row profile-row-api" data-profile="${i}" data-profile-mode="api">`+
    `<div class="profile-row-head"><span class="profile-kind-badge kind-api">API 模型</span><span class="muted">OpenAI 兼容接口</span></div>`+
    `<div class="profile-fields">`+
    [["name","配置名称"],["base_url","Base URL"],["api_key","API Key"],["model","模型"],["timeout","超时（秒）"],["extra_body","额外请求参数（JSON）"]].map(([key,label])=>
    key==="model"
      ? `<label>${label}<input data-field="model" type="text" autocomplete="off" placeholder="输入模型 ID 或从下方下拉选取" value="${esc(p.model??"")}"><select class="model-picker" aria-label="可用模型下拉" ${list.length?"":"hidden"}></select></label>`
      : `<label>${label}<input data-field="${key}" type="${key==="api_key"?"password":key==="timeout"?"number":"text"}" autocomplete="off" placeholder="${key==="api_key"?esc(p.api_key_masked||"输入 Key"):""}" value="${esc(key==="extra_body"?JSON.stringify(p.extra_body||{}):p[key]??"")}"></label>`
    ).join("")+
    `</div><div class="profile-card-actions"><button class="btn discover" type="button">探测可用模型</button> <button class="btn probe" type="button">测试连通</button> <span class="probe-result">${esc(statusText)}</span> <button class="btn remove" type="button">删除</button></div></section>`;
  }).join("")+`<div class="profile-actions-bar">`+
    `<button id="addProfile" class="btn" type="button">+ 新增 API 模型</button>`+
    `<button id="addCliProfile" class="btn" type="button">+ 新增 CLI Bot</button>`+
    `<div class="cli-preset-group"><span class="muted">快捷预设：</span>`+
    Object.entries(CLI_BOT_PRESETS).map(([key, preset]) =>
      `<button class="btn ghost small" type="button" data-cli-preset="${esc(key)}">${esc(preset.label)}</button>`
    ).join("")+`</div></div>`;
  panel.querySelectorAll("[data-profile]").forEach(row=>{
    const p=draftModels.profiles[Number(row.dataset.profile)];
    const out=row.querySelector(".probe-result");
    if (isCliProfile(p)) {
      const cfg = ensureCliConfig(p);
      const picker=row.querySelector(".model-picker");
      const modelInput=row.querySelector('input[data-cli-field="model"]');
      renderModelPicker(picker, cfg.model, discoveredModels.get(p.id)?.list || []);
      const runCliDiscover=async()=>{
        if (!cfg.command || !cfg.command.length) {
          out.textContent="请先填写可执行命令";
          return;
        }
        const sig=cliDiscoverSig(cfg);
        out.textContent="正在探测可用模型…";
        try {
          const data=await postJson("/api/llm/models",{mode:"cli",cli_config:cfg});
          if (data.ok && Array.isArray(data.models) && data.models.length) {
            const msg=`已探测 ${data.models.length} 个可用模型 · ${data.latency_ms} ms`;
            discoveredModels.set(p.id,{list:data.models,status:msg,sig});
            renderModelPicker(picker, cfg.model, data.models);
            out.textContent=msg;
          } else {
            const msg=data.ok?"未探测到模型列表（可手动填写）":(data.error||"探测失败");
            discoveredModels.set(p.id,{list:[],status:msg,sig});
            renderModelPicker(picker, cfg.model, []);
            out.textContent=msg;
          }
        } catch(e) {
          const msg="探测失败："+e.message;
          discoveredModels.set(p.id,{list:[],status:msg,sig});
          out.textContent=msg;
        }
      };
      if (picker) {
        picker.onchange=()=>{
          if (!picker.value) return;
          cfg.model=picker.value;
          if (modelInput) modelInput.value=picker.value;
          probeResults.delete(p.id);
          out.textContent="已选择模型："+picker.value+"（可点击测试连通）";
        };
      }
      row.querySelectorAll("input[data-field]").forEach(el=>{
        el.oninput=()=>{
          p[el.dataset.field]=el.value;
          probeResults.delete(p.id);out.textContent="未测试";
        };
      });
      row.querySelectorAll("[data-cli-field]").forEach(el=>{
        const updateCliField=()=>{
          const k=el.dataset.cliField;
          if (k==="command") cfg.command=parseCliCommand(el.value);
          else if (k==="timeout_seconds") cfg.timeout_seconds=Number(el.value);
          else if (k==="max_retries") cfg.max_retries=Number(el.value);
          else cfg[k]=el.value;
          if (k==="protocol" || k==="command") {
            discoveredModels.delete(p.id);
            renderModelPicker(picker, cfg.model, []);
          }
          if (k==="model" && picker && !picker.hidden) picker.value=cfg.model;
          probeResults.delete(p.id);out.textContent="未测试";
        };
        el.oninput=updateCliField;
        el.onchange=updateCliField;
      });
      const discoverBtn=row.querySelector(".cli-discover");
      if (discoverBtn) discoverBtn.onclick=()=>runCliDiscover();
      row.querySelector(".remove").onclick=()=>{
        draftModels.profiles=draftModels.profiles.filter(x=>x.id!==p.id);
        probeResults.delete(p.id);
        discoveredModels.delete(p.id);
        for(const group of Object.values(draftModels.bindings)) for(const r in group) if(group[r]===p.id)group[r]="";
        if (draftModels.agentic_profile === p.id) draftModels.agentic_profile = "";
        renderModelPanel();
      };
      row.querySelector(".probe").onclick=async()=>{
        out.textContent="测试中…";
        try {
          const data=await postJson("/api/llm/test",{mode:"cli",cli_config:cfg});
          out.textContent=data.ok
            ?(data.reply?(data.latency_ms!=null?`${data.reply} · ${data.latency_ms} ms`:data.reply):`已连通 · ${data.latency_ms} ms`)
            :(data.error||"连通测试失败");
        } catch(e){out.textContent=e.message;}
        probeResults.set(p.id,out.textContent);
      };
      return;
    }
    const picker=row.querySelector(".model-picker");
    const modelInput=row.querySelector('input[data-field="model"]');
    renderModelPicker(picker, p.model, discoveredModels.get(p.id)?.list || []);
    const runDiscover=async(silent=false)=>{
      if (!canDiscoverModels(p)) {
        if (!silent) out.textContent = "请先填写有效的 Base URL 和 API Key";
        return;
      }
      const sig = modelDiscoverSig(p);
      if (silent && discoveredModels.get(p.id)?.sig === sig) return;
      out.textContent = "正在探测可用模型…";
      try {
        const payload = p.api_key
          ? { base_url: p.base_url, api_key: p.api_key, timeout: p.timeout }
          : { profile_id: p.id, base_url: p.base_url, timeout: p.timeout };
        const data = await postJson("/api/llm/models", payload);
        if (data.ok && Array.isArray(data.models) && data.models.length) {
          const msg = `已探测 ${data.models.length} 个可用模型 · ${data.latency_ms} ms`;
          discoveredModels.set(p.id, { list: data.models, status: msg, sig });
          renderModelPicker(picker, p.model, data.models);
          out.textContent = msg;
        } else {
          const msg = data.ok ? "接口未返回可用模型列表（可手动填写）" : (data.error || "探测失败");
          discoveredModels.set(p.id, { list: [], status: msg, sig });
          renderModelPicker(picker, p.model, []);
          out.textContent = msg;
        }
      } catch (e) {
        const msg = "探测失败：" + e.message;
        discoveredModels.set(p.id, { list: [], status: msg, sig });
        out.textContent = msg;
      }
    };
    picker.onchange=()=>{
      if (!picker.value) return;
      p.model = picker.value;
      modelInput.value = picker.value;
      probeResults.delete(p.id);
      out.textContent = "已选择模型：" + picker.value + "（可点击测试连通）";
    };
    row.querySelectorAll("input").forEach(el=>{
      el.oninput=()=>{
        const k=el.dataset.field;
        if(k==="extra_body"){try{p[k]=JSON.parse(el.value);el.setCustomValidity("");}catch{el.setCustomValidity("请输入 JSON 对象");}}
        else p[k]=k==="timeout"?Number(el.value):el.value;
        probeResults.delete(p.id);out.textContent="未测试";
        if (k==="model" && picker && !picker.hidden) picker.value = p.model;
      };
      if (el.dataset.field === "base_url" || el.dataset.field === "api_key") {
        el.onblur = () => { if (canDiscoverModels(p)) runDiscover(true); };
      }
    });
    row.querySelector(".discover").onclick=()=>runDiscover(false);
    row.querySelector(".remove").onclick=()=>{
      draftModels.profiles=draftModels.profiles.filter(x=>x.id!==p.id);
      probeResults.delete(p.id);
      discoveredModels.delete(p.id);
      for(const group of Object.values(draftModels.bindings)) for(const r in group) if(group[r]===p.id)group[r]="";
      if (draftModels.agentic_profile === p.id) draftModels.agentic_profile = "";
      renderModelPanel();
    };
    row.querySelector(".probe").onclick=async()=>{
      out.textContent="测试中…";
      try {
        const data=await postJson("/api/llm/test",p.api_key?p:{profile_id:p.id, model:p.model, base_url:p.base_url, timeout:p.timeout, extra_body:p.extra_body});
        out.textContent=data.ok?`已连通 · ${data.latency_ms} ms`:data.error;
      } catch(e){out.textContent=e.message;}
      probeResults.set(p.id,out.textContent);
    };
    if (canDiscoverModels(p) && !discoveredModels.has(p.id)) {
      runDiscover(true);
    }
  });
  $("#addProfile").onclick=()=>{draftModels.profiles.push({id:"p-"+crypto.randomUUID(),name:"",model:"",base_url:"",timeout:120,extra_body:{}});renderModelPanel();};
  $("#addCliProfile").onclick=()=>{draftModels.profiles.push(createCliProfile());renderModelPanel();};
  panel.querySelectorAll("[data-cli-preset]").forEach(btn=>{
    btn.onclick=()=>{
      draftModels.profiles.push(createCliProfile(btn.dataset.cliPreset));
      renderModelPanel();
    };
  });
}
function bindModelControls(){
  const dialog=$("#modelsDialog");
  let modelDialogOpening = false;
  const open=async()=>{
    if (modelDialogOpening || dialog.open) return;
    modelDialogOpening = true;
    try {
      await refreshModels();
      draftModels=structuredClone(models);
      for(const m of Object.keys(modelRoles)) draftModels.bindings[m] ||= {};
      modelStep=1;$("#modelFeedback").textContent="";renderModelPanel();
      if (!dialog.open) dialog.showModal();
    } finally { modelDialogOpening = false; }
  };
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
      const syncParts=["需求模块"+(models.sync?.requirements?"已同步":"同步失败"),"编排器"+(models.sync?.orchestrator?"已同步":"同步失败")];
      if (models.sync?.cli) syncParts.push("本机 CLI 配置已同步");
      const msg=syncParts.join(" · ");
      updateModelSummary();dialog.close();toast(msg,Object.values(models.sync || {}).every(Boolean)?"ok":"error");render(true);
    } catch(e){$("#modelFeedback").textContent=e.message;}finally{button.disabled=false;}
  };
  $("#btnPanorama").onclick = () => {
    S.view = "panorama";
    S.overviewMode = "compact";
    S.panZoom = "fit";
    S.panOffset = { x: 0, y: 0 };
    S.panAutoFocus = false;
    S.panScroll = null;
    history.replaceState(null, "", "#stage=" + S.stage + "&view=panorama");
    render(true);
  };
}

/* =====================================================================
   精细全景流程图（精简总览 / 全部展开 / 9 阶段子图下钻）
   正交视觉规范：形状表功能、颜色与流动虚线动效表实时状态
   ===================================================================== */
const PAN_ROLE_META = [
  { id: "ba", name: "业务分析", color: "#2563EB" },
  { id: "user", name: "用户代表", color: "#059669" },
  { id: "tech", name: "技术架构", color: "#7C3AED" },
  { id: "innovation", name: "创新视角", color: "#EA580C" },
  { id: "risk", name: "风险控制", color: "#DC2626" },
  { id: "skeptic", name: "质疑者", color: "#0891B2" },
];
const PAN_STAGE_LABELS = {
  discussion: "① 六角色讨论",
  snapshot: "② 需求快照",
  draft: "③ A/B 方案草案",
  review: "④ 评审整合 & PRD",
  spec: "⑤ 设计规格",
  plan: "⑥ 任务计划",
  graph: "⑦ 依赖编排",
  execution: "⑧ 执行",
  delivery: "⑨ 交付确认",
};
const PAN_STATE_TEXT = {
  pending: "待完成", ready: "已就绪", running: "运行中", waiting: "等待人工",
  done: "已完成", passed: "已通过", failed: "失败", blocked: "阻断", skipped: "已跳过",
};
const PAN_SUBSTEPS = [
  { key: "clarify", label: "澄清" },
  { key: "diverge", label: "发散" },
  { key: "critique", label: "质疑" },
  { key: "respond", label: "回应" },
  { key: "synthesize", label: "综合" },
  { key: "sign", label: "签署" },
  { key: "guard", label: "守卫" },
];

function panClip(text, max) {
  const s = String(text == null ? "" : text);
  return s.length > max ? s.slice(0, max - 1) + "…" : s;
}

function panFitText(text, maxPx, fontSize = 10.5) {
  const s = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
  if (!s) return "";
  const limit = Math.max(36, Number(maxPx) || 120);
  let used = 0;
  let out = "";
  const ellW = fontSize * 0.85;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    const code = s.charCodeAt(i);
    const cw = code > 0x2e7f ? fontSize * 1.02 : (/[A-ZWM@]/.test(ch) ? fontSize * 0.66 : fontSize * 0.56);
    if (used + cw > limit) {
      while (out.length > 1 && used + ellW > limit) {
        const last = out[out.length - 1];
        const lc = last.charCodeAt(0);
        used -= lc > 0x2e7f ? fontSize * 1.02 : (/[A-ZWM@]/.test(last) ? fontSize * 0.66 : fontSize * 0.56);
        out = out.slice(0, -1);
      }
      return out + "…";
    }
    used += cw;
    out += ch;
  }
  return out;
}

function panDefs() {
  const mk = (id, color) => `<marker id="pan-arrow-${id}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M0 1 L10 5 L0 9 Z" fill="${color}"/></marker>`;
  return `<defs>
    ${mk("done", "#10B981")}
    ${mk("active", "#2563EB")}
    ${mk("pending", "#93C5FD")}
    ${mk("failed", "#EF4444")}
    ${mk("back", "#94A3B8")}
    ${mk("back-hot", "#D97706")}
    <filter id="pan-glow" x="-25%" y="-25%" width="150%" height="150%">
      <feDropShadow dx="0" dy="0" stdDeviation="3.2" flood-color="#2563EB" flood-opacity="0.34"/>
    </filter>
  </defs>`;
}

function panEdgeState(fromState, toState) {
  if (fromState === "skipped" || toState === "skipped") return "pending";
  if (["done", "passed"].includes(fromState)) {
    if (["running", "waiting", "ready"].includes(toState)) return "active";
    if (["done", "passed", "failed", "blocked"].includes(toState)) return "done";
    return "pending";
  }
  if (fromState === "running") return "active";
  if (["failed", "blocked"].includes(fromState)) {
    return ["waiting", "failed", "blocked"].includes(toState) ? "failed" : "pending";
  }
  if (toState === "running" || toState === "waiting") return "active";
  return "pending";
}

function panEdge(x1, y1, x2, y2, state = "pending", opts = {}) {
  const { curve = "h", bend = 0, label = "", back = false, flow = "", dep = false } = opts;
  let d = "";
  let mx = (x1 + x2) / 2;
  let my = (y1 + y2) / 2;
  if (opts.path) {
    d = opts.path;
    mx = opts.mx ?? mx;
    my = opts.my ?? my;
  } else if (curve === "v") {
    const cy = (y1 + y2) / 2;
    d = `M ${x1} ${y1} C ${x1} ${cy}, ${x2} ${cy}, ${x2} ${y2}`;
  } else if (curve === "arc") {
    const cy = Math.max(y1, y2) + (bend || 48);
    d = `M ${x1} ${y1} C ${x1} ${cy}, ${x2} ${cy}, ${x2} ${y2}`;
    my = cy - 6;
  } else {
    const dx = Math.max(24, Math.abs(x2 - x1) * 0.45);
    const c1x = x1 + (x2 >= x1 ? dx : -dx);
    const c2x = x2 - (x2 >= x1 ? dx : -dx);
    d = `M ${x1} ${y1} C ${c1x} ${y1 + bend}, ${c2x} ${y2 + bend}, ${x2} ${y2}`;
    my = (y1 + y2) / 2 + bend * 0.7;
  }
  const cls = dep
    ? "pan-edge-dep"
    : (back
      ? (state === "failed" ? "pan-edge-back-failed" : (state === "back-hot" ? "pan-edge-back-hot" : "pan-edge-back"))
      : `pan-edge-${state}`);
  const marker = dep
    ? "back"
    : (back
      ? (state === "failed" ? "failed" : (state === "back-hot" ? "back-hot" : "back"))
      : state);
  let extra = "";
  if (state === "failed" && !back && !dep && !opts.noBreaker) {
    extra += `<g class="pan-edge-breaker"><circle cx="${mx}" cy="${my}" r="8" fill="#FEF2F2" stroke="#EF4444" stroke-width="1.8"/><path d="M ${mx - 3.5} ${my - 3.5} L ${mx + 3.5} ${my + 3.5} M ${mx + 3.5} ${my - 3.5} L ${mx - 3.5} ${my + 3.5}" stroke="#EF4444" stroke-width="1.8" stroke-linecap="round"/></g>`;
  }
  if (label) {
    const lblCls = state === "failed" && back
      ? " pan-edge-label-failed"
      : (state === "back-hot" ? " pan-edge-label-hot" : "");
    extra += `<text class="pan-edge-label${lblCls}" x="${mx}" y="${my - 4}">${esc(label)}</text>`;
  }
  return `<path class="pan-edge ${cls}" data-edge-state="${esc(state)}"${flow ? ` data-flow="${esc(flow)}"` : ""}${dep ? ' data-edge-dep="1"' : ""}${opts.fromNode ? ` data-from="${esc(opts.fromNode)}"` : ""} d="${d}" marker-end="url(#pan-arrow-${marker})"/>${extra}`;
}

function panNode(opts) {
  const {
    x, y, w = 152, h = 68, shape = "role", state = "pending",
    title = "", sub = "", sub2 = "", model = "", accent = "#2563EB",
    drill = "", openStage = "", jump = "", taskId = "", nodeId = "", inspect = null,
  } = opts;
  const st = state || "pending";
  let body = "";
  const hasSub = Boolean(sub);
  const hasSub2 = Boolean(sub2) && shape !== "capsule";
  const hasModel = Boolean(model) && shape !== "diamond" && shape !== "capsule";
  const bottomRowWithAction = Boolean(openStage);
  const actionW = 34;
  const actionH = 14;
  const actionRightPad = shape === "hex" ? 16 : 6;
  const actionX = w - actionRightPad - actionW;
  const actionY = h - 19;
  const sub2IsBottom = hasSub2 && !hasModel;
  const sub2AboveAction = sub2IsBottom && bottomRowWithAction && h >= 92;
  const tx = shape === "role" ? w / 2 + 4 : w / 2;
  let titleY, subY, sub2Y, modelY;
  if (shape === "diamond") {
    titleY = hasSub2 ? Math.round(h * 0.44) : Math.round(h * 0.49);
    subY = hasSub2 ? Math.round(h * 0.63) : Math.round(h * 0.68);
    sub2Y = Math.round(h * 0.79);
    modelY = Math.round(h * 0.85);
  } else if (hasSub2 && hasModel) {
    titleY = Math.round(h * 0.25);
    subY = Math.round(h * 0.47);
    sub2Y = Math.round(h * 0.67);
    modelY = Math.round(h * 0.88);
  } else if (sub2AboveAction) {
    titleY = Math.round(h * 0.25);
    subY = Math.round(h * 0.47);
    sub2Y = Math.round(h * 0.68);
    modelY = Math.round(h * 0.88);
  } else if (hasSub2) {
    titleY = Math.round(h * 0.30);
    subY = Math.round(h * 0.56);
    sub2Y = Math.round(h * 0.79);
    modelY = Math.round(h * 0.88);
  } else if (bottomRowWithAction && !hasModel) {
    titleY = hasSub ? Math.round(h * 0.34) : Math.round(h * 0.50);
    subY = Math.round(h * 0.60);
    sub2Y = Math.round(h * 0.76);
    modelY = Math.round(h * 0.86);
  } else {
    titleY = hasModel ? Math.round(h * 0.31) : (hasSub ? Math.round(h * 0.43) : Math.round(h * 0.56));
    subY = hasModel ? Math.round(h * 0.57) : Math.round(h * 0.72);
    sub2Y = Math.round(h * 0.78);
    modelY = Math.round(h * 0.86);
  }
  if (shape === "capsule") {
    const r = Math.round(h / 2);
    body = `<rect class="pan-outline" x="0" y="0" width="${w}" height="${h}" rx="${r}" ry="${r}"/>`;
  } else if (shape === "doc") {
    const f = 13;
    body = `<path class="pan-outline" d="M 8,0 H ${w - f} L ${w},${f} V ${h - 8} Q ${w},${h} ${w - 8},${h} H 8 Q 0,${h} 0,${h - 8} V 8 Q 0,0 8,0 Z"/>`
      + `<path class="pan-fold" d="M ${w - f},0 V ${f} H ${w} Z"/>`;
  } else if (shape === "hex") {
    const c = Math.min(18, Math.round(h * 0.32));
    body = `<polygon class="pan-outline" points="${c},0 ${w - c},0 ${w},${h / 2} ${w - c},${h} ${c},${h} 0,${h / 2}"/>`;
  } else if (shape === "diamond") {
    body = `<polygon class="pan-outline" points="${w / 2},0 ${w},${h / 2} ${w / 2},${h} 0,${h / 2}"/>`
      + `<g transform="translate(${w / 2 - 5}, 7) scale(0.84)" fill="none" stroke="${st === "waiting" ? "#B45309" : st === "done" ? "#047857" : st === "failed" ? "#B91C1C" : "#475569"}" stroke-width="1.5"><circle cx="6" cy="3.5" r="2.6"/><path d="M1.5 11 C2.2 8.2 9.8 8.2 10.5 11" stroke-linecap="round"/></g>`;
  } else {
    body = `<rect class="pan-outline" x="0" y="0" width="${w}" height="${h}" rx="10" ry="10"/>`
      + `<rect x="1.5" y="1.5" width="${w - 3}" height="5" rx="2.5" fill="${st === "skipped" ? "#CBD5E1" : accent}"/>`
      + `<circle cx="13" cy="${Math.max(15, titleY - 4)}" r="4" fill="${st === "skipped" ? "#9CA3AF" : accent}"/>`;
  }
  const titleMaxPx = shape === "diamond" ? w * 0.66 : (shape === "hex" ? w - 34 : (shape === "role" ? w - 28 : w - 22));
  const subMaxPx = shape === "diamond" ? w * 0.64 : (shape === "hex" ? w - 32 : w - 18);
  const sub2SharesAction = sub2IsBottom && bottomRowWithAction && !sub2AboveAction;
  const sub2MaxPx = shape === "diamond"
    ? w * 0.52
    : (sub2SharesAction ? Math.max(52, actionX - 20) : (sub2AboveAction ? w - 20 : subMaxPx));
  const modelMaxPx = bottomRowWithAction ? Math.max(52, actionX - 22) : w - 20;
  const sub2Anchor = sub2SharesAction ? "start" : "middle";
  const sub2X = sub2SharesAction ? 10 : w / 2;
  const modelAnchor = bottomRowWithAction ? "start" : "middle";
  const modelX = bottomRowWithAction ? 12 : w / 2;
  const actionBtn = openStage
    ? `<g class="pan-node-action" data-open-stage="${esc(openStage)}" transform="translate(${actionX},${actionY})"><rect width="${actionW}" height="${actionH}" rx="4"/><text x="${actionW / 2}" y="10" text-anchor="middle">详情↗</text></g>`
    : "";
  const attrs = [
    `class="pan-node pan-shape-${esc(shape)} pan-state-${esc(st)}${inspect && S.selected?.type === inspect[0] && S.selected?.id === inspect[1] ? " inspect-selected" : ""}"`,
    `data-shape="${esc(shape)}"`,
    `data-state="${esc(st)}"`,
    nodeId ? `data-node-id="${esc(nodeId)}"` : "",
    drill ? `data-drill="${esc(drill)}"` : "",
    jump ? `data-jump="${esc(jump)}"` : "",
    taskId ? `data-pan-task="${esc(taskId)}"` : "",
    inspect ? inspectAttrs(...inspect) : "",
    `role="button" tabindex="0"`,
    `transform="translate(${x},${y})"`,
  ].filter(Boolean).join(" ");
  const tip = [title, sub, sub2, model, PAN_STATE_TEXT[st] || st].filter(Boolean).join(" · ");
  return `<g ${attrs}><title>${esc(tip)}</title>${body}`
    + `<text class="pan-node-title" x="${tx}" y="${titleY}" text-anchor="middle">${esc(panFitText(title, titleMaxPx, shape === "diamond" ? 11.5 : 12.5))}</text>`
    + (hasSub ? `<text class="pan-node-sub" x="${w / 2}" y="${subY}" text-anchor="middle">${esc(panFitText(sub, subMaxPx, shape === "diamond" ? 10 : 10.5))}</text>` : "")
    + (hasSub2 ? `<text class="pan-node-sub2" x="${sub2X}" y="${sub2Y}" text-anchor="${sub2Anchor}">${esc(panFitText(sub2, sub2MaxPx, 9.8))}</text>` : "")
    + (hasModel ? `<text class="pan-node-model" x="${modelX}" y="${modelY}" text-anchor="${modelAnchor}">${esc(panFitText(model, modelMaxPx, 9.5))}</text>` : "")
    + actionBtn + `</g>`;
}

function panStageFacts(ctx) {
  const st = ctx.stages;
  const res = ctx.res || {};
  const lp = ctx.lp || {};
  const job = viewJob() || null;
  const detail = viewRunDetail() || null;
  const data = discussionData() || {};
  const runId = (res && res.run_id) || (detail && detail.id) || "";
  const sig = typeof signatureOf === "function" && runId ? signatureOf(runId) : null;

  // 1. 讨论阶段事实
  const claims = Array.isArray(data.claims) ? data.claims : null;
  const objections = Array.isArray(data.objections) ? data.objections : null;
  const responses = Array.isArray(data.responses) ? data.responses : null;
  const pendingQs = Array.isArray(job?.pending_questions) ? job.pending_questions.filter((q) => q && q.id) : [];
  const blockingQs = pendingQs.filter((q) => q.blocking).length;
  const answeredQs = Array.isArray(job?.answered_questions) ? job.answered_questions : [];
  const doneSubs = new Set(lp.completed_substages || []);
  (data.disc?.stages || []).forEach((s) => { if (s?.done) doneSubs.add(s.key === "review" ? "guard" : s.key); });
  const curSubMeta = PAN_SUBSTEPS.find((s) => s.key === lp.substage);
  const roleSet = new Set([
    ...(claims || []).map((c) => c.role).filter(Boolean),
    ...(lp.done_roles || []),
    ...(lp.active_roles || []),
  ]);
  const roleCount = roleSet.size || PAN_ROLE_META.length;
  const consensusLabel = data.board?.consensus?.label || data.disc?.consensus?.label || "";
  const matrixRows = Array.isArray(data.matrix?.rows) ? data.matrix.rows : (Array.isArray(data.matrix?.cells) ? data.matrix.cells : []);
  let agreeN = 0, condN = 0, opposeN = 0;
  const countStance = (s) => {
    const v = String(s || "").toLowerCase();
    if (["agree", "approve", "support", "yes", "赞同", "支持"].includes(v)) agreeN++;
    else if (["conditional", "caveat", "abstain", "有条件", "保留"].includes(v)) condN++;
    else if (["oppose", "reject", "disagree", "no", "反对"].includes(v)) opposeN++;
  };
  if (Array.isArray(data.matrix?.matrix)) {
    data.matrix.matrix.forEach((row) => (Array.isArray(row?.cells) ? row.cells : []).forEach((c) => countStance(c?.stance)));
  } else if (matrixRows.length) {
    matrixRows.forEach((r) => countStance(r?.stance));
  }
  const stanceText = (agreeN || condN || opposeN)
    ? [agreeN ? `${agreeN}赞同` : "", condN ? `${condN}有条件` : "", opposeN ? `${opposeN}反对` : ""].filter(Boolean).join(" · ")
    : "";

  let discSub = st.discussion.meta;
  let discSub2 = "";
  if (!ctx.entry2Active) {
    if (pendingQs.length) {
      discSub = `${roleCount}角色 · 待答${pendingQs.length}题(阻断${blockingQs})`;
      discSub2 = answeredQs.length ? `已答 ${answeredQs.length} 题 · 等待澄清` : "等待人工答复阻断项";
    } else if (claims || objections) {
      discSub = `${roleCount}角色 · ${(claims || []).length}主张 · ${(objections || []).length}异议`;
      discSub2 = [answeredQs.length ? `已答${answeredQs.length}题` : "", consensusLabel || (doneSubs.size ? `子步 ${doneSubs.size}/7` : "")].filter(Boolean).join(" · ");
    } else if (st.discussion.state === "running") {
      discSub = `子步 ${doneSubs.size}/7${curSubMeta ? " · " + curSubMeta.label : ""}`;
      discSub2 = lp.active_roles?.length ? `活跃：${lp.active_roles.join("/")}` : "多角色讨论进行中";
    } else if (st.discussion.state === "pending") {
      discSub2 = "6 角色发散 · 交叉质疑";
    }
  }

  // 2. 需求快照事实
  const snap = res.snapshot || detail?.snapshot || null;
  const snapItems = Array.isArray(snap?.items) ? snap.items : [];
  const reqItems = snapItems.filter((i) => i.type === "requirement");
  const conItems = snapItems.filter((i) => i.type === "constraint");
  const openItems = snapItems.filter((i) => i.type === "open");
  const features = (res.features?.features || detail?.features?.features || []);
  const snapId = snap?.snapshot_id || snap?.id || "";
  const snapVer = snap?.version != null ? `v${snap.version}` : "";
  const snapConfirmedBy = snap?.confirmed_by || job?.confirmed_by || sig?.signer || "";
  let snapSub = st.snapshot.meta;
  let snapSub2 = "";
  if (!ctx.entry2Active) {
    if (snap) {
      snapSub = `${snapId ? snapId.replace(/^REQSET-/, "REQSET ") : "REQSET"} ${snapVer} · ${reqItems.length}需/${conItems.length}约`.trim();
      snapSub2 = [
        features.length ? `${features.length}项功能` : "",
        openItems.length ? `${openItems.length}待澄清` : "",
        snapConfirmedBy ? `确认：${snapConfirmedBy}` : "",
      ].filter(Boolean).join(" · ") || "SHA-256 已签发";
    } else if (st.snapshot.state === "pending") {
      snapSub2 = "结构化需求 · 哈希冻结";
    }
  }

  // 3. 方案草案事实
  const drafts = Array.isArray(res.drafts) ? res.drafts : (Array.isArray(detail?.drafts) ? detail.drafts : []);
  const dA = drafts.find((d) => d.group === "A" || d.draft_id === "DRAFT-A") || null;
  const dB = drafts.find((d) => d.group === "B" || d.draft_id === "DRAFT-B") || null;
  const baseDraft = (ctx.specObj && ctx.specObj.base_draft) || res.reviews?.verdict?.base_draft || detail?.reviews?.verdict?.base_draft || "";
  const daysA = dA ? (dA.commit_days ?? dA.estimate?.commit_days) : null;
  const daysB = dB ? (dB.commit_days ?? dB.estimate?.commit_days) : null;
  const decTotal = drafts.reduce((n, d) => n + ((d.decisions || []).length), 0);
  const tradeoffsObj = res.tradeoffs
    ?? (typeof viewJobResult === "function" ? viewJobResult()?.tradeoffs : undefined)
    ?? detail?.tradeoffs;
  const tradeoffs = Array.isArray(tradeoffsObj?.items) ? tradeoffsObj.items : (Array.isArray(tradeoffsObj) ? tradeoffsObj : []);
  let draftSub = st.draft.meta;
  let draftSub2 = "";
  if (!ctx.entry2Active) {
    if (drafts.length) {
      const daysCmp = daysA != null && daysB != null ? `A ${daysA}天 vs B ${daysB}天` : `${drafts.length} 组草案`;
      draftSub = baseDraft ? `${daysCmp} · 推${baseDraft.replace(/^DRAFT-/, "")}` : daysCmp;
      draftSub2 = [decTotal ? `${decTotal}条决策` : "", tradeoffs.length ? `${tradeoffs.length}项权衡` : ""].filter(Boolean).join(" · ") || "A/B 独立出案";
    } else if (st.draft.state === "pending") {
      draftSub2 = "A/B 双组独立出案";
    }
  }

  // 4. 评审整合事实
  const rev = res.reviews || detail?.reviews || null;
  const revDrafts = (rev && rev.drafts) || {};
  const revEntries = Object.entries(revDrafts);
  const scoreParts = revEntries.map(([k, v]) => `${k.replace(/^DRAFT-/, "")} ${v?.weighted != null ? v.weighted : "—"}`);
  const scoreLine = scoreParts.length >= 2 ? scoreParts.join(" vs ") : scoreParts.join(" / ");
  const disagN = revEntries.reduce((n, [, v]) => n + ((v && Array.isArray(v.disagreements)) ? v.disagreements.length : 0), 0);
  const hasPrd = Boolean(res.prd_markdown || res.files?.prd || detail?.files?.prd);
  const verdictText = typeof rev?.verdict === "string" ? rev.verdict : (rev?.verdict?.reason || "");
  let revSub = st.review.meta;
  let revSub2 = "";
  if (!ctx.entry2Active) {
    if (rev) {
      revSub = scoreLine ? `${scoreLine} · ${disagN}分歧` : `已评审 · ${disagN}分歧`;
      revSub2 = [baseDraft ? `基线 ${baseDraft}` : "", hasPrd ? "PRD 已生成" : ""].filter(Boolean).join(" · ") || "多维加权裁决";
    } else if (st.review.state === "pending") {
      revSub2 = "加权评分 · 裁决基线";
    }
  }

  // 5. 设计规格事实
  const spec = ctx.specObj;
  const mods = (spec && Array.isArray(spec.modules)) ? spec.modules : [];
  const inferredModCount = (() => {
    if (mods.length) return mods.length;
    if (Number.isFinite(Number(spec?.module_count)) && Number(spec.module_count) > 0) return Number(spec.module_count);
    const refs = new Set(ctx.devTasks.flatMap((t) => Array.isArray(t.design_refs) ? t.design_refs : []).filter(Boolean));
    if (refs.size) return refs.size;
    return ctx.entry2Active ? ctx.devTasks.length : 0;
  })();
  const accCount = (() => {
    if (Array.isArray(spec?.acceptance_criteria) && spec.acceptance_criteria.length) return spec.acceptance_criteria.length;
    if (Array.isArray(spec?.acceptance_items) && spec.acceptance_items.length) return spec.acceptance_items.length;
    return mods.reduce((n, m) => n + (Array.isArray(m.acceptance_items) ? m.acceptance_items.length : 0), 0);
  })();
  const commitDays = spec?.commit_days ?? spec?.estimate_days
    ?? (mods.length ? Number(mods.reduce((n, m) => n + (Number(m.estimate_days) || 0), 0).toFixed(1)) || null : null);
  const audits = Array.isArray(res.audits) ? res.audits : [];
  const lastAudit = audits.length ? audits[audits.length - 1] : null;
  const ac = ctx.p.spec?.audit_counts || ctx.specGate.audit?.counts || lastAudit?.counts || null;
  const blocking = ac ? (ac.blocking || 0) : 0;
  const major = ac ? (ac.major || 0) : 0;
  const minor = ac ? (ac.minor || 0) : 0;
  const specStatus = ctx.p.spec?.status || spec?.status || "";
  const specConfirmed = ctx.specGate.state === "done" || specStatus === "confirmed";
  const specSignLabel = specConfirmed ? "已确认" : (specStatus === "blocked" ? "有阻断" : "待确认");
  const specSigner = sig?.signer || spec?.confirmed_by || "";
  const specVer = spec?.version != null ? `v${spec.version}` : (ctx.p.spec?.version != null ? `v${ctx.p.spec.version}` : "");
  const modNames = mods.map((m) => m.name || m.id).filter(Boolean).slice(0, 3);
  let specSub = st.spec.meta;
  let specSub2 = "";
  if (ctx.entry2Active) {
    specSub = st.spec.meta;
    specSub2 = inferredModCount > 0 ? `${inferredModCount}模块${accCount ? ` · ${accCount}验收` : ""}` : "外部审定规格";
  } else if (spec) {
    specSub = [specVer || "SPEC", `${inferredModCount}模块`, accCount ? `${accCount}验收` : "", commitDays != null ? `${commitDays}天` : ""].filter(Boolean).join(" · ");
    specSub2 = ac
      ? `阻断${blocking} · 重要${major} · 轻微${minor} · ${specSignLabel}`
      : `${specSignLabel}${specSigner ? " · " + specSigner : ""}`;
  } else if (st.spec.state === "pending") {
    specSub2 = "模块拆解 · 自审查签核";
  }

  return {
    discussion: {
      roleCount, claims, objections, responses, pendingQs, blockingQs, answeredQs,
      doneSubs, curSubMeta, consensusLabel, stanceText, compactSub: discSub, compactSub2: discSub2,
    },
    snapshot: {
      snap, reqItems, conItems, openItems, features, snapId, snapVer, confirmedBy: snapConfirmedBy,
      compactSub: snapSub, compactSub2: snapSub2,
    },
    draft: {
      drafts, dA, dB, baseDraft, daysA, daysB, decTotal, tradeoffs,
      compactSub: draftSub, compactSub2: draftSub2,
    },
    review: {
      rev, revDrafts, scoreLine, disagN, baseDraft, hasPrd, verdictText,
      compactSub: revSub, compactSub2: revSub2,
    },
    spec: {
      spec, mods, inferredModCount, accCount, commitDays, ac, blocking, major, minor,
      specConfirmed, specSignLabel, specSigner, specVer, modNames,
      compactSub: specSub, compactSub2: specSub2,
    },
  };
}

function panContext() {
  const stageList = computeStages();
  const stages = Object.fromEntries(stageList.map((s) => [s.key, { ...s }]));
  const p = viewState() || {};
  const res = getResult() || {};
  const lp = viewJob()?.live_progress || null;
  const visibleEvents = viewEvents();
  const hasOrch = Boolean(p.total || p.spec || p.plan_id || (p.tasks && p.tasks.length));
  const proj = typeof activeProject === "function" ? activeProject() : null;
  const prov = p.import_provenance || proj?.import_provenance || null;
  const explicitEntry2 = Boolean(prov && typeof prov === "object" && (
    prov.direct_import === true
    || ["entry2_import", "entry2", "direct_import"].includes(String(prov.source || prov.entry || prov.mode || prov.kind || "").trim().toLowerCase())
  ));
  const persistedReqRun = !explicitEntry2 && Boolean(
    String(proj?.req_run_id || "").trim()
    || (Array.isArray(proj?.req_run_ids) && proj.req_run_ids.some((v) => String(v || "").trim()))
    || String(p.req_run_id || "").trim()
  );
  const entry1Active = Boolean(viewJob() || viewRunDetail() || persistedReqRun);
  const entry2Active = !entry1Active && hasOrch;
  if (entry2Active) {
    ["discussion", "snapshot", "draft", "review"].forEach((k) => {
      stages[k].state = "skipped";
      stages[k].meta = "入口 2 跳过";
    });
    if (p.spec) {
      const spStatus = p.spec.status || "confirmed";
      const spState = { confirmed: "done", awaiting_human: "waiting", blocked: "failed" }[spStatus] || "done";
      const spLabel = { done: "已确认", waiting: "待确认", failed: "阻塞" }[spState] || "已导入";
      const verStr = p.spec.version != null ? `v${p.spec.version}` : "";
      stages.spec.state = spState;
      stages.spec.meta = ["入口 2 已导入", verStr, spLabel].filter(Boolean).join(" · ");
    }
  }
  const allTasks = tasks();
  const devTasks = graphTasks();
  const testTasks = allTasks.filter(isTestTask);
  const reviewTasks = allTasks.filter(isReviewTask);
  const failedTasks = allTasks.filter((t) => ["failed", "blocked"].includes(t.status));
  const waiting = p.waiting_on || null;
  const execWaiting = Boolean(waiting && (["task_failed", "task_execution", "scaffold_failed"].includes(waiting.gate_type)
    || String(waiting.gate_type || "").startsWith("t_acc_")));
  if (failedTasks.length && stages.execution.state !== "done") {
    stages.execution.state = execWaiting ? "waiting" : "failed";
  } else if (execWaiting && stages.execution.state !== "done") {
    stages.execution.state = "waiting";
  }
  if (viewJob() && viewJob().state === "error" && stages.discussion.state !== "done") {
    stages.discussion.state = "failed";
  }
  const handedOff = Boolean(p.spec && (p.total || allTasks.length));
  const handoffFailed = S.mode !== "replay" && S.handoffError === "SPEC_AUDIT_MISMATCH";
  const specObj = currentSpecOf() || p.spec || null;
  const dlv = delivery();
  const pendingGates = progressStats().pendingGates;
  const modelFor = (stageKey) => {
    const roleMap = { execution: "codegen", graph: "deps", plan: "spec_parse", review: "synthesizer" };
    const mod = stages[stageKey].src === "req" ? "requirements" : "orchestrator";
    const m = boundModel(mod, roleMap[stageKey] || "default");
    return (m && (m.model || m.name)) || "默认模型";
  };
  const ctx = {
    stages, p, res, lp, visibleEvents, hasOrch, entry1Active, entry2Active,
    allTasks, devTasks, testTasks, reviewTasks, failedTasks, waiting, pendingGates,
    handedOff, handoffFailed, specObj, dlv, modelFor, specGate: specHumanGate(),
  };
  ctx.facts = panStageFacts(ctx);
  return ctx;
}

function panHumanGateInfo(ctx) {
  const w = ctx.waiting;
  const gt = String(w?.gate_type || "");
  const isExecGate = Boolean(w && (["task_failed", "task_execution", "scaffold_failed"].includes(gt) || gt.startsWith("t_acc_")));
  const queueN = ctx.pendingGates != null && ctx.pendingGates > 0
    ? ctx.pendingGates
    : (ctx.failedTasks.length > 1 ? ctx.failedTasks.length : 0);
  const title = gt === "scaffold_failed"
    ? "装配失败接管"
    : (gt.startsWith("t_acc_")
      ? "T-ACC 验收失败"
      : (gt === "task_execution" ? "人工任务接管" : "任务失败接管"));
  if (isExecGate) {
    const objId = String(w.object_id || "").trim();
    const queuePart = queueN > 1 ? `共 ${queueN} 项排队` : (objId ? "待接管" : "等待人工接管");
    const sub = [objId, queuePart].filter(Boolean).join(" · ") || "等待人工接管";
    return { waiting: true, state: "waiting", title, sub, gateType: gt, objectId: objId, queueCount: queueN };
  }
  if (ctx.failedTasks.length) {
    const firstId = ctx.failedTasks[0].task_id;
    const sub = ctx.failedTasks.length > 1 ? `${firstId} · 共 ${ctx.failedTasks.length} 项失败` : `${firstId} · 失败`;
    return { waiting: false, state: "failed", title: "任务失败接管", sub, gateType: "task_failed", objectId: firstId, queueCount: ctx.failedTasks.length };
  }
  return {
    waiting: false,
    state: ctx.stages.execution.state === "done" ? "done" : "pending",
    title: "任务失败接管",
    sub: ctx.stages.execution.state === "done" ? "无阻塞" : "人工门",
    gateType: "",
    objectId: "",
    queueCount: 0,
  };
}

function panFocusStage(ctx) {
  if (ctx.waiting?.gate_type) return gateStage(ctx.waiting.gate_type);
  if (ctx.specGate?.ready || ctx.specGate?.state === "waiting") return "spec";
  const order = ["discussion", "snapshot", "draft", "review", "spec", "plan", "graph", "execution", "delivery"];
  const hot = order.find((k) => ["failed", "blocked", "waiting", "running"].includes(ctx.stages[k]?.state));
  if (hot) return hot;
  if (ctx.p.phase && STAGE_INDEX[ctx.p.phase] != null) return ctx.p.phase;
  const doneKeys = order.filter((k) => ctx.stages[k]?.state === "done");
  return doneKeys.length ? doneKeys[doneKeys.length - 1] : "discussion";
}

function buildSubgraph(stageKey, ctx, {showGraphGate = true} = {}) {
  const st = ctx.stages[stageKey];
  const baseState = st.state;
  const isSkipped = baseState === "skipped";
  const lp = ctx.lp || {};
  const isJobRunning = jobRunning();
  const parts = [];
  let width = 760;
  let height = 230;

  if (stageKey === "discussion") {
    const df = ctx.facts.discussion;
    const hasHumanClarify = df.pendingQs.length > 0 || df.answeredQs.length > 0;
    width = 1190;
    height = hasHumanClarify ? 572 : 536;
    const data = discussionData();
    const discStages = new Map((data.disc?.stages || []).map(step => [step.key === "review" ? "guard" : step.key, step]));
    const doneSubs = new Set(lp.completed_substages || []);
    const stepStates = {};
    PAN_SUBSTEPS.forEach((step, index) => {
      const x = 20 + index * 166;
      const state = isSkipped ? "skipped" : doneSubs.has(step.key) || discStages.get(step.key)?.done ? "done"
        : isJobRunning && lp.substage === step.key ? "running" : "pending";
      stepStates[step.key] = state;
      if (index) {
        parts.push(panEdge(x - 36, 40, x, 40, panEdgeState(stepStates[PAN_SUBSTEPS[index - 1].key], state)));
      }
      parts.push(panNode({x, y: 18, w: 130, h: 44, shape: step.key === "guard" ? "hex" : "capsule",
        state, title: `${index + 1}. ${step.label}`, sub: PAN_STATE_TEXT[state], nodeId: `sub-${step.key}`, inspect: ["substep", step.key]}));
    });
    const yOff = hasHumanClarify ? 44 : 0;
    if (hasHumanClarify) {
      const hState = df.pendingQs.length ? "waiting" : "done";
      const hSub = df.pendingQs.length
        ? `待答 ${df.pendingQs.length} 题（阻断 ${df.blockingQs}） · 已答 ${df.answeredQs.length} 题`
        : `已答 ${df.answeredQs.length} 题 · 无未决阻断`;
      parts.push(panNode({
        x: 20, y: 72, w: 336, h: 40, shape: "diamond", state: hState,
        title: "人工澄清门", sub: hSub, nodeId: "discussion-human", inspect: ["substep", "discussion-human"],
      }));
    }
    const headings = [
      [20, "① 角色独立发散 · 互不可见"], [360, "② 共享黑板 · 交叉质疑与回应"],
      [668, "③ 综合方案"], [958, "④ 回传签署与共识复核"]
    ];
    headings.forEach(([x, title]) => parts.push(`<text class="pan-column-label" x="${x}" y="${105 + yOff}">${esc(title)}</text>`));

    const count = (rows, unit) => Array.isArray(rows) ? `${rows.length} ${unit}` : "未提供";
    const boardNodes = [
      {key: "diverge", y: 134 + yOff, title: "CLM · 共享主张池", sub: count(data.claims, "条主张"),
        sub2: data.claims?.length ? panFitText(data.claims[0]?.text || data.claims[0]?.claim || "", 190, 9.8) : "各角色独立提交观点", id: "board-claims"},
      {key: "critique", y: 256 + yOff, title: "OBJ · 角色交叉质疑", sub: count(data.objections, "条异议"),
        sub2: data.objections?.length ? panFitText(data.objections[0]?.text || data.objections[0]?.reason || "", 190, 9.8) : "针对他人主张提出质疑", id: "board-objections"},
      {key: "respond", y: 378 + yOff, title: "点对点回应", sub: count(data.responses, "条回应"),
        sub2: "主张作者逐条回应异议", id: "board-responses"}
    ];
    for (let index = 0; index < boardNodes.length; index++) {
      const row = boardNodes[index];
      const state = stepStates[row.key];
      if (index > 0) {
        const prior = boardNodes[index - 1];
        parts.push(panEdge(465, prior.y + 78, 465, row.y, panEdgeState(stepStates[prior.key], state),
          {curve: "v", label: index === 1 ? "读取他人主张" : "异议发送给作者"}));
      }
      parts.push(panNode({x: 360, y: row.y, w: 210, h: 78, shape: "doc", state,
        title: row.title, sub: row.sub, sub2: row.sub2, nodeId: row.id, inspect: ["substep", row.key]}));
    }
    const active = new Set(isJobRunning ? lp.active_roles || [] : []);
    const failed = new Set(lp.failed_roles || []);
    const completed = new Set(lp.done_roles || []);
    const roleState = id => isSkipped ? "skipped" : active.has(id) ? "running" : failed.has(id) ? "failed"
      : completed.has(id) || data.claims?.some(claim => claim.role === id) ? "done" : "pending";
    PAN_ROLE_META.forEach((role, index) => {
      const y = 130 + yOff + index * 62;
      const mid = y + 28;
      const state = roleState(role.id);
      const roleClaims = data.claims?.filter(item => item.role === role.id).length ?? lp.role_claims?.[role.id];
      const roleObj = data.objections?.filter(item => item.role === role.id).length;
      parts.push(panEdge(196, mid, 360, 149 + yOff + index * 8, panEdgeState(state, stepStates.diverge),
        {flow: "role-to-board", label: index === 0 ? "各自写入主张" : ""}));
      parts.push(panEdge(360, 268 + yOff + index * 8, 196, mid + 9, panEdgeState(stepStates.critique, state),
        {flow: "board-to-role", label: index === 5 ? "黑板传递异议" : ""}));
      parts.push(panNode({x: 20, y, w: 176, h: 56, shape: "role", state, accent: role.color,
        title: `${role.name} · ${role.id}`, sub: roleClaims != null && roleObj != null ? `${roleClaims} 条主张 · ${roleObj} 条异议` : discussionStatsText(),
        nodeId: `role-${role.id}`, inspect: ["role", role.id]}));
    });
    const synthState = active.has("synthesizer") ? "running" : failed.has("synthesizer") ? "failed" : stepStates.synthesize;
    parts.push(panEdge(570, 417 + yOff, 668, 268 + yOff, panEdgeState(stepStates.respond, synthState),
      {label: "汇总黑板与异议", flow: "board-to-synthesizer"}));
    parts.push(panNode({x: 668, y: 214 + yOff, w: 204, h: 108, shape: "role", state: synthState, accent: "#4F46E5",
      title: "综合者 · synthesizer", sub: `${count(data.options, "候选方案")} · ${(data.decisions || []).length} 条决策`,
      sub2: "收敛主张、异议与工作包",
      model: boundModel("requirements", "synthesizer")?.model || "默认模型", nodeId: "role-synthesizer",
      inspect: ["role", "synthesizer"]}));
    parts.push(panEdge(872, 250 + yOff, 958, 173 + yOff, panEdgeState(synthState, stepStates.sign),
      {label: "候选方案回传", flow: "synth-to-sign"}));
    parts.push(panNode({x: 958, y: 134 + yOff, w: 212, h: 78, shape: "role", state: stepStates.sign,
      title: "回传六角色签署", sub: df.stanceText || "赞同 / 有条件 / 反对", sub2: "记录各角色立场与条件",
      nodeId: "discussion-signatures", inspect: ["substep", "sign"]}));
    parts.push(panEdge(1064, 212 + yOff, 1064, 256 + yOff, panEdgeState(stepStates.sign, stepStates.guard),
      {curve: "v", label: "签署立场与理由"}));
    parts.push(panNode({x: 958, y: 256 + yOff, w: 212, h: 78, shape: "hex", state: stepStates.guard,
      title: "伪共识守卫 / 整合复核", sub: data.board?.pseudo_check?.note || (stepStates.guard === "done" ? "复核已通过" : discussionStatsText()),
      sub2: "检测虚假一致与遗漏异议", nodeId: "discussion-guard", inspect: ["substep", "guard"]}));
    parts.push(panEdge(1064, 334 + yOff, 1064, 378 + yOff, stepStates.guard, {curve: "v", label: "复核后的共识"}));
    parts.push(panNode({x: 958, y: 378 + yOff, w: 212, h: 78, shape: "doc", state: baseState,
      title: "共识结论与纪要", sub: df.consensusLabel || discussionStatsText(),
      sub2: "输出结构化快照输入", nodeId: "discussion-consensus", inspect: ["substep", "guard"]}));
  } else if (stageKey === "snapshot") {
    width = 980;
    height = 286;
    const sf = ctx.facts.snapshot;
    const snap = sf.snap;
    const reqN = sf.reqItems.length;
    const conN = sf.conItems.length;
    const openN = sf.openItems.length;
    const catState = isSkipped ? "skipped" : (snap ? "done" : (baseState === "running" ? "running" : "pending"));
    const hashState = isSkipped ? "skipped" : (snap ? "done" : (baseState === "running" ? "running" : "pending"));
    const featState = isSkipped ? "skipped" : (sf.features.length ? "done" : (snap ? "done" : (baseState === "running" ? "running" : "pending")));
    parts.push(`<text class="pan-column-label" x="24" y="22">① 需求结构化提取</text>`);
    parts.push(`<text class="pan-column-label" x="380" y="22">② 哈希冻结与签核</text>`);
    parts.push(`<text class="pan-column-label" x="708" y="22">③ 功能模块桥梁</text>`);
    const previewOf = (arr, fallback) => arr.length ? `${arr[0].id || ""}: ${arr[0].text || ""}` : fallback;
    const cats = [
      { id: "snap-r", key: "requirement", title: `明确要求 (R) · ${reqN} 条`, sub: previewOf(sf.reqItems, "暂无明确要求"), y: 36 },
      { id: "snap-c", key: "constraint", title: `约束条件 (C) · ${conN} 条`, sub: previewOf(sf.conItems, "暂无约束条件"), y: 118 },
      { id: "snap-o", key: "open", title: `待澄清 (OPEN) · ${openN} 项`, sub: previewOf(sf.openItems, "无待澄清项"), y: 200 },
    ];
    cats.forEach((c, idx) => {
      parts.push(panEdge(264, c.y + 34, 380, 128 + idx * 14, panEdgeState(catState, hashState), {label: ["R 明确要求", "C 约束", "OPEN 待澄清"][idx]}));
      parts.push(panNode({ x: 24, y: c.y, w: 240, h: 68, shape: "doc", state: catState, title: c.title, sub: c.sub, nodeId: c.id, inspect: ["snap_group", c.key] }));
    });
    const shortHash = snap && snap.hash ? `SHA-256: ${String(snap.hash).replace(/^sha256:/, "").slice(0, 12)}` : "待签发哈希";
    parts.push(panNode({
      x: 380, y: 106, w: 226, h: 86, shape: "hex", state: hashState,
      title: `${sf.snapId || "REQSET"} ${sf.snapVer || "v—"}`,
      sub: shortHash,
      sub2: sf.confirmedBy ? `确认人：${sf.confirmedBy}` : "条目级不可变快照",
      nodeId: "snap-hash", inspect: ["substep", "snapshot-hash"],
    }));
    parts.push(panEdge(606, 149, 708, 149, panEdgeState(hashState, featState), { label: "映射功能" }));
    const featNames = sf.features.map((f) => f.name || f.id).filter(Boolean).slice(0, 3).join("、");
    parts.push(panNode({
      x: 708, y: 106, w: 248, h: 86, shape: "doc", state: featState,
      title: `功能清单 (${sf.features.length} 项)`,
      sub: featNames || (snap ? "已准备供草案与规格引用" : "待生成功能清单"),
      sub2: sf.features.length ? "快照 → 方案/模块桥梁" : "",
      nodeId: "snap-features", inspect: ["substep", "snapshot-features"],
    }));
  } else if (stageKey === "draft") {
    width = 960;
    height = 256;
    const drf = ctx.facts.draft;
    const { drafts, dA, dB, baseDraft } = drf;
    const stA = isSkipped ? "skipped" : (dA ? (dA.declined ? "failed" : "done") : (baseState === "running" ? "running" : "pending"));
    const stB = isSkipped ? "skipped" : (dB ? (dB.declined ? "failed" : "done") : (baseState === "running" ? "running" : "pending"));
    const fmtDraft = (d) => {
      if (!d) return baseState === "running" ? "独立出案中…" : "待生成草案";
      const days = d.commit_days ?? d.estimate?.commit_days;
      const isBase = d.group === baseDraft || d.draft_id === baseDraft;
      return `${days != null ? days + "天" : "—"} · ${(d.decisions || []).length}条决策 · ${d.attempts || 0}次重试${isBase ? " ★推荐" : ""}`;
    };
    const fmtDraftSub2 = (d, fallback) => {
      if (!d) return fallback;
      return d.summary || d.objective || (d.decisions?.[0]?.choice ? `决策：${d.decisions[0].choice}` : fallback);
    };
    const mName = ctx.modelFor("draft");
    parts.push(`<text class="pan-column-label" x="20" y="22">① 快照输入</text>`);
    parts.push(`<text class="pan-column-label" x="296" y="22">② A / B 独立平行出案</text>`);
    parts.push(`<text class="pan-column-label" x="706" y="22">③ 权衡汇总输出</text>`);
    parts.push(panNode({
      x: 296, y: 36, w: 280, h: 92, shape: "role", state: stA, accent: "#2563EB",
      title: `DRAFT-A · ${dA?.group_name || "交付优先"}`, sub: fmtDraft(dA),
      sub2: fmtDraftSub2(dA, "稳健落地与最小闭环"), model: mName,
      nodeId: "draft-a", inspect: ["draft", dA?.group || "A"],
    }));
    parts.push(panNode({
      x: 296, y: 146, w: 280, h: 92, shape: "role", state: stB, accent: "#7C3AED",
      title: `DRAFT-B · ${dB?.group_name || "体验优先"}`, sub: fmtDraft(dB),
      sub2: fmtDraftSub2(dB, "体验优化与扩展弹性"), model: mName,
      nodeId: "draft-b", inspect: ["draft", dB?.group || "B"],
    }));
    const outState = isSkipped ? "skipped" : (dA && dB ? "done" : (baseState === "running" ? "running" : "pending"));
    const snap = ctx.res.snapshot;
    const snapState = isSkipped ? "skipped" : (snap ? "done" : baseState);
    parts.push(panNode({x: 20, y: 94, w: 158, h: 86, shape: "doc", state: snapState,
      title: "快照 " + (snap?.version != null ? "v" + snap.version : "未提供"),
      sub: `${ctx.facts.snapshot.reqItems.length} 需求 · ${ctx.facts.snapshot.conItems.length} 约束`,
      sub2: "两组互不可见", nodeId: "draft-input", inspect: ["substep", "snapshot-hash"]}));
    parts.push(panEdge(178, 120, 296, 82, panEdgeState(snapState, stA), {label: "独立出案 A"}));
    parts.push(panEdge(178, 152, 296, 192, panEdgeState(snapState, stB), {label: "独立出案 B"}));
    parts.push(panEdge(576, 82, 706, 122, panEdgeState(stA, outState), {label: "A 方案"}));
    parts.push(panEdge(576, 192, 706, 152, panEdgeState(stB, outState), {label: "B 方案"}));
    const cmpText = drf.daysA != null && drf.daysB != null ? `工期：A ${drf.daysA}天 vs B ${drf.daysB}天` : `${drafts.length} 组就绪`;
    parts.push(panNode({
      x: 706, y: 94, w: 232, h: 86, shape: "doc", state: outState,
      title: "权衡对比 & 评审输入",
      sub: drafts.length ? `${drf.tradeoffs.length} 项权衡 · ${drf.decTotal} 条决策` : "等待两组出案完成",
      sub2: drafts.length ? cmpText : "进入多维评分评审",
      nodeId: "draft-merge", inspect: ["review_group", "all"],
    }));
  } else if (stageKey === "review") {
    width = 1070;
    height = 176;
    const rf = ctx.facts.review;
    const rev = rf.rev;
    const criteriaN = Object.values(rf.revDrafts).reduce((max, v) => Math.max(max, (v?.criteria || []).length), 0);
    const s1 = isSkipped ? "skipped" : (rev ? "done" : (baseState === "running" ? "running" : "pending"));
    const baseName = rf.baseDraft || "待裁决";
    const s2 = isSkipped ? "skipped" : (rev ? "done" : (baseState === "running" ? "running" : "pending"));
    const s3 = isSkipped ? "skipped" : (rf.hasPrd || baseState === "done" ? "done" : (baseState === "running" ? "running" : "pending"));
    parts.push(`<text class="pan-column-label" x="20" y="22">① 草案输入</text>`);
    parts.push(`<text class="pan-column-label" x="234" y="22">② 多维加权评分</text>`);
    parts.push(`<text class="pan-column-label" x="536" y="22">③ 基线裁决</text>`);
    parts.push(`<text class="pan-column-label" x="840" y="22">④ 正式文档输出</text>`);
    parts.push(panNode({x: 20, y: 46, w: 150, h: 88, shape: "doc", state: isSkipped ? "skipped" : (ctx.res.drafts?.length ? "done" : baseState),
      title: "DRAFT-A / B", sub: ctx.res.drafts?.length ? `${ctx.res.drafts.length} 组草案就绪` : "两组评审输入",
      sub2: ctx.facts.draft.tradeoffs.length ? `${ctx.facts.draft.tradeoffs.length} 项权衡对比` : "",
      nodeId: "review-input", inspect: ["draft", "all"]}));
    parts.push(panEdge(170, 90, 234, 90, panEdgeState(baseState, s1), {label: "草案"}));
    parts.push(panEdge(462, 90, 536, 90, panEdgeState(s1, s2), {label: "评分与分歧"}));
    parts.push(panEdge(768, 90, 840, 90, panEdgeState(s2, s3), {label: "基线与取舍"}));
    parts.push(panNode({ x: 234, y: 46, w: 228, h: 88, shape: "hex", state: s1,
      title: "多维加权评分", sub: rf.scoreLine || "待多维评分",
      sub2: `${rf.disagN} 处分歧${criteriaN ? ` · ${criteriaN} 个评审维度` : ""}`,
      nodeId: "rev-score", inspect: ["review_group", "all"] }));
    parts.push(panNode({ x: 536, y: 46, w: 232, h: 88, shape: "role", state: s2, accent: "#0D9488",
      title: "基线裁决", sub: `推荐基线：${baseName}`,
      sub2: rf.verdictText || "按加权分与风险收敛选定",
      model: ctx.modelFor("review"), nodeId: "rev-base", inspect: ["review_group", "all"] }));
    parts.push(panNode({ x: 840, y: 46, w: 208, h: 88, shape: "doc", state: s3,
      title: "同源 PRD 文档", sub: rf.hasPrd ? "PRD / proposal.md 已生成" : "待导出正式需求",
      sub2: "点击右侧查看与预览",
      nodeId: "rev-prd", inspect: ["substep", "review-prd"] }));
  } else if (stageKey === "spec") {
    width = 1084;
    height = 204;
    const spf = ctx.facts.spec;
    const spec = spf.spec;
    const inferredModCount = spf.inferredModCount;
    const ac = spf.ac;
    const { blocking, major, minor } = spf;
    const entry2Imported = ctx.entry2Active && Boolean(spec);
    const s1 = isSkipped ? "skipped" : ((inferredModCount > 0 || entry2Imported) ? "done" : (baseState === "running" ? "running" : "pending"));
    const s2 = isSkipped ? "skipped" : (ac ? (blocking > 0 ? "failed" : "done") : (entry2Imported ? "done" : (baseState === "running" ? "running" : "pending")));
    const s3 = isSkipped ? "skipped" : ((entry2Imported && (spec.status === "confirmed" || ctx.handedOff)) ? "done" : ctx.specGate.state);
    const specGateSub = (entry2Imported && s3 === "done")
      ? "入口 2 已确认"
      : (s3 === "done" ? (spf.specSigner ? `已确认 · ${spf.specSigner}` : ctx.specGate.text) : ctx.specGate.text);
    const specGateSub2 = s3 === "done" && spf.specVer ? `${spf.specVer} 已签核` : (s3 === "waiting" ? "点击查看签核详情" : "");
    const modTitle = inferredModCount > 0 ? `模块拆解 (${inferredModCount})` : (entry2Imported ? "已导入规格" : "模块拆解");
    const verPart = spf.specVer;
    const modSub = spec
      ? (entry2Imported
        ? ["入口 2 已导入", verPart, inferredModCount > 0 ? `${inferredModCount} 模块` : "已确认"].filter(Boolean).join(" · ")
        : [verPart || "v—", `${inferredModCount} 模块`, spf.accCount ? `${spf.accCount} 验收` : "", spf.commitDays != null ? `${spf.commitDays}天` : ""].filter(Boolean).join(" · "))
      : "待拆解";
    const modSub2 = spf.modNames.length ? `模块：${spf.modNames.join("、")}` : (entry2Imported ? "外部已审定规格" : "");
    parts.push(`<text class="pan-column-label" x="20" y="22">① 规格输入</text>`);
    parts.push(`<text class="pan-column-label" x="248" y="22">② 模块与验收拆解</text>`);
    parts.push(`<text class="pan-column-label" x="556" y="22">③ 确定性自审查</text>`);
    parts.push(`<text class="pan-column-label" x="854" y="22">④ 人工签核门</text>`);
    parts.push(panNode({x: 20, y: 46, w: 174, h: 88, shape: "doc", state: spec ? "done" : baseState,
      title: entry2Imported ? "入口 2 · 规格导入" : "基线 + 功能清单",
      sub: entry2Imported ? (spec.spec_id || "spec.json") : (spec?.base_draft ? `基线 ${spec.base_draft}` : "未提供"),
      sub2: entry2Imported ? "跳过需求讨论阶段" : `${ctx.facts.snapshot.features.length} 项功能映射`,
      nodeId: "spec-input", inspect: ["substep", "spec-input"]}));
    parts.push(panEdge(194, 90, 248, 90, panEdgeState(spec ? "done" : baseState, s1), {label: entry2Imported ? "导入规格" : "基线 / 功能"}));
    parts.push(panEdge(484, 90, 556, 90, panEdgeState(s1, s2), {label: "模块与验收"}));
    parts.push(panEdge(786, 90, 854, 90, panEdgeState(s2, s3), {label: "审查结果"}));
    if (blocking || escalationOf() || ctx.res.revisions?.length) {
      parts.push(panEdge(670, 134, 366, 134, "back-hot",
        {back: true, label: "自动修订 / 人工升级", curve: "arc", bend: 46}));
    }
    parts.push(panNode({ x: 248, y: 46, w: 236, h: 88, shape: "doc", state: s1, title: modTitle, sub: modSub, sub2: modSub2, nodeId: "spec-mod", inspect: ["module", "all"] }));
    parts.push(panNode({ x: 556, y: 46, w: 230, h: 88, shape: "hex", state: s2, title: "确定性自审查",
      sub: ac ? `阻断 ${blocking} · 重要 ${major} · 轻微 ${minor}` : (entry2Imported ? "外部已审定" : "待审查"),
      sub2: ac ? (blocking > 0 ? "存在阻断，需修订" : "零阻断 · 可进入签核") : "",
      nodeId: "spec-audit", inspect: ["substep", "spec-audit"] }));
    parts.push(panNode({ x: 854, y: 38, w: 206, h: 102, shape: "diamond", state: s3, title: "硬门 1 · 规格确认", sub: specGateSub, sub2: specGateSub2, nodeId: "spec-gate", inspect: ["substep", "spec-gate"] }));
  } else if (stageKey === "plan") {
    width = 656;
    height = 160;
    const hashMeta = panHashGateMeta(ctx);
    const sHash = hashMeta.state === "pending" && baseState === "running" ? "running" : hashMeta.state;
    const sSplit = ctx.allTasks.length ? "done" : (baseState === "running" ? "running" : "pending");
    const pr = ctx.p.plan_review || null;
    const prIssues = (pr && Array.isArray(pr.issues)) ? pr.issues.length : 0;
    const sReview = pr ? (prIssues > 0 && !isPlanReviewHandled(ctx.p) ? "waiting" : "done") : (ctx.allTasks.length ? "done" : "pending");
    parts.push(panEdge(190, 80, 224, 80, panEdgeState(sHash, sSplit)));
    parts.push(panEdge(414, 80, 448, 80, panEdgeState(sSplit, sReview)));
    parts.push(panNode({ x: 20, y: 44, w: 170, h: 72, shape: "hex", state: sHash, title: "SHA-256 门禁", sub: hashMeta.planSub, nodeId: "plan-hash", inspect: ["substep", "plan-hash"] }));
    parts.push(panNode({ x: 224, y: 44, w: 190, h: 72, shape: "role", state: sSplit, accent: "#0284C7", title: "任务拆分", sub: `开发 ${ctx.devTasks.length} / 测试 ${ctx.testTasks.length} / 评审 ${ctx.reviewTasks.length}`, model: ctx.modelFor("plan"), nodeId: "plan-split", inspect: ["substep", "plan-split"] }));
    parts.push(panNode({ x: 448, y: 44, w: 184, h: 72, shape: "hex", state: sReview, title: "计划评审", sub: pr ? (prIssues ? planReviewText(ctx.p, prIssues) : "无问题 · 通过") : "待评审", nodeId: "plan-review", inspect: ["substep", "plan-review"] }));
  } else if (stageKey === "graph") {
    const L = graphLayers();
    const ge = graphEdges();
    let outputs = [];
    if (!L.length) {
      width = 420;
      height = 140;
      parts.push(panNode({ x: 60, y: 36, w: 300, h: 68, shape: "hex", state: baseState, title: "依赖编排 (DAG)", sub: "等待任务计划生成后分层展示", nodeId: "graph-empty" }));
      outputs = [{x: 360, y: 70}];
    } else {
      const nw = 134, nh = 56, gx = 62, gy = 18;
      const maxRows = Math.max(1, ...L.map((l) => l.length));
      width = Math.max(460, 44 + L.length * nw + Math.max(0, L.length - 1) * gx + 24);
      height = Math.max(160, 46 + maxRows * nh + Math.max(0, maxRows - 1) * gy + 20);
      const pos = new Map();
      L.forEach((layer, li) => {
        const lx = 24 + li * (nw + gx);
        parts.push(`<text class="pan-node-model" x="${lx + nw / 2}" y="20" text-anchor="middle">Layer ${li + 1} (${layer.length})</text>`);
        const offset = (maxRows - layer.length) / 2;
        layer.forEach((id, ri) => {
          pos.set(id, { x: lx, y: 34 + (ri + offset) * (nh + gy) });
        });
      });
      ge.forEach((e) => {
        const a = pos.get(e.from), b = pos.get(e.to);
        if (!a || !b) return;
        const ta = taskById(e.from) || {}, tb = taskById(e.to) || {};
        parts.push(panEdge(a.x + nw, a.y + nh / 2, b.x, b.y + nh / 2, panEdgeState(ta.status || "pending", tb.status || "pending")));
      });
      outputs = L[L.length - 1].map(id => pos.get(id)).filter(Boolean)
        .map(node => ({x: node.x + nw, y: node.y + nh / 2}));
      ctx.devTasks.forEach((t) => {
        const at = pos.get(t.task_id);
        if (!at) return;
        parts.push(panNode({
          x: at.x, y: at.y, w: nw, h: nh, shape: "role", state: t.status || "pending", accent: "#7C3AED",
          title: `${t.task_id} ${panClip(t.name, 7)}`, sub: `${(t.design_refs || [])[0] || "—"} · ${PAN_STATE_TEXT[t.status] || t.status}`,
          taskId: t.task_id, nodeId: `dag-${t.task_id}`,
        }));
      });
    }
    if (showGraphGate) {
      const gate = executionGate(ctx);
      const y = Math.round(height / 2 - 41);
      outputs.forEach((point, index) => parts.push(panEdge(point.x, point.y, width + 40, y + 41,
        panEdgeState(baseState, gate.state), {label: index === 0 ? "校验后的 DAG" : ""})));
      parts.push(panNode({x: width + 40, y, w: 182, h: 82, shape: "diamond",
        ...gate, nodeId: "gate-plan"}));
      width += 240;
    }
  } else if (stageKey === "execution") {
    const devList = ctx.devTasks;
    const evs = ctx.visibleEvents;
    const gateInfo = panHumanGateInfo(ctx);
    const hasScaffoldReady = evs.some((e) => e.action === "scaffold_ready")
      || ctx.allTasks.some((t) => t.status !== "pending")
      || evs.some((e) => ["task_dispatched", "task_started"].includes(e.action));
    const hasScaffoldFailed = ctx.waiting?.gate_type === "scaffold_failed"
      || evs.some((e) => e.action === "scaffold_failed");
    const hasProfileRetry = !hasScaffoldReady && !hasScaffoldFailed
      && evs.some((e) => e.action === "profile_validation_failed");
    const scaffoldState = ctx.waiting?.gate_type === "scaffold_failed"
      ? "failed"
      : (hasScaffoldReady ? "done" : (hasScaffoldFailed ? "failed" : ((baseState === "running" || hasProfileRetry) ? "running" : "pending")));
    const scaffoldSub = ctx.waiting?.gate_type === "scaffold_failed"
      ? "装配失败 · 待接管"
      : (scaffoldState === "done" ? "工作区已就绪" : (scaffoldState === "failed" ? "装配检查失败" : (hasProfileRetry ? "画像校验重试中…" : (scaffoldState === "running" ? "初始化工作区…" : "待开始"))));

    const iterStartSeq = Number(ctx.p?.iteration_start_seq || 0);
    const taccEvs = iterStartSeq > 1
      ? evs.filter((e) => Number(e && e.seq || 0) >= iterStartSeq)
      : evs;
    const taccWaiting = Boolean(ctx.waiting && String(ctx.waiting.gate_type || "").startsWith("t_acc_"));
    const taccPassed = taccEvs.some((e) => e.action === "t_acc_passed")
      || Boolean(ctx.p.delivery_gate && ctx.p.delivery_gate.evidence_ref)
      || (iterStartSeq <= 1 && S.beta?.report?.status === "passed")
      || ["delivery_pending", "completed"].includes(ctx.p.status);
    const taccFailed = taccWaiting
      || (!taccPassed && taccEvs.some((e) => ["t_acc_failed", "t_acc_input_error", "t_acc_internal_error"].includes(e.action)))
      || (!taccPassed && iterStartSeq <= 1 && S.beta?.report?.status === "failed");
    const taccRunning = !taccPassed && !taccFailed && (ctx.p.phase === "acceptance"
      || taccEvs.some((e) => ["t_acc_started", "t_acc_baseline_frozen", "t_acc_repair_dispatched"].includes(e.action)));
    const taccState = taccFailed ? "failed" : (taccPassed ? "done" : (taccRunning ? "running" : "pending"));
    const taccSub = taccWaiting
      ? "验收失败 · 待接管"
      : (taccState === "done" ? "T-ACC 已通过" : (taccState === "failed" ? "T-ACC 验收失败" : (taccState === "running" ? "装配与验收中…" : "待开始")));

    const showHumanGate = gateInfo.waiting || ctx.failedTasks.length > 0;
    if (!devList.length) {
      width = showHumanGate ? 744 : 564;
      height = 156;
      parts.push(panNode({ x: 20, y: 42, w: 176, h: 72, shape: "hex", state: scaffoldState, title: "装配准备 · Scaffold", sub: scaffoldSub, nodeId: "exec-scaffold", jump: "execution" }));
      if (showHumanGate) {
        parts.push(panEdge(196, 78, 248, 78, scaffoldState === "failed" ? "failed" : panEdgeState(scaffoldState, gateInfo.state), { noBreaker: true, label: "阻断转人工", fromNode: "exec-scaffold" }));
        parts.push(panNode({ x: 248, y: 31, w: 212, h: 94, shape: "diamond", state: gateInfo.state, title: gateInfo.title, sub: gateInfo.sub, nodeId: "exec-human-gate", jump: "execution" }));
      } else {
        parts.push(panEdge(196, 78, 238, 78, panEdgeState(scaffoldState, baseState)));
        parts.push(panNode({ x: 238, y: 44, w: 304, h: 68, shape: "role", state: baseState, accent: "#4F46E5", title: "执行流水线", sub: "等待计划批准后派发开发 / 测试 / 评审任务", model: ctx.modelFor("execution"), nodeId: "exec-empty" }));
      }
    } else {
      const rows = devList.slice(0, 12);
      const anyRepair = rows.some((t) => {
        const testT = testsFor(t.task_id)[0] || null;
        return Number(testT?.repair_round || t.repair_round || 0) > 0;
      });
      const rowH = anyRepair ? 92 : 76;
      const topPad = showHumanGate ? 34 : 22;
      const bottomPad = showHumanGate ? 34 : 20;
      height = Math.max(196, topPad + rows.length * rowH + bottomPad);
      const centerY = Math.round((topPad + rows.length * rowH) / 2);

      const artCount = (S.workspace && Array.isArray(S.workspace.files) && S.workspace.files.length)
        ? S.workspace.files.length
        : ctx.allTasks.reduce((n, t) => n + ((t.artifact_ids || []).length), 0);
      const allDone = ctx.allTasks.length > 0 && ctx.allTasks.every((t) => ["done", "skipped"].includes(t.status));
      const anyDevDone = ctx.devTasks.some((t) => t.status === "done");
      const anyRunning = ctx.allTasks.some((t) => t.status === "running");
      const artState = allDone
        ? "done"
        : ((artCount > 0 || anyDevDone) ? (anyRunning ? "running" : "done") : (anyRunning ? "running" : "pending"));
      const artSub = artCount > 0 ? `${artCount} 份产物已落盘` : (anyRunning ? "产物写入中…" : "等待产物落盘");

      const xScaf = 20, wScaf = 176;
      const xDev = 242, wDev = 174;
      const xTest = 458, wTest = 192;
      const xRev = 690, wRev = 148;
      const xArt = 882, wArt = 168;
      const xTacc = 1094, wTacc = 188;
      const xGate = 1326, wGate = 212;
      width = showHumanGate ? (xGate + wGate + 24) : (xTacc + wTacc + 24);

      const scafY = Math.round(centerY - 36);
      const artY = Math.round(centerY - 36);
      const taccY = Math.round(centerY - 37);
      const gateY = Math.round(centerY - 47);

      const rowIndexById = new Map(rows.map((t, idx) => [t.task_id, idx]));
      const devIdSet = new Set(rows.map((t) => t.task_id));
      const ge = graphEdges();
      const depMap = new Map(rows.map((t) => [t.task_id, new Set()]));
      rows.forEach((t) => {
        (t.depends_on || []).forEach((dep) => { if (devIdSet.has(dep) && dep !== t.task_id) depMap.get(t.task_id).add(dep); });
      });
      ge.forEach((e) => {
        if (devIdSet.has(e.from) && devIdSet.has(e.to) && e.from !== e.to) depMap.get(e.to).add(e.from);
      });

      // 轻量化跨模块依赖连线（绘制在写代码列左侧留白，不遮挡主流水线）
      rows.forEach((t, idx) => {
        const deps = [...(depMap.get(t.task_id) || [])];
        deps.forEach((depId, dIdx) => {
          const fromIdx = rowIndexById.get(depId);
          if (fromIdx == null) return;
          const y1 = topPad + fromIdx * rowH + 31;
          const y2 = topPad + idx * rowH + 31;
          const gutterX = xDev - 14 - (dIdx % 3) * 6;
          parts.push(panEdge(xDev, y1, xDev, y2, "pending", {
            dep: true,
            path: `M ${xDev} ${y1} C ${gutterX} ${y1}, ${gutterX} ${y2}, ${xDev} ${y2}`,
          }));
        });
      });

      const nodeAnchors = new Map();
      let firstFailedAnchor = null;
      const registerAnchor = (keys, anchor, isFailed) => {
        keys.filter(Boolean).forEach((k) => nodeAnchors.set(k, anchor));
        if (isFailed && !firstFailedAnchor) firstFailedAnchor = anchor;
      };
      const scaffoldAnchor = { kind: "scaffold", nodeId: "exec-scaffold", x: xScaf + wScaf / 2, bottomY: scafY + 72 };
      const taccAnchor = { kind: "tacc", nodeId: "exec-tacc", x: xTacc + wTacc, midY: taccY + 37 };
      nodeAnchors.set("exec-scaffold", scaffoldAnchor);
      nodeAnchors.set("exec-tacc", taccAnchor);

      rows.forEach((t, idx) => {
        const ry = topPad + idx * rowH;
        const testT = testsFor(t.task_id)[0] || null;
        const revT = testT ? (reviewsFor(testT.task_id)[0] || null) : (reviewsFor(t.task_id)[0] || null);
        const stDev = t.status || "pending";
        const stTest = testT ? (testT.status || "pending") : "skipped";
        const stRev = revT ? (revT.status || "pending") : "skipped";
        const deps = [...(depMap.get(t.task_id) || [])];
        const isDevFail = ["failed", "blocked"].includes(stDev);
        const isTestFail = ["failed", "blocked"].includes(stTest);
        const isRevFail = ["failed", "blocked"].includes(stRev);

        registerAnchor([t.task_id, `exec-${t.task_id}`], {
          kind: "row", nodeId: `exec-${t.task_id}`, rowIdx: idx,
          x: xDev + wDev / 2, topY: ry, bottomY: ry + 62,
        }, isDevFail);
        if (testT) {
          registerAnchor([testT.task_id, `exec-${t.task_id}-t`], {
            kind: "row", nodeId: `exec-${t.task_id}-t`, rowIdx: idx,
            x: xTest + wTest / 2, topY: ry, bottomY: ry + 62,
          }, isTestFail);
        }
        if (revT) {
          registerAnchor([revT.task_id, `exec-${t.task_id}-r`], {
            kind: "row", nodeId: `exec-${t.task_id}-r`, rowIdx: idx,
            x: xRev + wRev / 2, topY: ry, bottomY: ry + 62,
          }, isRevFail);
        }

        // 装配准备 → 写代码（仅无前置跨模块依赖的根任务或全量轻连接）
        if (!deps.length) {
          parts.push(panEdge(xScaf + wScaf, scafY + 36, xDev, ry + 31, panEdgeState(scaffoldState, stDev), { label: idx === 0 ? "就绪" : "" }));
        }

        let devModel = deps.length
          ? `依赖 ${deps.join(", ")}`
          : (Number(t.repair_round || 0) > 0 ? `自修 ${t.repair_round}/${t.max_retry || 3}` : "");
        if (isDevFail) {
          const devReasonRaw = t.last_error || latestEvidenceText(t)
            || (ctx.waiting?.object_id === t.task_id ? failureReasonOf(ctx.waiting, t) : "");
          const devReasonLine = String(devReasonRaw || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean)[0] || "";
          if (devReasonLine && !GENERIC_FAILURE.test(devReasonLine)) {
            devModel = panClip(devReasonLine, 20);
          } else if (!devModel) {
            devModel = stDev === "blocked" ? "已阻断" : "执行失败";
          }
        }
        parts.push(panNode({
          x: xDev, y: ry, w: wDev, h: 62, shape: "role", state: stDev, accent: "#4F46E5",
          title: `${t.task_id} 写代码`, sub: t.name, model: devModel,
          taskId: t.task_id, nodeId: `exec-${t.task_id}`,
        }));

        // 写代码 → 跑测试：上游成功连线保持绿色，不因下游测试失败误染红
        parts.push(panEdge(xDev + wDev, ry + 31, xTest, ry + 31, panEdgeState(stDev, stTest), { label: "代码" }));

        const repairRound = Number(testT?.repair_round || t.repair_round || 0);
        const maxRetry = Number(testT?.max_retry || testT?.repair_max || 3);
        const latestEv = testT?.evidence?.at(-1) || null;
        const exitCode = (latestEv && latestEv.exit_code != null && !isGeneratedEvidence(latestEv)) ? latestEv.exit_code : null;
        let testSub = testT ? `测试 · ${PAN_STATE_TEXT[stTest] || stTest}` : "无测试节点";
        let testModel = "";
        if (testT && isTestFail) {
          const reasonRaw = testT.last_error || latestEvidenceText(testT)
            || (ctx.waiting?.object_id === testT.task_id ? failureReasonOf(ctx.waiting, testT) : "");
          const reasonLine = String(reasonRaw || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean)[0] || "";
          const subParts = [];
          if (repairRound > 0) subParts.push(`自修 ${repairRound}/${maxRetry}`);
          else subParts.push("测试失败");
          if (exitCode != null) subParts.push(`exit=${exitCode}`);
          testSub = subParts.join(" · ");
          if (reasonLine && !GENERIC_FAILURE.test(reasonLine)) testModel = panClip(reasonLine, 20);
        } else if (testT && repairRound > 0) {
          testSub = `${PAN_STATE_TEXT[stTest] || stTest} · 自修 ${repairRound}/${maxRetry}`;
        }

        parts.push(panNode({
          x: xTest, y: ry, w: wTest, h: 62, shape: "hex", state: stTest,
          title: testT ? `${testT.task_id} 跑测试命令` : "测试", sub: testSub, model: testModel,
          taskId: testT ? testT.task_id : "", nodeId: `exec-${t.task_id}-t`,
        }));

        // 定向自修回路（repair_round > 0 时绘制从测试退回写代码的回环边）
        if (testT && repairRound > 0) {
          const healEdgeState = isTestFail ? "failed" : "back-hot";
          parts.push(panEdge(xTest + wTest / 2, ry + 62, xDev + wDev / 2, ry + 62, healEdgeState, {
            back: true,
            curve: "arc",
            bend: 22,
            label: `自修 ${repairRound}/${maxRetry}`,
            flow: `self-heal-${t.task_id}`,
          }));
        }

        parts.push(panEdge(xTest + wTest, ry + 31, xRev, ry + 31, panEdgeState(stTest, stRev), { label: "证据" }));
        parts.push(panNode({
          x: xRev, y: ry, w: wRev, h: 62, shape: "role", state: stRev, accent: "#0D9488",
          title: revT ? `${revT.task_id} 评审` : "评审", sub: revT ? `评审 · ${PAN_STATE_TEXT[stRev] || stRev}` : "无评审节点",
          taskId: revT ? revT.task_id : "", nodeId: `exec-${t.task_id}-r`,
        }));

        const tailState = revT ? stRev : (testT ? stTest : stDev);
        parts.push(panEdge(xRev + wRev, ry + 31, xArt, artY + 36, panEdgeState(tailState, artState), { label: idx === 0 ? "产物" : "" }));
      });

      parts.push(panNode({
        x: xScaf, y: scafY, w: wScaf, h: 72, shape: "hex", state: scaffoldState,
        title: "装配准备 · Scaffold", sub: scaffoldSub, nodeId: "exec-scaffold", jump: "execution",
      }));
      parts.push(panNode({
        x: xArt, y: artY, w: wArt, h: 72, shape: "doc", state: artState,
        title: "产物文件落盘", sub: artSub, nodeId: "exec-artifacts", jump: "execution",
      }));
      parts.push(panEdge(xArt + wArt, artY + 36, xTacc, taccY + 37, panEdgeState(artState, taccState), { label: "装配" }));
      parts.push(panNode({
        x: xTacc, y: taccY, w: wTacc, h: 74, shape: "hex", state: taccState,
        title: "阶段 3 装配 & T-ACC", sub: taccSub, nodeId: "exec-tacc", jump: "execution",
      }));

      if (showHumanGate) {
        const waitObjId = String(ctx.waiting?.object_id || gateInfo.objectId || "").trim();
        let src = null;
        if (gateInfo.gateType === "scaffold_failed" || waitObjId === "exec-scaffold") {
          src = scaffoldAnchor;
        } else if (gateInfo.gateType.startsWith("t_acc_") || waitObjId === "exec-tacc") {
          src = taccAnchor;
        } else {
          src = nodeAnchors.get(waitObjId)
            || firstFailedAnchor
            || (scaffoldState === "failed" ? scaffoldAnchor : (taccState === "failed" ? taccAnchor : nodeAnchors.get(rows[0].task_id)));
        }

        if (src && src.kind === "scaffold") {
          const routeY = height - 14;
          parts.push(panEdge(src.x, src.bottomY, xGate + wGate / 2, gateY + 94, "failed", {
            noBreaker: true, label: "装配阻断转人工", fromNode: src.nodeId,
            path: `M ${src.x} ${src.bottomY} C ${src.x} ${routeY}, ${xGate + wGate / 2} ${routeY}, ${xGate + wGate / 2} ${gateY + 94}`,
            mx: Math.round((src.x + xGate + wGate / 2) / 2), my: routeY - 4,
          }));
        } else if (src && src.kind === "tacc") {
          parts.push(panEdge(src.x, src.midY, xGate, gateY + 47, "failed", {
            noBreaker: true, label: "验收转人工", fromNode: src.nodeId,
          }));
        } else if (src) {
          const useTopRoute = src.rowIdx === 0 && rows.length > 1;
          if (useTopRoute) {
            const routeY = 10;
            parts.push(panEdge(src.x, src.topY, xGate + wGate / 2, gateY, "failed", {
              noBreaker: true, label: "阻断转人工", fromNode: src.nodeId,
              path: `M ${src.x} ${src.topY} C ${src.x} ${routeY}, ${xGate + wGate / 2} ${routeY}, ${xGate + wGate / 2} ${gateY}`,
              mx: Math.round((src.x + xGate + wGate / 2) / 2), my: 18,
            }));
          } else {
            const routeY = height - 14;
            parts.push(panEdge(src.x, src.bottomY, xGate + wGate / 2, gateY + 94, "failed", {
              noBreaker: true, label: "阻断转人工", fromNode: src.nodeId,
              path: `M ${src.x} ${src.bottomY} C ${src.x} ${routeY}, ${xGate + wGate / 2} ${routeY}, ${xGate + wGate / 2} ${gateY + 94}`,
              mx: Math.round((src.x + xGate + wGate / 2) / 2), my: routeY - 4,
            }));
          }
        }
        parts.push(panNode({
          x: xGate, y: gateY, w: wGate, h: 94, shape: "diamond", state: gateInfo.state,
          title: gateInfo.title, sub: gateInfo.sub, nodeId: "exec-human-gate", jump: "execution",
        }));
      }
    }
  } else if (stageKey === "delivery") {
    width = 740;
    height = 240;
    const dlv = ctx.dlv;
    const items = (dlv && Array.isArray(dlv.items) && dlv.items.length)
      ? dlv.items.map((it) => ({ acc: it.acceptance || acceptanceOf(it, taskById(it.task_id)) }))
      : [];
    const passedN = items.filter((i) => i.acc === "passed").length;
    const unverN = items.filter((i) => i.acc === "unverified").length;
    const failedN = items.filter((i) => i.acc === "failed").length;
    const triState = (cnt, okState) => (items.length ? (cnt > 0 ? okState : "skipped") : "pending");
    const stP = triState(passedN, "passed");
    const stU = triState(unverN, "waiting");
    const stF = triState(failedN, "failed");
    const dlvWait = ctx.p.status === "delivery_pending"
      || Boolean(ctx.waiting && (
        ctx.waiting.gate_type === "delivery_confirm"
        || String(ctx.waiting.gate_type || "").startsWith("t_acc_")
        || String(ctx.waiting.gate_type || "").startsWith("final_review")
        || /^(T-ACC(?:$|-R)|FR-R)/i.test(String(ctx.waiting.object_id || ""))
      ));
    const gateSt = (ctx.p.status === "completed" || (dlv && dlv.status === "confirmed"))
      ? "done"
      : (dlv && dlv.status === "rejected"
        ? "failed"
        : (dlvWait ? "waiting" : (baseState === "running" ? "running" : "pending")));
    const gateSub = gateSt === "waiting"
      ? (ctx.p.status === "delivery_pending" || ctx.waiting?.gate_type === "delivery_confirm"
        ? "待人工确认"
        : `待人工处理 · ${ctx.waiting?.object_id || "验收门"}`)
      : (gateSt === "done" ? "已确认交付" : (gateSt === "running" ? "验收评审中" : (gateSt === "failed" ? "已退回" : "未进入")));
    const sumSt = ctx.p.status === "completed" || S.summary ? "done" : "pending";
    const rows = [
      { id: "dlv-passed", title: `passed 通过 (${passedN})`, sub: "命令验证 exit=0", state: stP, y: 18 },
      { id: "dlv-unver", title: `unverified 未验证 (${unverN})`, sub: "无命令/生成证据", state: stU, y: 92 },
      { id: "dlv-failed", title: `failed 失败 (${failedN})`, sub: "验证未通过", state: stF, y: 166 },
    ];
    rows.forEach((r) => {
      parts.push(panEdge(206, r.y + 28, 276, 120, panEdgeState(r.state, gateSt)));
      parts.push(panNode({ x: 20, y: r.y, w: 186, h: 56, shape: "doc", state: r.state, title: r.title, sub: r.sub, nodeId: r.id, inspect: ["delivery_bucket", {"dlv-passed":"passed", "dlv-unver":"unverified", "dlv-failed":"failed"}[r.id]] }));
    });
    parts.push(panEdge(454, 120, 520, 120, panEdgeState(gateSt, sumSt)));
    parts.push(panNode({ x: 276, y: 78, w: 178, h: 84, shape: "diamond", state: gateSt, title: "硬门 3 · 交付确认", sub: gateSub, jump: "delivery", nodeId: "gate-delivery" }));
    parts.push(panNode({ x: 520, y: 84, w: 190, h: 72, shape: "doc", state: sumSt, title: "完成归档", sub: S.summary ? "终态总结已生成" : (sumSt === "done" ? "已归档" : "待终态生成"), nodeId: "terminal-archive", jump: "delivery" }));
  }

  return {
    width, height, svg: parts.join(""),
    title: PAN_STAGE_LABELS[stageKey] || stageKey,
    stageKey, state: baseState, modelName: ctx.modelFor(stageKey),
  };
}

function panHashGateMeta(ctx) {
  const specConfirmed = Boolean(
    ctx.facts?.spec?.specConfirmed
    || ctx.specGate?.state === "done"
    || ctx.specObj?.status === "confirmed"
    || ctx.p?.spec?.status === "confirmed"
  );
  if (ctx.handoffFailed) return { state: "failed", sub: "校验失败", planSub: "校验失败" };
  if (ctx.handedOff) return { state: "done", sub: "需求模块 → 编排器 已通过", planSub: "哈希一致" };
  if (specConfirmed) return { state: "ready", sub: "已签核 · 待编排交接", planSub: "已签核 · 待编排交接" };
  return { state: "pending", sub: "待规格签核交接", planSub: "待交接" };
}

function executionGate(ctx) {
  const waiting = ctx.waiting?.gate_type === "plan_approval";
  const approved = !waiting && isPlanReviewHandled(ctx.p);
  return {state: waiting ? "waiting" : approved ? "done" : "pending",
    title: "硬门 2 · 执行前审批", sub: waiting ? "等待批准开始执行" : approved ? "已批准" : "待审阅", jump: "graph"};
}

function buildCompactOverview(ctx) {
  const w = 1568, h = 668;
  const st = ctx.stages;
  const f = ctx.facts;
  const parts = [];

  // 双泳道背景框与标题（下泳道标题向右错开，避免与跨泳道交接线相交）
  parts.push(`<rect class="pan-lane-bg" x="12" y="14" width="1544" height="228" rx="14"/>`);
  parts.push(`<text class="pan-lane-label" x="28" y="38">需求产出阶段（1–5）· 需求模块 ${esc(portOf("requirements", 8011))}（产品与架构部）</text>`);
  parts.push(`<rect class="pan-lane-bg" x="12" y="346" width="1544" height="308" rx="14"/>`);
  parts.push(`<text class="pan-lane-label" x="216" y="370">编排交付阶段（6–9）· 编排器 ${esc(portOf("orchestrator", 8012))}（研发与测试部）</text>`);

  // 状态派生
  const e1State = ctx.entry1Active ? "done" : (ctx.entry2Active ? "skipped" : "pending");
  const e2State = ctx.entry2Active ? "done" : (ctx.entry1Active ? "skipped" : "pending");
  const specGateState = (ctx.entry2Active && ctx.p.spec)
    ? (ctx.specGate.state === "done" || ctx.p.spec.status === "confirmed" ? "done" : ctx.specGate.state)
    : (ctx.entry2Active ? "skipped" : ctx.specGate.state);
  const specGateSub = (ctx.entry2Active && ctx.p.spec && specGateState === "done")
    ? "入口 2 已确认"
    : (specGateState === "done"
      ? (f.spec.specSigner ? `已确认 · ${f.spec.specSigner}` : ctx.specGate.text)
      : (specGateState === "waiting" ? "自审通过 · 待确认" : ctx.specGate.text));
  const specGateSub2 = specGateState === "done" && f.spec.specVer
    ? `${f.spec.specVer} 已签核`
    : (specGateState === "waiting" ? "点击查看签核详情" : "");
  const hashMeta = panHashGateMeta(ctx);
  const hashState = hashMeta.state;
  const planGate = executionGate(ctx);
  const planGateState = planGate.state;
  const failGateInfo = panHumanGateInfo(ctx);
  const failGateState = failGateInfo.state;
  const dlvGateWait = ctx.p.status === "delivery_pending"
    || Boolean(ctx.waiting && (
      ctx.waiting.gate_type === "delivery_confirm"
      || String(ctx.waiting.gate_type || "").startsWith("t_acc_")
      || String(ctx.waiting.gate_type || "").startsWith("final_review")
      || /^(T-ACC(?:$|-R)|FR-R)/i.test(String(ctx.waiting.object_id || ""))
    ));
  const dlvGateState = (ctx.p.status === "completed" || (ctx.dlv && ctx.dlv.status === "confirmed"))
    ? "done"
    : (ctx.dlv && ctx.dlv.status === "rejected"
      ? "failed"
      : (dlvGateWait ? "waiting" : (st.delivery.state === "running" ? "running" : "pending")));
  const dlvGateSub = dlvGateWait
    ? (ctx.p.status === "delivery_pending" || ctx.waiting?.gate_type === "delivery_confirm"
      ? "等待确认"
      : `待处理 · ${ctx.waiting?.object_id || "验收门"}`)
    : (dlvGateState === "done" ? "已确认" : (dlvGateState === "running" ? "验收中" : (dlvGateState === "failed" ? "已退回" : "人工门")));
  const doneArchState = ctx.p.status === "completed" ? "done" : "pending";

  // 节点坐标（更舒展的卡片宽度与高度，确保两行真实摘要与右下角「详情↗」完全分离、零压字）
  const upperY = 58;
  const lowerY = 396;
  const N = {
    e1: { x: 24, y: upperY + 21, w: 158, h: 56 },
    discussion: { x: 204, y: upperY, w: 186, h: 98 },
    snapshot: { x: 412, y: upperY, w: 198, h: 98 },
    draft: { x: 632, y: upperY, w: 188, h: 98 },
    review: { x: 842, y: upperY, w: 198, h: 98 },
    spec: { x: 1062, y: upperY, w: 216, h: 98 },
    specGate: { x: 1304, y: upperY - 2, w: 222, h: 102 },

    e2: { x: 24, y: 262, w: 158, h: 54 },
    hashGate: { x: 610, y: 258, w: 278, h: 62 },

    plan: { x: 24, y: lowerY, w: 168, h: 90 },
    graph: { x: 222, y: lowerY, w: 204, h: 90 },
    planGate: { x: 472, y: lowerY - 8, w: 214, h: 104 },
    execution: { x: 722, y: lowerY, w: 182, h: 90 },
    failGate: { x: 698, y: 518, w: 230, h: 100 },
    delivery: { x: 940, y: lowerY, w: 170, h: 90 },
    dlvGate: { x: 1144, y: lowerY - 8, w: 208, h: 104 },
    archive: { x: 1386, y: lowerY + 16, w: 154, h: 58 },
  };

  // 正向连接线（先画线，后画节点保证清晰层级）
  const connectH = (a, b, sA, sB) => panEdge(a.x + a.w, a.y + a.h / 2, b.x, b.y + b.h / 2, panEdgeState(sA, sB));
  parts.push(connectH(N.e1, N.discussion, e1State, st.discussion.state));
  parts.push(connectH(N.discussion, N.snapshot, st.discussion.state, st.snapshot.state));
  parts.push(connectH(N.snapshot, N.draft, st.snapshot.state, st.draft.state));
  parts.push(connectH(N.draft, N.review, st.draft.state, st.review.state));
  parts.push(connectH(N.review, N.spec, st.review.state, st.spec.state));
  parts.push(connectH(N.spec, N.specGate, st.spec.state, specGateState));

  // 桥接连线：规格人工决策 → SHA-256 门禁，入口 2 → SHA-256 门禁，SHA-256 门禁 → 任务计划
  parts.push(panEdge(N.specGate.x + N.specGate.w / 2, N.specGate.y + N.specGate.h, N.hashGate.x + N.hashGate.w, N.hashGate.y + N.hashGate.h / 2, panEdgeState(specGateState, hashState), {
    path: `M ${N.specGate.x + N.specGate.w / 2} ${N.specGate.y + N.specGate.h} C ${N.specGate.x + N.specGate.w / 2} 289, ${N.hashGate.x + N.hashGate.w + 90} 289, ${N.hashGate.x + N.hashGate.w} ${N.hashGate.y + N.hashGate.h / 2}`,
    mx: 1125, my: 284, label: "签核交接",
  }));
  parts.push(panEdge(N.e2.x + N.e2.w, N.e2.y + N.e2.h / 2, N.hashGate.x, N.hashGate.y + N.hashGate.h / 2, panEdgeState(e2State, hashState)));
  const hx = N.hashGate.x + N.hashGate.w / 2;
  const hy = N.hashGate.y + N.hashGate.h;
  const px = N.plan.x + N.plan.w / 2;
  const py = N.plan.y;
  const turnY = 334;
  parts.push(panEdge(hx, hy, px, py, panEdgeState(hashState, st.plan.state), {
    fromNode: "gate-sha256",
    flow: "hash-to-plan",
    path: `M ${hx} ${hy} L ${hx} ${turnY - 6} Q ${hx} ${turnY} ${hx - 6} ${turnY} L ${px + 6} ${turnY} Q ${px} ${turnY} ${px} ${turnY + 6} L ${px} ${py}`,
    mx: Math.round((hx + px) / 2), my: turnY - 4,
  }));

  // 编排泳道正向连线
  parts.push(connectH(N.plan, N.graph, st.plan.state, st.graph.state));
  parts.push(connectH(N.graph, N.planGate, st.graph.state, planGateState));
  parts.push(connectH(N.planGate, N.execution, planGateState, st.execution.state));
  parts.push(connectH(N.execution, N.delivery, st.execution.state, st.delivery.state));
  parts.push(connectH(N.delivery, N.dlvGate, st.delivery.state, dlvGateState));
  parts.push(connectH(N.dlvGate, N.archive, dlvGateState, doneArchState));
  // 执行 → 失败接管人工门
  parts.push(panEdge(N.execution.x + N.execution.w / 2, N.execution.y + N.execution.h, N.failGate.x + N.failGate.w / 2, N.failGate.y, failGateInfo.waiting || ctx.failedTasks.length ? "failed" : "pending", { curve: "v", noBreaker: true }));

  // 逆向退回 / 重试回路（平时低透明虚线，真实发生时高亮）
  const hist = (ctx.res && ctx.res.history) || {};
  const hasSpecRev = (hist.snapshot && hist.snapshot.length > 1) || (hist.spec && hist.spec.length > 1);
  const hasReturnSpec = ctx.visibleEvents.some((e) => e.action === "spec_reaudited" || String(e.detail || "").includes("return_to=spec"));
  const hasPlanRev = (ctx.p.plan_version || 1) > 1 || ctx.visibleEvents.some((e) => ["plan_returned", "plan_edited"].includes(e.action));
  const hasRetry = ctx.visibleEvents.some((e) => e.action === "task_retried");
  const hasDlvReject = ctx.visibleEvents.some((e) => e.action === "delivery_rejected") || (ctx.dlv && ctx.dlv.status === "rejected");

  // 1. 需求修订升版：设计规格 → 需求快照
  parts.push(panEdge(N.spec.x + 56, N.spec.y + N.spec.h, N.snapshot.x + 98, N.snapshot.y + N.snapshot.h, hasSpecRev ? "back-hot" : "back", {
    back: true, label: "需求修订升版",
    path: `M ${N.spec.x + 56} ${N.spec.y + N.spec.h} C ${N.spec.x + 56} 220, ${N.snapshot.x + 98} 220, ${N.snapshot.x + 98} ${N.snapshot.y + N.snapshot.h}`,
    mx: (N.spec.x + N.snapshot.x) / 2 + 78, my: 215,
  }));
  // 2. 退回规格：计划审批 → 设计规格
  parts.push(panEdge(N.planGate.x + N.planGate.w / 2, N.planGate.y, N.spec.x + 108, N.spec.y + N.spec.h, hasReturnSpec ? "back-hot" : "back", {
    back: true, label: "退回规格",
    path: `M ${N.planGate.x + N.planGate.w / 2} ${N.planGate.y} C ${N.planGate.x + N.planGate.w / 2} 338, ${N.spec.x + 108} 338, ${N.spec.x + 108} ${N.spec.y + N.spec.h}`,
    mx: 1000, my: 326,
  }));
  // 3. 退回计划 / 图编辑升版：依赖编排 → 任务计划
  parts.push(panEdge(N.graph.x + 102, N.graph.y + N.graph.h, N.plan.x + 84, N.plan.y + N.plan.h, hasPlanRev ? "back-hot" : "back", {
    back: true, label: "退回计划 / 图编辑升版",
    path: `M ${N.graph.x + 102} ${N.graph.y + N.graph.h} C ${N.graph.x + 102} 546, ${N.plan.x + 84} 546, ${N.plan.x + 84} ${N.plan.y + N.plan.h}`,
    mx: (N.graph.x + N.plan.x) / 2 + 94, my: 542,
  }));
  parts.push(panEdge(N.planGate.x + 42, N.planGate.y + N.planGate.h - 18, N.plan.x + 116, N.plan.y + N.plan.h,
    hasPlanRev ? "back-hot" : "back", {back: true, label: "退回计划", curve: "arc", bend: 90}));
  // 4. 失败重试：任务失败接管 → 执行
  parts.push(panEdge(N.failGate.x + N.failGate.w, N.failGate.y + 50, N.execution.x + N.execution.w - 14, N.execution.y + N.execution.h, hasRetry ? "back-hot" : "back", {
    back: true, label: "失败重试",
    path: `M ${N.failGate.x + N.failGate.w} ${N.failGate.y + 50} C ${N.failGate.x + N.failGate.w + 36} ${N.failGate.y + 50}, ${N.execution.x + N.execution.w + 20} 500, ${N.execution.x + N.execution.w - 14} ${N.execution.y + N.execution.h}`,
    mx: N.failGate.x + N.failGate.w + 36, my: 538,
  }));
  // 5. 交付退回：交付确认 → 执行
  parts.push(panEdge(N.dlvGate.x + 104, N.dlvGate.y + N.dlvGate.h, N.execution.x + 140, N.execution.y + N.execution.h, hasDlvReject ? "back-hot" : "back", {
    back: true, label: "交付退回",
    path: `M ${N.dlvGate.x + 104} ${N.dlvGate.y + N.dlvGate.h} C ${N.dlvGate.x + 104} 634, 960 634, ${N.execution.x + 140} ${N.execution.y + N.execution.h}`,
    mx: 1050, my: 628,
  }));

  // 绘制节点
  const total = ctx.p.total ?? ctx.allTasks.length ?? 0;
  const done = ctx.p.done ?? ctx.allTasks.filter((t) => t.status === "done").length;
  const graphSub = st.graph.state === "done"
    ? `${graphEdges().length}边 · ${graphLayers().length}层 · 测${ctx.testTasks.length}${ctx.reviewTasks.length ? ` · 审${ctx.reviewTasks.length}` : ""}`
    : st.graph.meta;
  parts.push(panNode({ ...N.e1, shape: "capsule", state: e1State, title: "入口 1 · 一句话需求", sub: ctx.entry1Active ? "已触发" : "需求文本", jump: "discussion", nodeId: "entry-1" }));
  parts.push(panNode({ ...N.discussion, shape: "role", state: st.discussion.state, accent: "#2563EB", title: "① 六角色讨论", sub: f.discussion.compactSub, sub2: f.discussion.compactSub2, model: ctx.modelFor("discussion"), drill: "discussion", openStage: "discussion", nodeId: "stage-discussion" }));
  parts.push(panNode({ ...N.snapshot, shape: "doc", state: st.snapshot.state, title: "② 需求快照", sub: f.snapshot.compactSub, sub2: f.snapshot.compactSub2, drill: "snapshot", openStage: "snapshot", nodeId: "stage-snapshot" }));
  parts.push(panNode({ ...N.draft, shape: "role", state: st.draft.state, accent: "#7C3AED", title: "③ A/B 方案草案", sub: f.draft.compactSub, sub2: f.draft.compactSub2, model: ctx.modelFor("draft"), drill: "draft", openStage: "draft", nodeId: "stage-draft" }));
  parts.push(panNode({ ...N.review, shape: "doc", state: st.review.state, title: "④ 评审整合 & PRD", sub: f.review.compactSub, sub2: f.review.compactSub2, drill: "review", openStage: "review", nodeId: "stage-review" }));
  parts.push(panNode({ ...N.spec, shape: "doc", state: st.spec.state, title: "⑤ 设计规格", sub: f.spec.compactSub, sub2: f.spec.compactSub2, drill: "spec", openStage: "spec", nodeId: "stage-spec" }));
  parts.push(panNode({ ...N.specGate, shape: "diamond", state: specGateState, title: "硬门 1 · 规格确认", sub: specGateSub, sub2: specGateSub2, nodeId: "gate-spec", inspect: ["substep", "spec-gate"] }));

  parts.push(panNode({ ...N.e2, shape: "capsule", state: e2State, title: "入口 2 · 导入规格", sub: ctx.entry2Active ? "已导入" : "spec.json", jump: "plan", nodeId: "entry-2" }));
  parts.push(panNode({ ...N.hashGate, shape: "hex", state: hashState, title: "SHA-256 哈希门禁", sub: hashMeta.sub, nodeId: "gate-sha256", inspect: ["substep", "plan-hash"] }));

  parts.push(panNode({ ...N.plan, shape: "role", state: st.plan.state, accent: "#0284C7", title: "⑥ 任务计划", sub: st.plan.meta, sub2: total ? `共 ${total} 项任务` : "", model: ctx.modelFor("plan"), drill: "plan", openStage: "plan", nodeId: "stage-plan" }));
  parts.push(panNode({ ...N.graph, shape: "hex", state: st.graph.state, title: "⑦ 依赖编排", sub: graphSub, drill: "graph", openStage: "graph", nodeId: "stage-graph" }));
  parts.push(panNode({ ...N.planGate, shape: "diamond", ...planGate, nodeId: "gate-plan" }));
  parts.push(panNode({ ...N.execution, shape: "role", state: st.execution.state, accent: "#4F46E5", title: "⑧ 执行", sub: total ? `${done}/${total} 完成` : st.execution.meta, model: ctx.modelFor("execution"), drill: "execution", openStage: "execution", nodeId: "stage-execution" }));
  parts.push(panNode({ ...N.failGate, shape: "diamond", state: failGateState, title: failGateInfo.title, sub: failGateInfo.sub, jump: "execution", nodeId: "gate-fail" }));
  parts.push(panNode({ ...N.delivery, shape: "doc", state: st.delivery.state, title: "⑨ 交付确认", sub: st.delivery.meta, drill: "delivery", openStage: "delivery", nodeId: "stage-delivery" }));
  parts.push(panNode({ ...N.dlvGate, shape: "diamond", state: dlvGateState, title: "硬门 3 · 交付确认", sub: dlvGateSub, jump: "delivery", nodeId: "gate-delivery" }));
  parts.push(panNode({ ...N.archive, shape: "capsule", state: doneArchState, title: "完成归档", sub: doneArchState === "done" ? "completed" : "终态", jump: "delivery", nodeId: "terminal-archive" }));

  return { width: w, height: h, svg: parts.join("") };
}

function buildExpandedOverview(ctx) {
  const keys = ["discussion", "snapshot", "draft", "review", "spec", "plan", "graph", "execution", "delivery"];
  const subs = Object.fromEntries(keys.map((k) => [k, buildSubgraph(k, ctx, {showGraphGate: false})]));
  const headH = 38;
  const pad = 16;
  const gap = 28;
  const rows = [
    ["discussion", "snapshot"],
    ["draft", "review", "spec"],
    ["plan", "graph"],
    ["execution", "delivery"],
  ];
  const parts = [];
  const boxes = {};
  let curY = 20;
  let maxW = 1000;
  const hashMeta = panHashGateMeta(ctx);

  rows.forEach((rowKeys, rIdx) => {
    if (rIdx === 2) {
      // 桥接分隔：SHA-256 哈希门禁
      parts.push(panNode({
        x: 340, y: curY, w: 260, h: 52, shape: "hex", state: hashMeta.state,
        title: "SHA-256 哈希门禁", sub: hashMeta.sub,
        nodeId: "exp-sha256", inspect: ["substep", "plan-hash"],
      }));
      curY += 78;
    }
    if (rIdx === 3) curY += 112;
    let curX = 20;
    let rowMaxH = 0;
    rowKeys.forEach((k, cIdx) => {
      const sub = subs[k];
      const bw = sub.width + pad;
      const bh = sub.height + headH + pad;
      boxes[k] = { x: curX, y: curY, w: bw, h: bh };
      if (cIdx > 0) {
        const prev = boxes[rowKeys[cIdx - 1]];
        parts.push(panEdge(prev.x + prev.w, prev.y + 42, curX, curY + 42, panEdgeState(ctx.stages[rowKeys[cIdx - 1]].state, ctx.stages[k].state)));
      }
      const stText = PAN_STATE_TEXT[sub.state] || sub.state;
      const factSummary = ctx.facts?.[k]?.compactSub || ctx.stages[k]?.meta || "";
      const headMeta = [stText, factSummary, sub.modelName].filter(Boolean).join(" · ");
      parts.push(`<g class="pan-group pan-state-${esc(sub.state)}" data-group="${esc(k)}" data-node-id="stage-${esc(k)}" data-state="${esc(sub.state)}" transform="translate(${curX},${curY})">`
        + `<rect class="pan-group-box" x="0" y="0" width="${bw}" height="${bh}" rx="14"/>`
        + `<g class="pan-group-head" data-drill="${esc(k)}">`
        + `<text class="pan-group-title" x="16" y="25">${esc(sub.title)}</text>`
        + `<text class="pan-group-meta" x="${bw - 64}" y="24" text-anchor="end">${esc(panFitText(headMeta, Math.max(140, bw - 250), 11))}</text>`
        + `</g>`
        + `<g class="pan-node-action" data-open-stage="${esc(k)}" transform="translate(${bw - 52},10)"><rect width="38" height="18" rx="4"/><text x="19" y="13" text-anchor="middle">详情↗</text></g>`
        + `<g transform="translate(${pad / 2},${headH})">${sub.svg}</g>`
        + `</g>`);
      curX += bw + gap;
      rowMaxH = Math.max(rowMaxH, bh);
    });
    maxW = Math.max(maxW, curX);
    curY += rowMaxH + gap;
  });

  // 跨行主连接线：snapshot → draft, spec → SHA-256 → plan, graph → execution
  if (boxes.snapshot && boxes.draft) {
    parts.push(panEdge(boxes.snapshot.x + 80, boxes.snapshot.y + boxes.snapshot.h, boxes.draft.x + 80, boxes.draft.y, panEdgeState(ctx.stages.snapshot.state, ctx.stages.draft.state), { curve: "v" }));
  }
  if (boxes.spec && boxes.plan) {
    const hashState = hashMeta.state;
    const bridgeY = boxes.plan.y - 78;
    parts.push(panEdge(boxes.spec.x + 80, boxes.spec.y + boxes.spec.h, 470, bridgeY, panEdgeState(ctx.stages.spec.state, hashState), { curve: "v" }));
    parts.push(panEdge(470, bridgeY + 52, boxes.plan.x + 120, boxes.plan.y, panEdgeState(hashState, ctx.stages.plan.state), { curve: "v" }));
  }
  if (boxes.graph && boxes.execution) {
    const gate = executionGate(ctx);
    const x = boxes.graph.x + 30;
    const y = boxes.execution.y - 105;
    parts.push(panEdge(x + 91, boxes.graph.y + boxes.graph.h, x + 91, y,
      panEdgeState(ctx.stages.graph.state, gate.state), {curve: "v"}));
    parts.push(panEdge(x + 91, y + 82, boxes.execution.x + 115, boxes.execution.y,
      panEdgeState(gate.state, ctx.stages.execution.state), {curve: "v"}));
    parts.push(panNode({x, y, w: 192, h: 92, shape: "diamond", ...gate, nodeId: "gate-plan"}));
    const events = ctx.visibleEvents;
    const revised = (ctx.p.plan_version || 1) > 1;
    parts.push(panEdge(x, y + 46, boxes.plan.x + 260, boxes.plan.y + boxes.plan.h,
      revised ? "back-hot" : "back", {back: true, label: "退回计划", curve: "arc", bend: 12}));
    parts.push(panEdge(boxes.graph.x + 24, boxes.graph.y + boxes.graph.h, boxes.plan.x + 420, boxes.plan.y + boxes.plan.h,
      revised ? "back-hot" : "back", {back: true, label: "图编辑升版", curve: "arc", bend: 55}));
    const returned = events.some(e => e.action === "spec_reaudited" || String(e.detail).includes("return_to=spec"));
    parts.push(panEdge(x + 192, y + 46, boxes.spec.x + boxes.spec.w / 2, boxes.spec.y + boxes.spec.h,
      returned ? "back-hot" : "back", {back: true, label: "退回规格", curve: "v"}));
  }

  const focusKey = panFocusStage(ctx);
  return { width: maxW, height: curY + 12, svg: parts.join(""), focusKey, focusBox: boxes[focusKey] || null };
}

function panLegendHtml() {
  return `<div class="pan-legend" aria-label="图例">
    <div class="pan-legend-row">
      <span class="pan-legend-title">功能形状：</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="1" y="1" width="22" height="12" rx="6" fill="#F0F6FF" stroke="#93C5FD" stroke-width="1.5"/></svg>胶囊（入口/终点）</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="1" y="1" width="22" height="12" rx="3" fill="#F0F6FF" stroke="#93C5FD" stroke-width="1.5"/><rect x="2" y="2" width="20" height="2.5" rx="1" fill="#2563EB"/></svg>圆角矩形（AI角色/推理）</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><path d="M2,1 H18 L23,6 V13 H2 Z" fill="#F0F6FF" stroke="#93C5FD" stroke-width="1.5"/><path d="M18,1 V6 H23 Z" fill="#DBEAFE" stroke="#93C5FD" stroke-width="1"/></svg>折角文档（产物/文档）</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><polygon points="5,1 19,1 23,7 19,13 5,13 1,7" fill="#F0F6FF" stroke="#93C5FD" stroke-width="1.5"/></svg>六边形（校验/命令）</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><polygon points="12,1 23,7 12,13 1,7" fill="#FEF3C7" stroke="#D97706" stroke-width="1.5"/></svg>菱形（人工门）</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="1" y="1" width="22" height="12" rx="3" fill="none" stroke="#93C5FD" stroke-width="1.4" stroke-dasharray="3 2"/></svg>虚框（阶段分组）</span>
    </div>
    <div class="pan-legend-row">
      <span class="pan-legend-title">状态与连线：</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="2" y="2" width="20" height="10" rx="3" fill="#F0F6FF" stroke="#93C5FD" stroke-width="1.5"/></svg>待完成</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="2" y="2" width="20" height="10" rx="3" fill="#DBEAFE" stroke="#2563EB" stroke-width="2" stroke-dasharray="4 3"/></svg>运行中（流动虚线）</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="2" y="2" width="20" height="10" rx="3" fill="#FEF3C7" stroke="#D97706" stroke-width="2" stroke-dasharray="4 3"/></svg>等待人工</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="2" y="2" width="20" height="10" rx="3" fill="#ECFDF5" stroke="#10B981" stroke-width="1.8"/></svg>已完成</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="2" y="2" width="20" height="10" rx="3" fill="#FEF2F2" stroke="#EF4444" stroke-width="2.2"/></svg>阻断/失败</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><rect x="2" y="2" width="20" height="10" rx="3" fill="#F3F4F6" stroke="#9CA3AF" stroke-width="1.2" stroke-dasharray="2 2"/></svg>跳过</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><line x1="1" y1="7" x2="23" y2="7" stroke="#2563EB" stroke-width="2.2" stroke-dasharray="5 3"/></svg>流动连线</span>
      <span class="pan-legend-item"><svg class="pan-legend-svg" viewBox="0 0 24 14"><line x1="1" y1="7" x2="23" y2="7" stroke="#94A3B8" stroke-width="1.5" stroke-dasharray="3 3"/></svg>退回/重试回路</span>
    </div>
  </div>`;
}

function panorama() {
  const ctx = panContext();
  const isDrill = S.overviewMode.startsWith("drill:");
  const drillKey = isDrill ? S.overviewMode.slice(6) : "";
  let content;
  if (isDrill && STAGE_INDEX[drillKey] != null) {
    content = buildSubgraph(drillKey, ctx);
  } else if (S.overviewMode === "expanded") {
    content = buildExpandedOverview(ctx);
  } else {
    content = buildCompactOverview(ctx);
  }

  const hostW = Math.max(600, ($("#view-process")?.clientWidth || 1040) - 36);
  const fitScale = Math.min(1, Math.max(0.45, hostW / content.width));
  const scale = S.panZoom === "fit" ? fitScale : Number(S.panZoom || 1);
  const pct = Math.round(scale * 100);

  const leftToolbar = isDrill
    ? `<div class="pan-breadcrumb">
        <button class="tool" data-pan-mode="compact" id="btnPanBack">← 返回全景</button>
        <span class="sep">›</span>
        <span>全景流程图</span><span class="sep">›</span>
        <strong>${esc(PAN_STAGE_LABELS[drillKey] || drillKey)}</strong>
        <button class="btn primary small" data-open-stage="${esc(drillKey)}" id="btnPanStageDetail">查看阶段详情</button>
        ${["plan", "graph"].includes(drillKey) ? arrangementButtons() : ""}
      </div>`
    : `<div class="pan-mode-group" role="tablist" aria-label="全景模式">
        <button class="pan-mode-btn${S.overviewMode === "compact" ? " on" : ""}" data-pan-mode="compact" role="tab">精简总览</button>
        <button class="pan-mode-btn${S.overviewMode === "expanded" ? " on" : ""}" data-pan-mode="expanded" role="tab">全部展开</button>
      </div>`;

  const svgW = Math.round(content.width * scale);
  const svgH = Math.round(content.height * scale);
  const ox = S.panOffset.x || 0;
  const oy = S.panOffset.y || 0;
  const fb = content.focusBox;
  const focusAttrs = fb
    ? ` data-focus-stage="${esc(content.focusKey || "")}" data-focus-x="${Math.round(fb.x)}" data-focus-y="${Math.round(fb.y)}" data-focus-w="${Math.round(fb.w)}" data-focus-h="${Math.round(fb.h)}" data-scale="${scale}"`
    : "";

  const guideCopy = isDrill
    ? `<span class="pan-guide-flow"><strong>${esc(PAN_STAGE_LABELS[drillKey] || drillKey)}</strong>：输入 → 角色/校验处理 → 产物/门禁</span>
       <span class="pan-guide-tip">点击任意节点在右侧检查器查看完整详情</span>`
    : `<span class="pan-guide-flow"><strong>需求产出阶段（1–5）</strong> → <strong>硬门 1 规格确认</strong> → <strong>编排交付阶段（6–9）</strong></span>
       <span class="pan-guide-tip">点击节点查看详情 · 点击阶段下钻内部子图 · 点卡片「详情↗」进阶段页</span>`;
  const guideBar = `<div class="pan-guide-bar" aria-label="流程引导与状态图例">
      <div class="pan-guide-left">${guideCopy}</div>
      <div class="pan-guide-states" aria-label="状态速览">
        <span class="pan-state-pill is-done"><i></i>已完成</span>
        <span class="pan-state-pill is-running"><i></i>进行中</span>
        <span class="pan-state-pill is-waiting"><i></i>待人工门</span>
        <span class="pan-state-pill is-pending"><i></i>未开始</span>
        <span class="pan-state-pill is-failed"><i></i>阻断/失败</span>
      </div>
    </div>`;

  return `<div class="pan-shell" data-overview-mode="${esc(S.overviewMode)}">
    <div class="pan-toolbar">
      ${leftToolbar}
      ${isPaused() ? `<span class="paused-badge">${PAUSED_TEXT}</span>` : ""}
      <div class="pan-zoom-group">
        <button class="tool" data-pan-zoom="out" title="缩小">−</button>
        <button class="tool" data-pan-zoom="fit" title="重置自适应">${pct}%</button>
        <button class="tool" data-pan-zoom="in" title="放大">+</button>
      </div>
    </div>
    ${guideBar}
    <div class="pan-canvas" id="panCanvas"${focusAttrs}>
      <div class="pan-stage" id="panStage" style="transform:translate(${ox}px,${oy}px)">
        <svg class="pan-flow" width="${svgW}" height="${svgH}" viewBox="0 0 ${content.width} ${content.height}" aria-label="全景流程图">
          ${panDefs()}
          ${content.svg}
        </svg>
      </div>
    </div>
    ${panLegendHtml()}
  </div>`;
}

let panDragCleanup = null;
function capturePanScroll(host) {
  const prevCanvas = host?.querySelector?.("#panCanvas");
  const prevShell = host?.querySelector?.(".pan-shell");
  const prevMode = prevShell?.dataset?.overviewMode || "";
  if (prevCanvas && prevMode && prevMode === S.overviewMode) {
    S.panScroll = {
      mode: prevMode,
      left: Number(prevCanvas.scrollLeft || 0),
      top: Number(prevCanvas.scrollTop || 0),
      focusStage: prevCanvas.dataset?.focusStage || "",
    };
  } else if (prevMode && prevMode !== S.overviewMode) {
    S.panScroll = null;
  }
}

function bindPanorama(host) {
  if (panDragCleanup) { panDragCleanup(); panDragCleanup = null; }
  host.querySelectorAll("[data-pan-mode]").forEach((btn) => {
    btn.onclick = () => {
      S.overviewMode = btn.dataset.panMode;
      S.panZoom = "fit";
      S.panOffset = { x: 0, y: 0 };
      S.panAutoFocus = btn.dataset.panMode === "expanded";
      S.panScroll = null;
      render(true);
    };
  });
  host.querySelectorAll("[data-pan-zoom]").forEach((btn) => {
    btn.onclick = () => {
      const act = btn.dataset.panZoom;
      if (act === "fit") {
        S.panZoom = "fit";
        S.panOffset = { x: 0, y: 0 };
      } else {
        const svg = host.querySelector(".pan-flow");
        const cur = S.panZoom === "fit"
          ? (svg ? (Number(svg.getAttribute("width")) / (svg.viewBox.baseVal.width || 1000)) : 1)
          : Number(S.panZoom || 1);
        S.panZoom = Math.min(2.2, Math.max(0.35, Number((cur + (act === "in" ? 0.15 : -0.15)).toFixed(2))));
      }
      render(true);
    };
  });
  host.querySelectorAll("[data-open-stage]").forEach((el) => {
    el.onclick = (ev) => {
      ev.stopPropagation();
      selectStage(el.dataset.openStage);
    };
  });
  host.querySelectorAll("[data-drill]").forEach((el) => {
    el.onclick = (ev) => {
      if (ev.target.closest("[data-open-stage]")) return;
      ev.stopPropagation();
      S.overviewMode = `drill:${el.dataset.drill}`;
      S.selected = {type: "stage", id: el.dataset.drill};
      S.panZoom = "fit";
      S.panOffset = { x: 0, y: 0 };
      S.panAutoFocus = false;
      S.panScroll = null;
      render(true);
    };
    el.onkeydown = (ev) => {
      if (["Enter", " "].includes(ev.key)) { ev.preventDefault(); el.dispatchEvent(new MouseEvent("click", {bubbles: true})); }
    };
  });
  host.querySelectorAll("[data-jump]").forEach((el) => {
    el.onclick = (ev) => {
      ev.stopPropagation();
      selectStage(el.dataset.jump);
    };
    el.onkeydown = (ev) => {
      if (["Enter", " "].includes(ev.key)) { ev.preventDefault(); el.dispatchEvent(new MouseEvent("click", {bubbles: true})); }
    };
  });
  host.querySelectorAll("[data-pan-task]").forEach((el) => {
    el.onclick = (ev) => {
      ev.stopPropagation();
      selectTask(el.dataset.panTask);
    };
  });
  // 鼠标按住空白处拖拽平移
  const canvas = host.querySelector("#panCanvas");
  const stage = host.querySelector("#panStage");
  if (canvas) {
    const curFocus = canvas.dataset?.focusStage || "";
    const sameModeScroll = S.panScroll && S.panScroll.mode === S.overviewMode ? S.panScroll : null;
    const focusChanged = Boolean(
      S.overviewMode === "expanded"
      && curFocus
      && sameModeScroll
      && sameModeScroll.focusStage
      && sameModeScroll.focusStage !== curFocus
    );
    const shouldAutoFocus = Boolean(
      S.overviewMode === "expanded"
      && canvas.dataset?.focusX != null
      && (S.panAutoFocus || focusChanged)
    );
    if (shouldAutoFocus) {
      S.panAutoFocus = false;
      const fx = Number(canvas.dataset.focusX || 0);
      const fy = Number(canvas.dataset.focusY || 0);
      const fw = Number(canvas.dataset.focusW || 0);
      const fh = Number(canvas.dataset.focusH || 0);
      const sc = Number(canvas.dataset.scale || 1);
      const applyFocusScroll = () => {
        const targetLeft = Math.max(0, Math.round((fx + fw / 2) * sc - (canvas.clientWidth || 800) / 2));
        const targetTop = Math.max(0, Math.round((fy + fh / 2) * sc - (canvas.clientHeight || 500) / 2));
        canvas.scrollLeft = targetLeft;
        canvas.scrollTop = targetTop;
        S.panScroll = { mode: S.overviewMode, left: targetLeft, top: targetTop, focusStage: curFocus };
      };
      applyFocusScroll();
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(applyFocusScroll);
    } else if (sameModeScroll) {
      const savedLeft = sameModeScroll.left;
      const savedTop = sameModeScroll.top;
      const restoreScroll = () => {
        if (host.querySelector("#panCanvas") !== canvas) return;
        canvas.scrollLeft = savedLeft;
        canvas.scrollTop = savedTop;
      };
      restoreScroll();
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(restoreScroll);
      S.panScroll = { mode: S.overviewMode, left: savedLeft, top: savedTop, focusStage: curFocus };
    }
  }
  if (canvas && stage) {
    let dragging = false, sx = 0, sy = 0, ox = 0, oy = 0;
    canvas.addEventListener("mousedown", (ev) => {
      if (ev.button !== 0 || ev.target.closest(".pan-node, .pan-group-head, .pan-node-action, button")) return;
      dragging = true;
      sx = ev.clientX;
      sy = ev.clientY;
      ox = S.panOffset.x || 0;
      oy = S.panOffset.y || 0;
      canvas.classList.add("is-panning");
    });
    const onMove = (ev) => {
      if (!dragging) return;
      S.panOffset = { x: ox + (ev.clientX - sx), y: oy + (ev.clientY - sy) };
      stage.style.transform = `translate(${S.panOffset.x}px,${S.panOffset.y}px)`;
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      canvas.classList.remove("is-panning");
    };
    window.addEventListener("mousemove", onMove, { passive: true });
    window.addEventListener("mouseup", onUp, { passive: true });
    panDragCleanup = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }
}
function portOf(module,fallback){try{return new URL(S.health[module].upstream).port||fallback;}catch{return fallback;}}
function arrangementButtons() {
  if (!viewState().plan_id) return "";
  return '<button class="btn ghost small" data-export-arrangement="json">导出编排 JSON</button>' +
    '<button class="btn ghost small" data-export-arrangement="md">导出编排 Markdown</button>';
}

function arrangementSnapshot() {
  const p = viewState();
  const spec = p.spec;
  return {
    plan_id: p.plan_id, plan_version: p.plan_version,
    spec_ref: p.spec_ref || (spec?.spec_id ? {spec_id: spec.spec_id, version: spec.version, hash: spec.hash} : null),
    layers: layers(),
    tasks: tasks().map(t => ({
      task_id: t.task_id, name: t.name, kind: t.kind || "code",
      depends_on: t.depends_on || [], write_paths: t.write_paths || [],
      acceptance_items: t.acceptance_items || [], estimate_days: t.estimate_days ?? null,
      design_refs: t.design_refs || [], requirement_refs: t.requirement_refs || []
    })),
    edges: edges(), plan_review: p.plan_review ?? null, exported_at: new Date().toISOString(),
    ...(S.mode === "replay" && S.replay ? {replay_seq: S.replay.seq} : {})
  };
}

function arrangementMarkdown(data) {
  const cell = value => String(value ?? "—").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll("|", "&#124;").replace(/\r?\n/g, " ");
  const lines = [
    `# 任务编排 ${cell(data.plan_id)} v${cell(data.plan_version)}`, "",
    `- 导出时间：${data.exported_at}`,
    `- 规格引用：${data.spec_ref ? [data.spec_ref.spec_id, "v" + data.spec_ref.version, data.spec_ref.hash].map(cell).join(" · ") : "—"}`
  ];
  if (data.replay_seq != null) lines.push(`- 回放序号：${data.replay_seq}`);
  lines.push("", "## 分层执行顺序", "");
  data.layers.forEach((layer, index) => lines.push(`- 第 ${index + 1} 层：${layer.map(cell).join("、")}`));
  lines.push("", "## 任务清单", "", "| ID | 任务 | 类型 | 前置任务 | 写入路径 | 预计天数 | 设计引用 | 需求引用 |",
    "| --- | --- | --- | --- | --- | --- | --- | --- |");
  data.tasks.forEach(t => lines.push("| " + [t.task_id, t.name, t.kind, t.depends_on.join("、"),
    t.write_paths.join("、"), t.estimate_days, t.design_refs.join("、"), t.requirement_refs.join("、")].map(cell).join(" | ") + " |"));
  lines.push("", "## 依赖关系", "");
  if (!data.edges.length) lines.push("无依赖边。");
  data.edges.forEach(e => lines.push(`- ${cell(e.from)} → ${cell(e.to)}（${cell(e.type)}）${e.reason ? " · " + cell(e.reason) : ""}`));
  lines.push("", "## 验收项", "");
  for (const t of data.tasks) {
    lines.push(`### ${cell(t.task_id)} ${cell(t.name)}`, "");
    if (!t.acceptance_items.length) lines.push("未填写。");
    t.acceptance_items.forEach(item => lines.push("- " + cell(item)));
    lines.push("");
  }
  lines.push("## 计划评审", "");
  const issues = data.plan_review?.issues;
  if (!issues?.length) lines.push(data.plan_review ? "无问题。" : "未提供。");
  issues?.forEach(i => lines.push(`- ${cell(i.code)} · ${cell(i.severity)} · ${cell(i.task_id)} · ${cell(i.message)}`));
  return lines.join("\n") + "\n";
}

function exportArrangement(format) {
  const data = arrangementSnapshot();
  if (!data.plan_id) return;
  const json = format === "json";
  const blob = new Blob([json ? JSON.stringify(data, null, 2) : arrangementMarkdown(data)],
    {type: json ? "application/json" : "text/markdown;charset=utf-8"});
  const href = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = href;
  const replay = data.replay_seq != null ? `-seq${data.replay_seq}` : "";
  link.download = `${data.plan_id}-v${data.plan_version}${replay}.${format}`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

async function refreshProjects() {
  try {
    const data = await getJson("/api/projects");
    if (data && Array.isArray(data.projects)) {
      S.projects = data.projects;
      if (data.active_project_id) S.activeProjectId = data.active_project_id;
      if (data.active_epoch != null) S.activeEpoch = data.active_epoch;
      const cur = activeProject();
      if (cur && cur.lifecycle) S.projectLifecycle = cur.lifecycle;
    }
  } catch { /* 兼容未开启工程管理的旧测试桩 */ }
}

async function refreshReqRuns() {
  try {
    const data = await getJson("/api/runs");
    if (data && Array.isArray(data.runs)) {
      S.reqRuns = data.runs;
    }
  } catch { /* 需求服务离线时忽略 */ }
}

async function applyProjectSnapshot(payload, { toastMsg = "", keepUrl = false } = {}) {
  const { project, progress } = payload || {};
  const hasReqRollback = Boolean(payload?.req_rollback || payload?.scope === "requirements");
  const orchResetToReq = hasReqRollback && !isOrchestratorStarted(progress);
  if (payload && payload.active_project_id) S.activeProjectId = payload.active_project_id;
  if (payload && payload.active_epoch != null) S.activeEpoch = payload.active_epoch;
  if (project && project.lifecycle) S.projectLifecycle = project.lifecycle;
  else if (progress && progress.lifecycle) S.projectLifecycle = progress.lifecycle;
  workspaceGeneration++;
  jobLoading = false;
  exitReplay();
  const reqRunId = payload?.req_rollback?.run_id || project?.req_run_id || "";
  const reqJobId = hasReqRollback ? "" : (project?.req_job_id || "");
  if (!keepUrl && typeof location !== "undefined" && typeof history !== "undefined" && typeof history.replaceState === "function") {
    const url = new URL(location.href);
    for (const key of ["job", "job_id", "run", "run_id"]) url.searchParams.delete(key);
    const runExists = reqRunId && (hasReqRollback || (S.reqRuns || []).some((r) => (r.id || r.run_id) === reqRunId));
    if (reqJobId) url.searchParams.set("job", reqJobId);
    else if (runExists) url.searchParams.set("run", reqRunId);
    url.hash = "";
    history.replaceState(null, "", url);
    if (reqJobId || runExists) saveRunContext("idea");
    else clearRunContext({ clearUrl: false, clearJob: true, clearRun: true });
  }
  Object.assign(S, {
    progress: progress || createEmptyProgress(),
    jobId: reqJobId,
    job: null,
    jobResult: null,
    runDetail: payload?.req_rollback?.run || null,
    missingRunId: "",
    events: [],
    cursor: 0,
    cursorForReplay: 0,
    workspace: null,
    workspaceRoot: "",
    workspaceLoaded: false,
    lastDoneCount: 0,
    lastWorkspaceKey: "",
    beta: null,
    betaLoaded: false,
    betaLoading: false,
    verifyLogs: null,
    importing: null,
    records: null,
    recordsAt: 0,
    liveSpec: null,
    liveSpecKey: "",
    liveSpecLoading: "",
    runPreview: null,
    retryingTask: "",
    retryError: "",
    summary: null,
    summaryState: "",
    editing: null,
    statusFilter: "",
    onlyCritical: false,
    errors: {},
    handoffError: "",
    overviewMode: "compact",
    panOffset: { x: 0, y: 0 },
    panAutoFocus: false,
    panScroll: null,
  });
  handoffTrack = null;
  const fileModal = $("#fileModal");
  if (fileModal) fileModal.hidden = true;
  const p = S.progress || {};
  if (orchResetToReq) {
    selectStage(payload?.req_rollback?.run?.spec ? "spec" : "discussion");
  } else {
    selectStage(p.waiting_on?.gate_type === "plan_approval" ? "plan"
      : p.status === "created" ? "discussion" : p.phase || "plan");
  }
  await Promise.all([refreshProjects(), refreshReqRuns()]);
  if (!keepUrl && !reqJobId && reqRunId && !runIdFromUrl()
      && (hasReqRollback || (S.reqRuns || []).some((r) => (r.id || r.run_id) === reqRunId))
      && typeof location !== "undefined" && typeof history !== "undefined" && typeof history.replaceState === "function") {
    const url = new URL(location.href);
    url.searchParams.delete("job");
    url.searchParams.delete("job_id");
    url.searchParams.set("run", reqRunId);
    history.replaceState(null, "", url);
  }
  endWorkspaceTransition();
  await Promise.all([pollProgress({ allowDuringSwitch: true }), loadJob(true, { allowDuringSwitch: true })]);
  if (hasReqRollback && reqRunId && (!S.runDetail || S.runDetail.id !== reqRunId) && typeof getJson === "function") {
    try { S.runDetail = await getJson(`/api/run?id=${encodeURIComponent(reqRunId)}`); } catch {}
  }
  if (orchResetToReq) {
    selectStage(S.runDetail?.spec ? "spec" : "discussion");
  }
  render(true);
  if (toastMsg) toast(toastMsg, "ok");
}

async function syncProjectContext({ forceReload = false, silent = false } = {}) {
  if (projectContextSyncing) return;
  projectContextSyncing = true;
  try {
    await Promise.all([refreshProjects(), refreshReqRuns()]);
    if (forceReload) {
      const cur = activeProject();
      await applyProjectSnapshot(
        { project: cur, active_project_id: S.activeProjectId, active_epoch: S.activeEpoch, progress: S.progress },
        { toastMsg: silent ? "" : `已同步到工程「${cur?.name || S.activeProjectId}」` }
      );
    }
  } finally {
    projectContextSyncing = false;
  }
}

async function createIsolatedProject(name, idea = "") {
  switchingSave = true;
  beginWorkspaceTransition();
  try {
    const res = await postJson("/api/projects", { name: (name || "未命名工程").trim().slice(0, 160), idea: idea || "", switch: true });
    await applyProjectSnapshot(res, { toastMsg: `已新建并切换到隔离工程「${res.project?.name || name}」` });
    return res;
  } finally {
    endWorkspaceTransition();
    switchingSave = false;
  }
}

async function switchProject(projectId) {
  if (!projectId || projectId === S.activeProjectId) return;
  switchingSave = true;
  beginWorkspaceTransition();
  try {
    const res = await postJson(`/api/projects/${encodeURIComponent(projectId)}/switch`, {});
    await applyProjectSnapshot(res, { toastMsg: `已切换到工程「${res.project?.name || projectId}」` });
  } catch (error) {
    toast(`切换工程失败：${errorMessage(error)}`, "error");
    renderTopbar();
  } finally {
    endWorkspaceTransition();
    switchingSave = false;
  }
}

function rollbackConfirmMessage(checkpointId, cpName = "", cp = null) {
  const target = cp || (S.checkpoints || []).find((row) => row && row.checkpoint_id === checkpointId) || null;
  const label = cpName || target?.name || CHECKPOINT_STAGE_LABEL[target?.stage] || checkpointId;
  const isReqCp = checkpointScopeOf(target) === "requirements" || String(checkpointId || "").startsWith("rcp_");
  const orchStarted = isOrchestratorStarted(S.progress);
  if (isReqCp && orchStarted) {
    return `确认将已进入编排阶段的工程回退到需求阶段检查点「${label}」？\n\n系统会先自动创建一份“回退前保护点”（同时保存当前编排状态与需求状态），随后重置编排阶段状态并恢复该需求里程碑；回退完成后可点击「继续运行」从该需求断点继续执行。`;
  }
  if (isReqCp) {
    return `确认回退到需求阶段检查点「${label}」？\n\n系统会先自动创建一份“回退前保护点”防误操作；回退完成后保持暂停态供核对，点击「继续运行」即可从该需求断点继续执行。`;
  }
  return `确认回退当前工程到「${label}」？\n\n系统会自动先创建一份“回退前保护点”防误操作，回退完成后保持暂停态供检查。`;
}

function renderCheckpointPanelHtml(cps, activeCheckpointId = "", scopeFilter = "all") {
  const all = Array.isArray(cps) ? cps : [];
  const reqCount = all.filter((cp) => checkpointScopeOf(cp) === "requirements").length;
  const orchCount = all.filter((cp) => {
    const scope = checkpointScopeOf(cp);
    return scope === "orchestrator" || scope === "combined";
  }).length;
  const filterBar = `<div class="cp-filter-bar" role="tablist" aria-label="检查点阶段筛选">
    <button type="button" class="cp-filter-chip${scopeFilter === "all" ? " on" : ""}" data-cp-filter="all" role="tab" aria-selected="${scopeFilter === "all"}">全部 (${all.length})</button>
    <button type="button" class="cp-filter-chip${scopeFilter === "requirements" ? " on" : ""}" data-cp-filter="requirements" role="tab" aria-selected="${scopeFilter === "requirements"}">需求阶段 (${reqCount})</button>
    <button type="button" class="cp-filter-chip${scopeFilter === "orchestrator" ? " on" : ""}" data-cp-filter="orchestrator" role="tab" aria-selected="${scopeFilter === "orchestrator"}">编排阶段 (${orchCount})</button>
  </div>`;
  const filtered = filterCheckpointsByScope(all, scopeFilter);
  if (!all.length) {
    return filterBar + "<p class='muted'>当前工程还没有检查点。系统会在需求阶段里程碑、规格确认、计划待审和交付前自动打点，也可以在上方手动保存。</p>";
  }
  if (!filtered.length) {
    const emptyLabel = scopeFilter === "requirements" ? "需求阶段" : "编排阶段";
    return filterBar + `<p class='muted'>当前筛选（${emptyLabel}）下还没有检查点。</p>`;
  }
  const rowsHtml = filtered.map((cp) => {
    const scope = checkpointScopeOf(cp);
    const scopeLabel = CHECKPOINT_SCOPE_LABEL[scope] || scope;
    const kindLabel = CHECKPOINT_KIND_LABEL[cp.kind] || cp.kind || "存档";
    const stageLabel = CHECKPOINT_STAGE_LABEL[cp.stage] || cp.stage || "";
    const ts = String(cp.created_at || "").slice(0, 19).replace("T", " ");
    const isCurrent = cp.checkpoint_id === activeCheckpointId;
    const summaryText = checkpointSummaryText(cp);
    const boundRunId = cp.req_run_id || cp.run_id || "";
    const metaParts = [
      ts,
      stageLabel ? `阶段：${stageLabel}` : "",
      summaryText,
      boundRunId ? `绑定需求 ${boundRunId.slice(0, 16)}` : "",
    ].filter(Boolean);
    return `<div class="save-entry" data-cp-scope="${esc(scope)}" data-cp-id="${esc(cp.checkpoint_id)}">
      <div>
        <span class="cp-scope ${esc(scope)}">${esc(scopeLabel)}</span>
        <span class="cp-kind ${esc(cp.kind || "manual")}">${esc(kindLabel)}</span>
        <strong>${esc(cp.name || stageLabel)}</strong>
        ${isCurrent ? '<span class="pill done">最新点</span>' : ""}
        <p class="muted">${esc(metaParts.join(" · "))}</p>
      </div>
      <div class="save-entry-actions">
        <button class="btn" type="button" data-rollback-cp="${esc(cp.checkpoint_id)}" data-rollback-name="${esc(cp.name || stageLabel)}">回退到此</button>
      </div>
    </div>`;
  }).join("");
  return filterBar + rowsHtml;
}

async function rollbackToCheckpoint(projectId, checkpointId) {
  switchingSave = true;
  let res;
  try {
    res = await postJson(`/api/projects/${encodeURIComponent(projectId)}/rollback`, { checkpoint_id: checkpointId });
  } finally {
    switchingSave = false;
  }
  const isReqRollback = Boolean((res?.req_rollback || res?.scope === "requirements" || String(checkpointId || "").startsWith("rcp_")) && !isOrchestratorStarted(res?.progress));
  const cpTitle = res?.checkpoint?.name || CHECKPOINT_STAGE_LABEL[res?.checkpoint?.stage] || checkpointId;
  let toastMsg;
  if (isReqRollback) {
    toastMsg = res?.resumable
      ? `已回退到需求检查点「${cpTitle}」（已自动创建回退前保护点），可点击「继续运行」从该断点恢复执行`
      : `已回退到需求检查点「${cpTitle}」（已自动创建回退前保护点），已加载恢复后的规格产物`;
  } else {
    toastMsg = `已回退到检查点「${cpTitle}」（已自动创建回退前保护点，当前保持暂停）`;
  }
  await applyProjectSnapshot(res, { toastMsg });
  if (S.activeProjectId && typeof getJson === "function") {
    try {
      const cpData = await getJson(`/api/projects/${encodeURIComponent(S.activeProjectId)}/checkpoints`);
      S.checkpoints = Array.isArray(cpData?.checkpoints) ? [...cpData.checkpoints].reverse() : [];
      S.activeCheckpointId = cpData?.active_checkpoint_id || "";
    } catch { /* 检查点刷新失败不阻塞主流程 */ }
  }
  render(true);
  return res;
}

function saveStatus(meta) {
  if (meta.paused) return "已暂停";
  return {completed: "已完成", waiting_human: "等待人工", delivery_pending: "待确认交付",
    running: "运行中", queued: "排队中", blocked: "阻塞", error: "失败"}[meta.status] || meta.status;
}

async function loadSavedWorkspace(id) {
  switchingSave = true;
  workspaceGeneration++;
  jobLoading = false;
  let loaded;
  try {
    loaded = await postJson("/api/saves/load", {save_id: id});
    const {meta, progress} = loaded;
    const url = new URL(location.href);
    for (const key of ["job", "job_id", "run", "run_id"]) url.searchParams.delete(key);
    if (meta.req_run_id) url.searchParams.set("run", meta.req_run_id);
    else if (meta.req_job_id) url.searchParams.set("job", meta.req_job_id);
    url.hash = "";
    history.replaceState(null, "", url);
    exitReplay();
    Object.assign(S, {progress, jobId: meta.req_run_id ? "" : (meta.req_job_id || ""), job: meta.req_job ? {...meta.req_job, restored_snapshot: true} : null, jobResult: null, runDetail: null,
      events: [], cursor: 0, workspace: null, workspaceRoot: "", workspaceLoaded: false, lastDoneCount: 0,
      betaLoaded: false, beta: null, verifyLogs: null, importing: null,
      records: null, recordsAt: 0,
      summary: null, summaryState: "", editing: null, statusFilter: "", onlyCritical: false,
      errors: {}, handoffError: "", overviewMode: "compact", panOffset: {x: 0, y: 0}, panAutoFocus: false, panScroll: null});
    $("#fileModal").hidden = true;
    selectStage(progress.waiting_on?.gate_type === "plan_approval" ? "plan" :
      progress.status === "created" ? "discussion" : progress.phase || "plan");
  } finally {
    switchingSave = false;
  }
  if (loaded) {
    endWorkspaceTransition();
  await Promise.all([pollProgress({ allowDuringSwitch: true }), loadJob(true, { allowDuringSwitch: true })]);
    toast(loaded.progress.paused ? "已读档（当前已暂停，点击顶栏「继续运行」即可恢复执行）" : "已读档", "ok");
  }
}

function bindSaveControls() {
  const dialog = $("#savesDialog");
  const name = $("#saveRunName");
  const feedback = $("#savesFeedback");
  const list = $("#saveList");
  const projectList = $("#projectList");
  const summaryEl = $("#savesProjectSummary");
  const paneCheckpoints = $("#paneCheckpoints");
  const paneProjects = $("#paneProjects");
  const tabCheckpoints = $("#tabCheckpoints");
  const tabProjects = $("#tabProjects");
  const createForm = $("#createProjectForm");
  const newProjName = $("#newProjectName");
  const saveButton = $("#saveCurrentRun");
  let busy = false;
  let canSave = false;
  let activeTab = "checkpoints";

  const setFeedback = (text = "", tone = "") => {
    feedback.textContent = text;
    feedback.dataset.tone = tone;
  };

  const setTab = (tab) => {
    activeTab = tab;
    if (paneCheckpoints) paneCheckpoints.hidden = tab !== "checkpoints";
    if (paneProjects) paneProjects.hidden = tab !== "projects";
    if (tabCheckpoints) tabCheckpoints.classList.toggle("on", tab === "checkpoints");
    if (tabProjects) tabProjects.classList.toggle("on", tab === "projects");
  };

  const renderProjectsPane = () => {
    if (!projectList) return;
    const rows = Array.isArray(S.projects) ? S.projects : [];
    const activeRows = rows.filter((r) => !r.archived);
    const archivedRows = rows.filter((r) => r.archived);
    const renderRow = (row) => {
      const isActive = row.project_id === S.activeProjectId;
      const lc = PROJECT_LIFECYCLE_LABEL[row.lifecycle] || row.lifecycle || "空闲";
      return `<div class="project-entry ${isActive ? "is-active" : ""}">
        <div>
          <strong>${esc(row.name)}</strong> ${isActive ? '<span class="pill done">当前活跃</span>' : ""}
          <p class="muted">${esc(row.project_id)} · 状态：${esc(lc)}${row.idea ? " · " + esc(row.idea.slice(0, 42)) : ""}</p>
        </div>
        <div class="project-entry-actions">
          ${isActive ? "" : `<button class="btn primary small" type="button" data-switch-project="${esc(row.project_id)}" ${row.archived ? "disabled" : ""}>切换</button>`}
          <button class="btn ghost small" type="button" data-rename-project="${esc(row.project_id)}">重命名</button>
          ${isActive ? "" : `<button class="btn ghost small" type="button" data-archive-project="${esc(row.project_id)}" data-archived="${row.archived ? "1" : "0"}">${row.archived ? "取消归档" : "归档"}</button>`}
        </div>
      </div>`;
    };
    projectList.innerHTML = [
      '<div class="project-group-title">进行中 / 可切换工程</div>',
      activeRows.length ? activeRows.map(renderRow).join("") : "<p class='muted'>暂无工程。</p>",
      archivedRows.length ? '<div class="project-group-title">已归档工程</div>' + archivedRows.map(renderRow).join("") : "",
    ].join("");
  };

  const renderCheckpointsPane = () => {
    list.innerHTML = renderCheckpointPanelHtml(
      S.checkpoints,
      S.activeCheckpointId,
      S.checkpointScopeFilter || "all"
    );
  };

  const refresh = async () => {
    await refreshProjects();
    const cur = activeProject();
    if (summaryEl) {
      summaryEl.textContent = cur
        ? `当前工程：${cur.name} · ${PROJECT_LIFECYCLE_LABEL[cur.lifecycle] || cur.lifecycle} · 代次 #${S.activeEpoch ?? "—"}`
        : "使用经典存档模式";
    }
    renderProjectsPane();
    if (S.activeProjectId) {
      const data = await getJson(`/api/projects/${encodeURIComponent(S.activeProjectId)}/checkpoints`);
      const cps = Array.isArray(data?.checkpoints) ? [...data.checkpoints].reverse() : [];
      S.checkpoints = cps;
      S.activeCheckpointId = data?.active_checkpoint_id || "";
      renderCheckpointsPane();
      return;
    }
    const { saves } = await getJson("/api/saves");
    list.innerHTML = saves.map((meta) => `<div class="save-entry">
      <div><strong>${esc(meta.name)}</strong><p class="muted">${esc(meta.saved_at.slice(0, 19).replace("T", " "))}
        · <span class="pill ${meta.paused || meta.status === "waiting_human" ? "waiting" : meta.status === "completed" ? "done" : ""}">${esc(saveStatus(meta))}</span>
        · ${meta.done}/${meta.total} · ${meta.req_run_id ? "已关联需求运行" : meta.req_job_id ? "已关联需求任务" : "无关联需求运行"}</p></div>
      <div class="save-entry-actions"><button class="btn" type="button" data-load-save="${esc(meta.save_id)}">读取并恢复</button>
        <button class="btn ghost" type="button" data-delete-save="${esc(meta.save_id)}">删除</button></div>
    </div>`).join("") || "<p class='muted'>还没有存档。</p>";
  };

  const act = async (action) => {
    if (busy) return;
    busy = true;
    saveButton.disabled = true;
    setFeedback("");
    try { await action(); }
    catch (error) { setFeedback(errorMessage(error), "error"); }
    finally { busy = false; saveButton.disabled = !canSave; }
  };

  if (tabCheckpoints) tabCheckpoints.onclick = () => setTab("checkpoints");
  if (tabProjects) tabProjects.onclick = () => { setTab("projects"); renderProjectsPane(); };

  $("#btnSaves").onclick = () => {
    const p = S.progress || {};
    const title = activeProject()?.name || S.job?.idea || S.runDetail?.idea || S.runDetail?.snapshot?.idea || p.plan_id || "IdeaFlow";
    const stage = p.waiting_on?.gate_type === "plan_approval" ? "计划待审" : saveStatus(p) || "需求分析";
    name.value = (title + " · " + stage).slice(0, 160);
    canSave = S.mode !== "replay" && Boolean(S.activeProjectId || p.total || S.job || runIdOf());
    S.checkpointScopeFilter = "all";
    list.replaceChildren();
    setTab("checkpoints");
    setFeedback("");
    dialog.showModal();
    void act(refresh);
  };
  $("#closeSaves").onclick = () => dialog.close();
  $("#saveRunForm").onsubmit = (event) => {
    event.preventDefault();
    void act(async () => {
      const payload = {
        name: name.value.trim(),
        req_run_id: runIdOf() || activeProject()?.req_run_id || undefined,
        req_job_id: S.job?.id || S.jobId || undefined,
        idea: S.job?.idea || S.runDetail?.idea || S.runDetail?.snapshot?.idea || activeProject()?.idea || "",
        req_job: runIdOf() ? null : S.job,
      };
      if (S.activeProjectId) {
        await postJson(`/api/projects/${encodeURIComponent(S.activeProjectId)}/checkpoints`, payload);
        setFeedback("检查点已保存", "ok");
      } else {
        await postJson("/api/saves", payload);
        setFeedback("已保存", "ok");
      }
      await refresh();
    });
  };
  if (createForm) {
    createForm.onsubmit = (event) => {
      event.preventDefault();
      const targetName = (newProjName ? newProjName.value : "").trim();
      if (!targetName) return;
      void act(async () => {
        await createIsolatedProject(targetName, "");
        if (newProjName) newProjName.value = "";
        dialog.close();
      });
    };
  }
  list.onclick = (event) => {
    const filterBtn = event.target.closest("[data-cp-filter]");
    if (filterBtn && S.activeProjectId) {
      S.checkpointScopeFilter = filterBtn.dataset.cpFilter || "all";
      renderCheckpointsPane();
      return;
    }
    const rollbackBtn = event.target.closest("[data-rollback-cp]");
    if (rollbackBtn && S.activeProjectId) {
      const cpId = rollbackBtn.dataset.rollbackCp;
      const cpName = rollbackBtn.dataset.rollbackName || cpId;
      const cp = (S.checkpoints || []).find((row) => row && row.checkpoint_id === cpId) || null;
      if (window.confirm(rollbackConfirmMessage(cpId, cpName, cp))) {
        void act(async () => {
          await rollbackToCheckpoint(S.activeProjectId, cpId);
          dialog.close();
        });
      }
      return;
    }
    const load = event.target.closest("[data-load-save]");
    const remove = event.target.closest("[data-delete-save]");
    if (load) void act(async () => { await loadSavedWorkspace(load.dataset.loadSave); dialog.close(); });
    if (remove && window.confirm("删除这份存档？")) void act(async () => {
      await api("/api/saves?id=" + encodeURIComponent(remove.dataset.deleteSave), { method: "DELETE" });
      await refresh();
    });
  };
  if (projectList) {
    projectList.onclick = (event) => {
      const sw = event.target.closest("[data-switch-project]");
      if (sw) {
        void act(async () => {
          await switchProject(sw.dataset.switchProject);
          dialog.close();
        });
        return;
      }
      const rename = event.target.closest("[data-rename-project]");
      if (rename) {
        const pid = rename.dataset.renameProject;
        const cur = (S.projects || []).find((r) => r.project_id === pid);
        const next = window.prompt("输入新的工程名称：", cur?.name || "");
        if (next && next.trim()) {
          void act(async () => {
            await patchJson(`/api/projects/${encodeURIComponent(pid)}`, { name: next.trim() });
            setFeedback("工程名称已更新", "ok");
            await refresh();
            renderTopbar();
          });
        }
        return;
      }
      const arch = event.target.closest("[data-archive-project]");
      if (arch) {
        const pid = arch.dataset.archiveProject;
        const nextArchived = arch.dataset.archived !== "1";
        void act(async () => {
          await patchJson(`/api/projects/${encodeURIComponent(pid)}`, { archived: nextArchived });
          setFeedback(nextArchived ? "工程已归档" : "工程已恢复", "ok");
          await refresh();
          renderTopbar();
        });
      }
    };
  }
}

init();
