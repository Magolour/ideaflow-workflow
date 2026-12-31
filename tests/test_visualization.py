"""可视化模块（成员5）的回归断言。

两类检查：
  1. 页面锚点：计划号/规格版本徽标、按 layers 并排的依赖图、任务详情（来源/产物）、
     决策记录、交付确认按钮 —— 契约 v2 里成员5 的五项都要在页面上有落点；
  2. 夹具契约：modules/visualization/progress_fixture.py 返回的 Progress 必须过
     contracts/v2/openapi.yaml 的 Progress、decision.schema.json、delivery.schema.json，
     这样等后端透传字段时，前端渲染的正是契约里的结构。

运行：python -m unittest tests.test_visualization -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "contracts" / "v2"
PAGE = ROOT / "modules" / "orchestrator" / "web" / "index.html"
sys.path.insert(0, str(ROOT / "modules" / "visualization"))


def load_schema(name: str) -> dict:
    return json.loads((V2 / name).read_text(encoding="utf-8"))


def inline(node, by_file):
    """把跨文件的 $ref 就地展开，便于用一个 Draft202012Validator 校验。"""
    if isinstance(node, dict):
        if "$ref" in node:
            ref = node["$ref"]
            if ref.startswith("#/components/schemas/"):
                return inline(by_file[ref.rsplit("/", 1)[-1]], by_file)
            file_name, _, fragment = ref.partition("#")
            target = by_file[file_name]
            for part in [p for p in fragment.split("/") if p]:
                target = target[part]
            return inline(target, by_file)
        return {key: inline(value, by_file) for key, value in node.items()}
    if isinstance(node, list):
        return [inline(item, by_file) for item in node]
    return node


class PageAnchorTest(unittest.TestCase):
    """验收要点必须在页面上有对应锚点，避免「文档写了、页面没有」。"""

    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def test_page_exists_and_is_self_contained(self):
        self.assertGreater(len(self.html), 20000, "工作台应是自包含的单文件页面")
        for external in ("<script src=", "<link rel=\"stylesheet\""):
            self.assertNotIn(external, self.html, "页面不应依赖外部构建产物")

    def test_plan_and_spec_badges(self):
        self.assertIn('id="bPlan"', self.html)
        self.assertIn('id="bSpec"', self.html)
        self.assertIn("plan_id", self.html)
        self.assertIn("spec_version", self.html)

    def test_graph_rendered_by_layers(self):
        self.assertIn('id="graph"', self.html)
        self.assertIn("state.layers", self.html)
        self.assertIn("第 ", self.html)  # 层头「第 N 层 · 并行 k」
        self.assertIn("并行 ", self.html)

    def test_task_detail_shows_source_and_artifacts(self):
        for field in ("deliverable", "acceptance_items", "requirement_refs",
                      "design_refs", "artifact_ids", "depends_on"):
            self.assertIn(field, self.html, f"任务详情缺少 {field}")

    def test_decisions_and_delivery(self):
        self.assertIn('data-tab="decisions"', self.html)
        self.assertIn("state.decisions", self.html)
        self.assertIn('id="btnDeliverOk', self.html)
        self.assertIn("delivery_pending", self.html)

    def test_human_gate_shows_reason_and_actions(self):
        self.assertIn("waiting_on", self.html)
        self.assertIn("放行", self.html)
        self.assertIn("驳回", self.html)
        self.assertIn("已等待", self.html)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行工作台脚本")
    def test_spec_submission_preserves_original_json_numbers(self):
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const editor = new Map();
const actions = new Map();
function element(id) {
  if (!editor.has(id)) editor.set(id, {value: "", focus() {}, classList: {add() {}, remove() {}},
    addEventListener(name, callback) { actions.set(id + ":" + name, callback); } });
  return editor.get(id);
}
const requests = [];
const context = vm.createContext({
  document: {getElementById: element, addEventListener() {}},
  window: {addEventListener() {}},
  location: {protocol: "http:"},
  localStorage: {getItem() { return null; }, removeItem() {}},
  fetch: async (path, options) => {
    requests.push({path, body: options.body});
    return {ok: true, text: async () => '{"progress":{"total":0}}'};
  }
});
const html = fs.readFileSync(process.argv[2], "utf-8");
const source = html.split("<script>").at(-1).split("</script>")[0].replace(/\bboot\(\);\s*$/, "");
vm.runInContext(source, context);
vm.runInContext("pull = async () => {}; refreshEntryTag = () => {}; toast = () => {};", context);
(async () => {
  const raw = '{"spec_id":"SPEC-1","modules":[{"estimate_days":1.0}]}';
  element("req").value = raw;
  await vm.runInContext("startRun()", context);
  assert.deepEqual(requests.shift(), {path: "/api/start", body: raw});

  vm.runInContext('state = {plan_id:"PLAN-1",plan_version:1,waiting_on:{gate_type:"plan_approval"}}; planAction("spec");', context);
  element("reasonText").value = 'Reason with "quotes"';
  element("reviewedSpec").value = raw;
  actions.get("reasonOk:click")();
  const event = requests.shift();
  assert.equal(event.path, "/api/events");
  assert.ok(event.body.includes(raw));
  assert.equal(JSON.parse(event.body).reason, 'Reason with "quotes"');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-", str(PAGE)], input=script, text=True,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class WorkbenchPageTest(unittest.TestCase):
    """统一工作台（modules/visualization/web）的回归断言。

    旧页面 modules/orchestrator/web/index.html 保留只读，上面的锚点断言继续跑；
    这里只覆盖新页面与聚合代理，避免「改写后没人守」。
    """

    @classmethod
    def setUpClass(cls):
        cls.web = ROOT / "modules" / "visualization" / "web"
        cls.html = (cls.web / "index.html").read_text(encoding="utf-8")
        cls.js = (cls.web / "app.js").read_text(encoding="utf-8")
        cls.css = (cls.web / "app.css").read_text(encoding="utf-8")
        cls.server = (ROOT / "modules" / "visualization" / "server.py").read_text(encoding="utf-8")

    def test_three_column_skeleton_and_statusbar(self):
        for anchor in ('id="stageList"', 'id="view-graph"', 'id="view-process"', 'id="view-board"',
                       'id="inspector"', 'id="sbGates"', 'id="sbPlan"', 'id="sbSpec"',
                       'id="btnLive"', 'id="replayBar"', 'id="modal"', 'id="toast"'):
            self.assertIn(anchor, self.html, f"缺少锚点 {anchor}")

    def test_page_is_self_contained(self):
        # 只允许同源的 /app.js、/app.css（由 server.py 静态托管），不允许远端 CDN / 构建产物
        self.assertNotIn("http://", self.html)
        self.assertNotIn("https://", self.html)
        self.assertNotIn("cdn.", self.html)
        self.assertIn('src="/app.js"', self.html)
        self.assertIn('href="/app.css"', self.html)
        self.assertGreater(len(self.js), 40_000, "app.js 应承载完整渲染逻辑")

    def test_nine_stages_match_document(self):
        for key in ("discussion", "snapshot", "draft", "review", "spec",
                    "plan", "graph", "execution", "delivery"):
            self.assertIn(f'key: "{key}"', self.js, f"九阶段缺少 {key}")

    def test_consumes_consensus_matrix_not_second_implementation(self):
        self.assertIn("consensus_matrix", self.js)
        # 契约：前端直接渲染 consensus_matrix，不要自己从 board 算第二套矩阵
        self.assertIn("cell.stance", self.js)
        self.assertIn("role_name", self.js)

    def test_spec_item_uses_optimistic_lock(self):
        for token in ("expected_version", "expected_hash", "STALE_VERSION", "NOT_EDITABLE"):
            self.assertIn(token, self.js, f"PATCH /api/spec/item 缺少 {token}")
        self.assertIn('"/api/spec/item"', self.js)

    def test_graph_edit_error_codes_and_ops(self):
        for token in ("GRAPH_CYCLE", "GRAPH_DANGLING", "GRAPH_SELF_DEP", "GRAPH_DUP_ID",
                      "GRAPH_EDGE_EXISTS", "GRAPH_TASK_STARTED", "PLAN_VERSION_STALE", "INVALID_OP"):
            self.assertIn(token, self.js, f"图编辑错误码缺少 {token}")
        for op in ("add_edge", "del_edge", "set_edge_type"):
            self.assertIn(op, self.js, f"图编辑操作缺少 {op}")

    def test_delivery_tri_state_and_summary_forms(self):
        self.assertIn("unverified", self.js)
        self.assertIn("not_applicable", self.js, "summary.coverage 可能是字符串 not_applicable")
        self.assertIn("NOT_TERMINAL", self.js, "未终态 409 不能当错误处理")
        self.assertIn("codegen", self.js, "编码执行器的证据按 unverified 处理")

    def test_replay_is_read_only(self):
        self.assertIn('document.body.dataset.mode = "replay"', self.js)
        self.assertIn("SEQ_OUT_OF_RANGE", self.js)
        self.assertIn('data-mode="replay"', self.css, "回放态应有只读视觉")
        self.assertIn("if (S.mode === \"replay\") return;", self.js, "回放时应暂停实时轮询")

    def test_risky_delivery_modal_provides_a_required_focused_text_field(self):
        risk_modal = self.js.split('title: "交付存在风险，需要二次确认"', 1)[1]
        risk_modal = risk_modal.split("onOk:", 1)[0]
        self.assertIn('textValue: ""', risk_modal)
        self.assertIn("textValue !== undefined || (requireText && needReason === false)", self.js)
        self.assertIn('const textInput = $("#modalText")', self.js)
        self.assertIn("if (textInput) textInput.focus()", self.js)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证交付风险弹窗")
    def test_risky_delivery_rejects_wrong_text_then_submits_once(self):
        js = self.js
        delivery = js[js.index("function confirmDelivery("):js.index("async function sendEvent(")]
        modal = js[js.index("let modalHandler"):js.index("let toastTimer")]
        script = """
const assert = require("node:assert/strict");
const nodes = new Map();
let focused;
const $ = key => nodes.get(key);
for (const id of ["modalTitle", "modalHint", "modalReasonField", "modalReasonLabel",
                  "modalReason", "modalError", "modalOk", "modal"]) nodes.set("#" + id, {});
$("#modalReasonField").before = wrap => nodes.set("#" + wrap.id, wrap);
const document = {createElement() {
  const input = {focus() { focused = this; }};
  return {set innerHTML(_value) { nodes.set("#modalText", input); },
          querySelector() { return input; },
          remove() { nodes.delete("#modalTextField"); nodes.delete("#modalText"); }};
}};
const setTimeout = callback => callback();
const esc = text => text;
const S = {mode: "live"};
const viewState = () => ({delivery_gate: {can_confirm: true, reasons: []}});
const delivery = () => ({delivery_id: "DLV-001"});
const progressStats = () => ({risky: true});
const deliveryRiskText = () => "存在未验证项";
const errorMessage = error => error.message;
const sent = [];
const sendEvent = async packet => { sent.push(packet); };
""" + delivery + modal + """
(async () => {
  confirmDelivery(true);
  assert.equal(focused, $("#modalText"));
  await modalHandler();
  assert.equal(sent.length, 0);
  $("#modalText").value = "确认";
  await modalHandler();
  assert.equal(sent.length, 0);
  assert.match($("#modalError").textContent, /请输入/);
  $("#modalText").value = "确认交付";
  await modalHandler();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].target_type, "delivery");
  assert.match(sent[0].reason, /风险二次确认/);
  assert.equal($("#modal").hidden, true);
  openModal({requireText: true, needReason: false, onOk() {}});
  assert.ok($("#modalTextField"));
  assert.equal(focused, $("#modalText"));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证可选备注弹窗")
    def test_optional_reason_modal_allows_empty_remark_for_snapshot_and_spec_confirm(self):
        js = self.js
        snap_fn = js[js.index("function confirmSnapshot("):js.index("function confirmSnapshot(") + 600]
        spec_fn = js[js.index("function confirmSpecAndSubmit("):js.index("function confirmSpecAndSubmit(") + 600]
        self.assertIn("requireReason: false", snap_fn)
        self.assertIn("requireReason: false", spec_fn)
        modal = js[js.index("let modalHandler"):js.index("let toastTimer")]
        script = """
const assert = require("node:assert/strict");
const nodes = new Map();
const $ = key => nodes.get(key);
for (const id of ["modalTitle", "modalHint", "modalReasonField", "modalReasonLabel",
                  "modalReason", "modalError", "modalOk", "modal"]) nodes.set("#" + id, {});
$("#modalReasonField").before = wrap => nodes.set("#" + wrap.id, wrap);
const document = {createElement() {
  const input = {focus() {}};
  return {set innerHTML(_value) { nodes.set("#modalText", input); },
          querySelector() { return input; },
          remove() { nodes.delete("#modalTextField"); nodes.delete("#modalText"); }};
}};
const setTimeout = callback => callback();
const esc = text => text;
const errorMessage = error => error.message;
""" + modal + """
(async () => {
  const calls = [];
  openModal({
    title: "确认需求快照",
    requireText: true,
    textLabel: "确认人姓名（必填）",
    textValue: "陈宇翔",
    requireReason: false,
    reasonLabel: "备注（可选）",
    onOk: async (reason, actor) => { calls.push({reason, actor}); },
  });
  assert.equal($("#modalReasonField").hidden, false);
  assert.match($("#modalReason").placeholder, /可选/);
  await modalHandler();
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0], {reason: "", actor: "陈宇翔"});
  assert.equal($("#modal").hidden, true);

  let requiredCalled = false;
  openModal({
    title: "提交原因",
    requireText: true,
    textValue: "内容",
    reasonLabel: "提交原因",
    onOk: async () => { requiredCalled = true; },
  });
  await modalHandler();
  assert.equal(requiredCalled, false);
  assert.equal($("#modalError").textContent, "理由必填");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_old02_placeholder_stats_and_delivery_warning(self):
        """OLD-02：执行/交付页展示占位、未验证、真实产物；有风险时交付要二次确认。"""
        for token in ("manual_placeholder_count", "unverified_count", "generated_file_count",
                      "人工占位", "未验证", "真实产物", "deliveryRiskText", "statsChips"):
            self.assertIn(token, self.js, f"OLD-02 缺少 {token}")
        self.assertIn("交付存在风险，需要二次确认", self.js)
        self.assertIn('(text || "").trim() !== "确认交付"', self.js, "二次确认要校验输入")

    def test_old03_run_context_survives_refresh(self):
        """OLD-03：run_id 与入口来源要持久化，F5 后按原上下文恢复。"""
        for token in ("ideaflow.runContext", "saveRunContext", "loadRunContext",
                      "restoreRunContext", "localStorage"):
            self.assertIn(token, self.js, f"OLD-03 缺少 {token}")
        self.assertIn("需求分析结果已不在服务端内存", self.js, "job 丢失时要区分入口而不是一律显示规格入口")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证需求阶段不自动跳转")
    def test_req_phase_does_not_auto_switch_stage(self):
        """需求阶段推进只更新状态，不自动切换页面；由用户手动点击页签或左侧导航。"""
        js = self.js
        self.assertIn("页面不会随轮询自动跳转", js)
        self.assertNotIn("selectStage(followedStage)", js)
        start = js.index("function advanceReqPhaseWatch(")
        end = js.index("async function loadJob(", start)
        src = js[start:end]

        script = r"""
const assert = require("node:assert/strict");
""" + src + r"""
const job = (id, phase, state = "running") => ({ id, state, live_progress: { phase } });
for (const [id, phase, stage] of [
  ["job-1", "discussion", "discussion"], ["job-1", "snapshot", "discussion"],
  ["job-2", "draft", "discussion"], ["job-2", "review", "draft"],
  ["job-3", "spec", "review"],
]) {
  assert.equal(advanceReqPhaseWatch(job(id, phase), "process", stage), "");
}
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证讨论现场精简展示")
    def test_discussion_feed_concise_hides_technical_records(self):
        js = self.js
        start = js.index("function discussionFeedCard(")
        end = js.index("function discussionTimelineEntries(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
const esc = (value) => String(value ?? "");
const icon = () => "";
const liveProgressOf = () => ({ active_roles: [] });
const jobRunning = () => false;
const discussionTranscript = () => [
  { kind: "claim", role: "ba", id: "CLM-1", text: "教师需要查看班级" },
  { kind: "objection", role: "risk", id: "OBJ-1", text: "缺课处理需明确" },
  { kind: "decision", role: "synthesizer", id: "DEC-1", text: "默认按当前学期" },
  { kind: "review", role: "tech", id: "ISS-1", text: "审查提出 1 个问题" },
  { kind: "issue", role: "system", id: "ISS-1", text: "问题明细" },
  { kind: "revision", role: "synthesizer", id: "REV-1", text: "修订记录" },
  { kind: "human", role: "human", id: "CR-1", text: "人工变更" },
  { kind: "event", role: "system", id: "EV-1", text: "系统事件" },
];
const discussionMessageHtml = (msg, data, opts = {}) =>
  `<msg kind="${msg.kind}" concise="${opts.concise === true}">${msg.text}</msg>`;
""" + src + r"""
const html = discussionFeedCard({}, { feed_seq: 1 }, {}, { concise: true });
assert.match(html, /kind="claim" concise="true"/);
assert.match(html, /kind="objection" concise="true"/);
assert.match(html, /kind="decision" concise="true"/);
assert.doesNotMatch(html, /kind="review"/);
assert.doesNotMatch(html, /kind="issue"/);
assert.doesNotMatch(html, /kind="revision"/);
assert.doesNotMatch(html, /kind="human"/);
assert.doesNotMatch(html, /kind="event"/);
assert.match(html, /3 条发言/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证阶段页签始终存在")
    def test_requirement_phase_tabs_are_progressive(self):
        js = self.js
        start = js.index("function phaseTabs(")
        end = js.index("function nextActionInfo(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
const esc = (value) => String(value ?? "");
const BUSINESS_PHASES = [
  { key: "requirements", label: "需求澄清", stages: ["discussion", "snapshot"] },
  { key: "solution", label: "方案与规格", stages: ["draft", "review", "spec"] },
];
const phaseOfStage = (key) => BUSINESS_PHASES.find((p) => p.stages.includes(key)) || BUSINESS_PHASES[0];
let states = {};
const displayStages = () => Object.entries(states).map(([key, state]) => ({ key, name: key, state }));
""" + src + r"""
states = { discussion: "running", snapshot: "pending", draft: "pending", review: "pending", spec: "pending" };
let html = phaseTabs("discussion", "requirements");
assert.match(html, /data-stage="discussion"/);
assert.match(html, /data-stage="snapshot"/);
states = { discussion: "done", snapshot: "waiting", draft: "pending", review: "pending", spec: "pending" };
html = phaseTabs("snapshot", "requirements");
assert.match(html, /data-stage="discussion"/);
assert.match(html, /data-stage="snapshot"/);
states = { discussion: "done", snapshot: "done", draft: "running", review: "pending", spec: "pending" };
html = phaseTabs("draft", "solution");
assert.match(html, /data-stage="draft"/);
assert.match(html, /data-stage="review"/);
assert.match(html, /data-stage="spec"/);
states = { discussion: "done", snapshot: "done", draft: "done", review: "running", spec: "pending" };
html = phaseTabs("review", "solution");
assert.match(html, /data-stage="draft"/);
assert.match(html, /data-stage="review"/);
assert.match(html, /data-stage="spec"/);
states = { discussion: "done", snapshot: "done", draft: "done", review: "done", spec: "running" };
html = phaseTabs("spec", "solution");
assert.match(html, /data-stage="spec"/);
assert.match(html, /data-stage="review"/);
assert.match(html, /data-stage="draft"/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertIn("return `<div class=\"page\">${tabs}${html}</div>`", js)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证需求快照人工确认入口")
    def test_snapshot_confirmation_gate_and_api_wiring(self):
        js = self.js
        for token in ("require_snapshot_confirmation: true", "/api/req/confirm_snapshot",
                      "data-confirm-snapshot", "snapshotConfirmWaiting",
                      "confirmSnapshot(", "snapshot_confirmation"):
            self.assertIn(token, js)
        start = js.index("function snapshotConfirmWaiting(")
        end = js.index("function pageSnapshot(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
const esc = (value) => String(value ?? "");
const icon = () => "";
const fmtClock = (value) => String(value || "");
const runIdOf = () => "run-1";
let currentJob = null;
let currentResult = null;
const viewJob = () => currentJob;
const viewJobResult = () => currentResult;
let running = false;
const jobRunning = () => running;
""" + src + r"""
currentJob = { state: "awaiting_human", waiting_type: "snapshot_confirmation" };
currentResult = null;
assert.equal(snapshotConfirmWaiting(), true);
const banner = snapshotConfirmBanner({ version: 2, hash: "abc", status: "draft" }, "run-1");
assert.match(banner, /确认需求快照/);
assert.match(banner, /data-confirm-snapshot="run-1"/);
assert.match(banner, /data-snapshot-version="2"/);
assert.match(banner, /data-snapshot-hash="abc"/);
currentJob = { state: "running", waiting_type: "" };
running = true;
assert.equal(snapshotConfirmWaiting(), false);
assert.equal(snapshotConfirmBanner({ version: 2, hash: "abc", status: "draft" }, "run-1"), "");
const confirmed = snapshotConfirmBanner({
  version: 2, hash: "abc", status: "confirmed", confirmed_by: "human:tester",
  confirmed_at: "2026-12-23T08:00:00+08:00", publication: { source: "human_confirmation" },
}, "run-1");
assert.match(confirmed, /需求快照人工核对确认 · 已确认/);
assert.match(confirmed, /确认人 tester/);
currentJob = null;
running = false;
currentResult = { status: "awaiting_human", waiting_type: "snapshot_confirmation" };
assert.equal(snapshotConfirmWaiting(), true);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证讨论时间线补全")
    def test_discussion_timeline_includes_reviews_issues_and_revisions(self):
        js = self.js
        start = js.index("function discussionTranscript(")
        end = js.index("function discussionMessageHtml(", start)
        src = js[start:end]
        self.assertIn("data-discussion-timeline", js)
        self.assertIn("function discussionTimelineEntries", js)
        self.assertIn("function discussionTimelineButton", js)
        self.assertIn("function discussionTimelineModalHtml", js)
        self.assertNotIn("discussionActivityCard(", js)
        self.assertIn('add("review"', js)
        self.assertIn('add("issue"', js)
        self.assertIn('add("revision"', js)
        self.assertNotIn('["discussion", "snapshot", "draft", "review"].includes(S.stage)) selectStage("spec")', js)
        script = r"""
const assert = require("node:assert/strict");
""" + src + r"""
const baseline = {
  reviews: [{ role: "ba", round: 1, baseline_version: 1, issue_ids: ["ISS-001"],
    verdict: "issues", reviewed_at: "2026-12-21T12:03:13+08:00" }],
  issues: [{ id: "ISS-001", role: "ba", round: 1, requirement_id: "R-01",
    text: "缺少异常与边界规则", status: "resolved", severity: "major",
    resolution: { at: "2026-12-21T12:05:00+08:00", verified_by: "ba", note: "已补充异常" } }],
  revisions: [{ id: "REV-001", issue_id: "ISS-001", requirement_id: "R-01",
    action: "accept", changed_fields: ["exceptions"], reason: "补充异常边界",
    created_at: "2026-12-21T12:05:00+08:00",
    verified: { at: "2026-12-21T12:05:48+08:00" } }],
  claims: [], objections: [], responses: [], options: [], decisions: [],
  assumptions: [], open_questions: [],
};
const msgs = discussionTranscript({}, { baseline }, {});
const kinds = new Set(msgs.map((msg) => msg.kind));
assert.ok(kinds.has("review"));
assert.ok(kinds.has("issue"));
assert.ok(kinds.has("revision"));
assert.ok(msgs.find((msg) => msg.kind === "review").text.includes("ISS-001"));
assert.ok(msgs.find((msg) => msg.kind === "issue").text.includes("缺少异常与边界规则"));
assert.ok(msgs.find((msg) => msg.kind === "revision").text.includes("REV-001"));
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证发言阶段与完整发言")
    def test_discussion_messages_show_stage_and_full_feed_is_not_filtered(self):
        js = self.js
        self.assertNotIn("discussionFeedCard(data, disc, res, { concise: true })", js)
        self.assertNotIn("discussionFeedCard(data, disc, result, { concise: true })", js)
        self.assertIn("function discussionMessageStage(msg)", js)
        self.assertIn("disc-stage", js)
        start = js.index("function discussionMessageStage(")
        end = js.index("function discussionMessageHtml(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
const DISC_STAGE_LABELS = { clarify: "需求澄清", diverge: "独立发散", baseline: "需求初稿",
  critique: "审查需求稿", respond: "修订与复核", gate: "门禁与发布" };
""" + src + r"""
assert.equal(discussionMessageStage({ kind: "claim", stage: "diverge" }), "独立发散");
assert.equal(discussionMessageStage({ kind: "review", stage: "critique" }), "审查需求稿");
assert.equal(discussionMessageStage({ kind: "revision" }), "修订与复核");
assert.equal(discussionMessageStage({ kind: "objection" }), "独立发散");
assert.equal(discussionMessageStage({ kind: "human", opts: { humanEvent: true } }), "人工介入");
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证空 reviews 不算已完成")
    def test_empty_reviews_payload_does_not_mark_review_done(self):
        js = self.js
        self.assertNotIn("!!result.reviews || !!result.review", js)
        self.assertIn("hasContent(result.reviews) || hasContent(result.review)", js)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证运行中合并最新产物清单")
    def test_live_job_files_override_stale_run_detail_files(self):
        js = self.js
        start = js.index("const fullReplay = () =>")
        end = js.index("const viewJob = ", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
const S = { runDetail: null, jobResult: null, replay: null, mode: "live" };
""" + src + r"""
S.runDetail = { files: { proposal: "proposal.md", snapshot: "snapshot.json" } };
S.jobResult = { files: { prd: "prd.md", proposal: "proposal.md" } };
const files = mergedRunFiles();
assert.equal(files.prd, "prd.md");
assert.equal(files.proposal, "proposal.md");
assert.equal(files.snapshot, "snapshot.json");
S.jobResult = { files: { prd: "prd.md" } };
S.runDetail = { files: { proposal: "proposal.md" } };
assert.equal(mergedRunFiles().prd, "prd.md");
assert.equal(mergedRunFiles().proposal, "proposal.md");
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证快照确认等待不算讨论运行中")
    def test_snapshot_confirmation_waiting_is_not_running(self):
        js = self.js
        start = js.index("function jobRunning()")
        end = js.index("function stageRunning(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
let currentJob = null;
const viewJob = () => currentJob;
""" + src + r"""
currentJob = { state: "awaiting_human", waiting_type: "snapshot_confirmation", pending_questions: [] };
assert.equal(jobRunning(), false);
currentJob = { state: "awaiting_human", waiting_type: "change_preview", pending_questions: [] };
assert.equal(jobRunning(), false);
currentJob = { state: "awaiting_human", waiting_type: "", pending_questions: [{ id: "Q-1" }] };
assert.equal(jobRunning(), false);
currentJob = { state: "running", waiting_type: "", pending_questions: [] };
assert.equal(jobRunning(), true);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证讨论时间回退")
    def test_discussion_issue_and_objection_time_use_own_review_not_diverge_fallback(self):
        js = self.js
        start = js.index("function discussionTranscript(")
        end = js.index("function discussionMessageHtml(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
""" + src + r"""
const events = [
  { ts: "2026-12-23T03:38:00+00:00", stage: "diverge", action: "claims_written", actor: "ba" },
  { ts: "2026-12-23T03:44:11+00:00", stage: "baseline", action: "baseline_drafted", actor: "synthesizer" },
];
const baseline = {
  reviews: [
    { role: "ba", round: 1, issue_ids: ["ISS-001"], reviewed_at: "2026-12-23T11:44:11+08:00" },
    { role: "ba", round: 2, issue_ids: ["ISS-002"], reviewed_at: "2026-12-23T11:47:49+08:00" },
  ],
  issues: [
    { id: "ISS-001", role: "ba", round: 1, text: "第一轮问题", status: "open" },
    { id: "ISS-002", role: "ba", round: 2, text: "第二轮问题", status: "open" },
  ],
  objections: [],
  revisions: [],
  claims: [], responses: [], options: [], decisions: [],
  assumptions: [], open_questions: [],
};
const disc = {
  ...baseline,
  objections: [
    { id: "OBJ-001", role: "ba", round: 2, issue_id: "ISS-002", target: "CLM-001",
      text: "由第二轮问题生成的异议", consequence: "影响", severity: "major", status: "open" },
  ],
};
const msgs = discussionTranscript({ events }, disc, {});
assert.equal(msgs.find((m) => m.kind === "issue" && m.id === "ISS-001").time,
  "2026-12-23T11:44:11+08:00");
assert.equal(msgs.find((m) => m.kind === "issue" && m.id === "ISS-002").time,
  "2026-12-23T11:47:49+08:00");
assert.equal(msgs.find((m) => m.kind === "objection" && m.id === "OBJ-001").time,
  "2026-12-23T11:47:49+08:00");
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证讨论时间线摘要")
    def test_discussion_timeline_modal_is_compact_and_grouped(self):
        js = self.js
        start = js.index("function discussionTimelineEntries(")
        end = js.index("function discussionTimelineActor(", start)
        src = js[start:end]
        script = r"""
const assert = require("node:assert/strict");
const DISC_STAGE_LABELS = { clarify: "需求澄清", diverge: "独立发散", baseline: "需求初稿",
  critique: "审查需求稿", respond: "修订与复核", gate: "门禁与发布" };
const panClip = (text, limit = 110) => String(text || "").slice(0, limit);
const textOf = (row) => row && (row.detail || row.summary) || "";
""" + src + r"""
const events = [
  { ts: "2026-12-21T03:56:07+00:00", actor: "system", action: "run_created", detail: "实例创建", stage: "", round: 0 },
  { ts: "2026-12-21T03:58:00+00:00", actor: "ba", action: "claims_written", detail: "需求分析：2 条主张", stage: "diverge", round: 1 },
  { ts: "2026-12-21T03:58:00+00:00", actor: "user", action: "claims_written", detail: "用户视角：2 条主张", stage: "diverge", round: 1 },
  { ts: "2026-12-21T04:01:02+00:00", actor: "synthesizer", action: "baseline_drafted", detail: "需求基线 v1：9 条需求", stage: "critique", round: 1 },
  { ts: "2026-12-21T04:11:47+00:00", actor: "host", action: "baseline_published", detail: "需求基线 BL-001 v4 通过质量门禁并自动发布", stage: "critique", round: 3 },
];
const data = { events, claims: [{}, {}], board: { assumptions: [{}] } };
const disc = { reviews: [
  { role: "ba", round: 1, issue_ids: ["ISS-001"], reviewed_at: "2026-12-21T04:00:00+00:00" },
  { role: "tech", round: 1, issue_ids: ["ISS-002"], reviewed_at: "2026-12-21T04:00:05+00:00" },
] };
const entries = discussionTimelineEntries(data, disc, {});
assert.ok(entries.some((row) => row.action === "独立发散" && row.detail.includes("2 个角色") && row.detail.includes("2 条主张")));
assert.ok(entries.some((row) => row.action === "角色审查" && row.detail.includes("2 个角色") && row.detail.includes("2 个问题")));
assert.equal(entries[0].action, "创建运行");
assert.equal(entries[entries.length - 1].action, "发布门禁");
assert.ok(entries.every((row) => String(row.detail || "").length <= 110));
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证人工介入展示与时间线")
    def test_discussion_shows_human_inputs_and_timeline_is_chronological(self):
        js = self.js
        transcript_start = js.index("function discussionTranscript(")
        transcript_end = js.index("function discussionMessageHtml(", transcript_start)
        timeline_start = js.index("function discussionTimelineEntries(")
        timeline_end = js.index("function discussionTimelineButton(", timeline_start)
        script = r"""
const assert = require("node:assert/strict");
const DISC_STAGE_LABELS = { clarify: "需求澄清", diverge: "独立发散", baseline: "需求初稿",
  critique: "审查需求稿", respond: "修订与复核", gate: "门禁与发布" };
const panClip = (text, limit = 110) => String(text || "").slice(0, limit);
const textOf = (row) => row && (row.detail || row.summary) || "";
const roleDisplayName = (id) => ({ ba: "需求分析", tech: "技术专家" }[id] || id);
""" + js[transcript_start:transcript_end] + "\n" + js[timeline_start:timeline_end] + r"""
const human = {
  id: "CR-1", sequence: 1, category: "change", status: "applied", actor: "wxy",
  text: "绩点要按五分制来算", reason: "不符合实际",
  created_at: "2026-12-22T12:12:07+00:00", submitted_version: 0, applied_version: 1,
  status_history: [
    { status: "received", at: "2026-12-22T12:12:07+00:00", detail: "输入已接收" },
    { status: "generating_preview", at: "2026-12-22T12:16:00+00:00", detail: "开始生成修改预览" },
    { status: "pending_confirmation", at: "2026-12-22T12:16:30+00:00", detail: "预览已生成，等待人工确认" },
    { status: "candidate_pending_review", at: "2026-12-22T12:16:40+00:00", detail: "人工确认，候选待复核" },
    { status: "applied", at: "2026-12-22T12:16:59+00:00", detail: "已通过独立复核落实到基线 v1" },
  ],
  resolution: { via: "candidate_patch", version: 1, note: "已独立复核" },
};
const reviews = [
  { role: "ba", round: 1, baseline_version: 1, issue_ids: ["ISS-1", "ISS-2"],
    reviewed_at: "2026-12-22T12:18:00+00:00" },
  { role: "tech", round: 1, baseline_version: 1, issue_ids: [], reviewed_at: "2026-12-22T12:18:01+00:00" },
  { role: "ba", round: 1, baseline_version: 2, issue_ids: [], reviewed_at: "2026-12-22T12:20:00+00:00" },
];
const events = [
  { ts: "2026-12-22T12:12:00+00:00", actor: "system", action: "run_created", detail: "实例创建", stage: "", round: 0 },
  { ts: "2026-12-22T12:17:00+00:00", actor: "human", action: "change_request_rejected", detail: "旧格式受阻", stage: "critique", round: 1 },
  { ts: "2026-12-22T12:22:00+00:00", actor: "host", action: "baseline_published", detail: "发布", stage: "critique", round: 1 },
];
const baseline = {
  reviews, issues: [{ id: "ISS-1", text: "缺少异常" }, { id: "ISS-2", text: "缺少边界" }],
};
const disc = { baseline, reviews, issues: baseline.issues, human_inputs: [human], events };
const msgs = discussionTranscript({}, disc, {});
const humanMsg = msgs.find((msg) => msg.kind === "human");
assert.ok(humanMsg);
assert.ok(humanMsg.text.includes("绩点要按五分制来算"));
assert.equal(humanMsg.opts.human.status, "applied");
assert.ok(msgs.indexOf(humanMsg) < msgs.findIndex((msg) => msg.kind === "review"),
  "人工介入应按时间出现在审查之前");

const entries = discussionTimelineEntries({}, disc, {});
assert.equal(entries[0].action, "创建运行");
assert.ok(entries.some((row) => row.action === "提交人工变更" && row.actorRaw === "human:wxy"));
assert.ok(entries.some((row) => row.action === "正在生成修改预览"));
assert.ok(entries.some((row) => row.action === "修改预览待确认"));
assert.ok(entries.some((row) => row.action === "候选基线待独立复核"));
assert.ok(entries.some((row) => row.action === "人工变更已落实"));
assert.ok(!entries.some((row) => row.action === "change_request_rejected"));
const reviewEntries = entries.filter((row) => row.action === "角色审查");
assert.equal(reviewEntries.length, 2);
assert.ok(reviewEntries.some((row) => String(row.detail).includes("基线 v1")));
assert.ok(reviewEntries.some((row) => String(row.detail).includes("基线 v2")));
assert.ok(entries.every((row) => String(row.detail || "").length <= 110));
const actor = discussionTimelineActor({ actorRaw: "human:wxy" }, {});
assert.equal(actor.label, "人工 · wxy");
assert.equal(actor.isHuman, true);

const legacy = discussionTimelineEntries({}, { human_inputs: [{
  id: "CR-old", sequence: 1, category: "change", status: "rejected", actor: "wxy",
  text: "绩点要按五分制来算", created_at: "2026-12-22T12:12:07+00:00",
  updated_at: "2026-12-22T12:16:36+00:00", error: "旧流程处理失败",
}] }, {});
assert.ok(legacy.some((row) => row.action === "提交人工变更"));
assert.ok(legacy.some((row) => row.action === "人工输入处理受阻" && row.actorRaw === "human:wxy"));
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证人工预览等待状态提示")
    def test_change_preview_waiting_state_and_confirm_resume_wiring(self):
        js = self.js
        self.assertIn("修改预览已生成，请确认、补充或撤回。", js)
        self.assertIn("data-preview-id", js)
        self.assertIn("data-source-version", js)
        self.assertIn("data-source-hash", js)
        self.assertIn("activateChangeResume", js)
        self.assertIn("requestPayload.preview_id", js)
        self.assertIn("requestPayload.source_version", js)
        self.assertIn("requestPayload.source_hash", js)
        self.assertNotIn("已确认修改预览，等待阶段边界应用", js)
        start = js.index("function changePreviewWaitingBanner(")
        end = js.index("function changeRequestListHtml(", start)
        script = r"""
const assert = require("node:assert/strict");
const icon = () => "";
const esc = (value) => String(value ?? "");
let currentJob = { state: "awaiting_human", waiting_type: "change_preview",
  waiting_message: "修改预览已生成，请确认、补充或撤回。" };
const viewJob = () => currentJob;
""" + js[start:end] + r"""
const waitingHtml = changePreviewWaitingBanner();
assert.ok(waitingHtml.includes("修改预览已生成，请确认、补充或撤回。"));
currentJob = { state: "awaiting_human", waiting_type: "clarification" };
assert.equal(changePreviewWaitingBanner(), "");
currentJob = { state: "running" };
assert.equal(changePreviewWaitingBanner(), "");
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_new01_pending_list_grading(self):
        """NEW-01：阻断置顶高亮，非阻断默认折叠并可一键跳过。"""
        for token in ("is-blocking", "data-pending-optional", "data-skip-optional",
                      "一键跳过", "skipOptionalPending"):
            self.assertIn(token, self.js, f"NEW-01 缺少 {token}")
        self.assertIn("blockingItems", self.js)
        self.assertIn("optionalItems", self.js)

    def test_new07_pending_gate_queue(self):
        """NEW-07：待处理人工门排队数量要显示在顶栏。"""
        self.assertIn("pending_gate_count", self.js)
        self.assertIn("项排队", self.js)
        self.assertIn("处理完当前项自动切到下一项", self.js)

    def test_task_failed_reason_is_visible(self):
        """第 5 项：失败门要直显具体原因，泛化文案回退到最新证据输出。"""
        for token in ("failureReasonOf", "GENERIC_FAILURE", "stdout_tail", "失败原因"):
            self.assertIn(token, self.js, f"失败原因缺少 {token}")
        self.assertIn("taskById(wait.object_id)", self.js)

    def test_retry_shows_repair_state(self):
        """第 5 项：重试要有返修中状态，失败必须报错。"""
        for token in ("retryingTask", "正在返修", "retryError"):
            self.assertIn(token, self.js, f"返修状态缺少 {token}")

    def test_misleading_copy_fixed(self):
        """第 6 项：讨论未落盘显示统计中；code 任务写路径为空时提示默认落盘。"""
        self.assertIn("统计中 / 待汇总", self.js)
        self.assertIn("discussionStatsText", self.js)
        self.assertIn("默认按任务号落盘", self.js)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证失败原因提取")
    def test_failure_reason_fallback_runs(self):
        js = self.js
        start = js.index("const GENERIC_FAILURE")
        end = js.index("/* NEW-01：一键跳过非阻断待答")
        snippet = js[start:end]
        script = """
const assert = require("node:assert/strict");
""" + snippet + """
const task = { evidence: [{ stdout_tail: "CODEGEN_FAILED: CODE_TOO_LONG" }] };
assert.equal(failureReasonOf({ gate_type: "task_failed", reason: "" }, task), "CODEGEN_FAILED: CODE_TOO_LONG");
assert.equal(failureReasonOf({ gate_type: "task_failed", reason: "执行失败" }, task), "CODEGEN_FAILED: CODE_TOO_LONG");
assert.equal(failureReasonOf({ gate_type: "task_failed", reason: "语法错误：unexpected indent" }, task),
  "语法错误：unexpected indent");
const noEvidence = failureReasonOf({ gate_type: "task_failed", reason: "" }, { evidence: [] });
assert.ok(noEvidence.includes("未提供失败原因"));
console.log("ok");
"""
        # 用 UTF-8 字节喂给 node，避免 Windows 控制台编码把中文断言弄乱
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_w02_three_documents_and_signature(self):
        """W-02：讨论纪要 / 正式需求 / 快照分开呈现，签核要真实姓名并留痕。"""
        for token in ("需求三件套", "讨论纪要", "正式需求", "需求快照 JSON",
                      "artifact=proposal", "artifact=prd", "artifact=snapshot",
                      "artifact=spec-md", "artifact=spec-input", "if (confirmedBy) payload.confirmed_by = confirmedBy"):
            self.assertIn(token, self.js, f"W-02 三件套缺少 {token}")
        for token in ("确认人姓名", "rememberSignature", "signatureOf", "已签核"):
            self.assertIn(token, self.js, f"W-02 签核缺少 {token}")

    def test_w02_requirement_trace_view(self):
        """W-02：单需求反向追溯要一屏给出验收标准、设计决定、任务与证据。"""
        for token in ("requirementTrace", "单需求反向追溯", "data-trace-req", "traceSelect",
                      "验收标准", "设计决定", "任务与证据", "/api/spec/trace?"):
            self.assertIn(token, self.js, f"追溯缺少 {token}")

    def test_beta_manifest_and_acceptance_report(self):
        """Beta 入口：按 app_manifest.json 展示启动方式，并展示 T-ACC 体检单。"""
        for token in ("app_manifest.json", "acceptance_report.json", "loadBetaArtifacts",
                      "启动命令", "Beta 上手", "T-ACC 体检单", "app_type", "user_journeys"):
            self.assertIn(token, self.js, f"Beta 卡缺少 {token}")

    def test_beta_degrades_on_old_archives(self):
        """老存档缺 app_manifest / acceptance_report 时不报错。"""
        self.assertIn("优雅降级", self.js)
        self.assertIn("老存档或尚未跑 T-ACC", self.js)
        self.assertIn("定向返修单", self.js)
        self.assertIn("submitRepairRequest", self.js)

    def test_beta_control_fallback_replay_and_repair(self):
        source = self.js[self.js.index("async function loadBetaArtifacts"):
                         self.js.index("async function skipOptionalPending")]
        script = """
const assert = require("node:assert/strict");
let control = true, legacy = true, replay = false, modal, packet, reads = 0;
const S = {}, workspaceGeneration = 1, render = () => {}, fullReplay = () => replay;
const esc = String, icon = String, toast = () => {}, pollProgress = async () => {};
const tasks = () => [{task_id:"T1",status:"failed"}, {task_id:"T2",status:"done"}];
const openModal = x => modal = x;
const postJson = async (url, data) => { assert.equal(url,"/api/events"); packet = data; };
async function getJson(url) {
  reads++;
  if (url === "/api/tacc/report") {
    if (!control) throw new Error("404");
    return {report:{status:"failed"},pipeline:{attempt:2}};
  }
  if (url === "/api/workspace") return {files:legacy ? [{path:"acceptance_report.json"}] : []};
  assert.equal(url,"/api/file?path=acceptance_report.json");
  return {content:JSON.stringify({status:"passed"})};
}
""" + source + """
(async () => {
  await loadBetaArtifacts();
  assert.equal(reads,2);
  assert.equal(S.beta.report.status,"failed");
  assert.match(betaCard(), /第 2 次验收/);
  control = false;
  await loadBetaArtifacts(true);
  assert.equal(S.beta.report.status,"passed");
  legacy = false;
  await loadBetaArtifacts(true);
  assert.equal(S.beta.report,null);
  assert.equal(S.beta.error,"");
  replay = true;
  S.betaLoaded = false;
  const before = reads;
  for (let frame=0; frame<205; frame++) assert.match(betaCard(), /体检单未提供/);
  assert.equal(reads,before);
  replay = false;
  await submitRepairRequest();
  await modal.onOk("fix");
  assert.equal(packet.summary,"fix");
  assert.equal(packet.type,"change");
  assert.deepEqual(packet.reopen,["T1"]);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_old_interactions_preserved(self):
        """v2.4 要求保留：交付二次确认、交接跳秒、回放只读。"""
        for token in ("确认交付", "handoffElapsed", "dataset.mode", "SEQ_OUT_OF_RANGE"):
            self.assertIn(token, self.js, f"老交互被破坏：{token}")

    def test_spec_handoff_is_stepwise(self):
        """第 15 条：确认规格后必须分步可见，不能等 start-from-run 一次性返回才跳页。"""
        for token in ("handoffTrack", "handoffStrip", "规格已确认", "计划生成", "依赖分析", "等待审批"):
            self.assertIn(token, self.js, f"分步状态缺少 {token}")
        self.assertIn("handoffStrip()", self.js, "分步条要挂到阶段头，任何视图都能看到")
        for code in ("SPEC_HUMAN_REQUIRED", "SPEC_AUDIT_MISMATCH", "UPSTREAM_UNAVAILABLE"):
            self.assertIn(code, self.js, f"提交失败要按错误码提示：{code}")
    def test_plan_ops_carry_plan_reference(self):
        for token in ("plan_version", "return_to", "can_return_spec", "gate_type"):
            self.assertIn(token, self.js, f"计划审批缺少 {token}")

    def test_evidence_states_manual_and_codegen(self):
        """manual / codegen 一律 unverified：即使 exit_code=-1 也不能标成 failed（成员 3 的口径）。"""
        generated = self.js.index("if (isGeneratedEvidence(latest)) return \"unverified\";")
        failed = self.js.index("if (Number.isFinite(exit) && exit !== 0) return \"failed\";")
        self.assertLess(generated, failed, "生成类证据的判断必须排在 failed 之前")
        self.assertIn('command.startsWith("codegen")', self.js)
        self.assertNotIn('startsWith("codegen:")', self.js)
        # 证据徽标走统一判定，不再直接按 exit_code 红绿
        self.assertIn("evidenceRowState(e)", self.js)
        self.assertNotIn('Number(e.exit_code) === 0 ? "passed" : "failed"', self.js)

    def test_proxy_requests_bypass_system_proxy(self):
        """本机上游不能被 Windows 系统代理转发（否则 127.0.0.1 会 502）。"""
        self.assertIn("urllib.request.ProxyHandler({})", self.server)
        self.assertIn("_NO_PROXY_OPENER.open(", self.server)
        self.assertNotIn("urllib.request.urlopen(request", self.server)

    def test_discussion_pending_answers_are_actionable(self):
        """讨论暂停在人工这一步时，工作台必须能答复，而不只是显示「数据没保存」。"""
        for anchor in ("pendingHumanCard", "pendingHumanItems", "answerPendingItem",
                       "continueDiscussion", "data-answer-pending", "data-continue-discussion",
                       '"/api/job/answer"'):
            self.assertIn(anchor, self.js, f"工作台缺少待处理答复入口 {anchor}")
        # 阻断项与可选项要能区分，用户才知道哪些必须答
        self.assertIn("row.blocking", self.js)
        self.assertIn(".badge.blocking", self.css)
        self.assertIn(".badge.optional", self.css)

    def test_proxy_routes_cover_new_endpoints(self):
        for path in ("/api/job", "/api/spec/", "/api/graph/edit", "/api/replay",
                     "/api/summary", "/api/runs", "/api/run", "/api/events", "/api/progress"):
            self.assertIn(path, self.server, f"聚合代理缺少路由 {path}")
        self.assertIn("UPSTREAM_UNAVAILABLE", self.server)

    def test_proxy_routes_job_answer_to_requirements(self):
        """讨论答复走 /api/job/answer，按前缀匹配必须落到需求模块。"""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "visualization_server_under_test", ROOT / "modules" / "visualization" / "server.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        routes = module.ROUTES
        self.assertIn(("/api/tacc/report", "orchestrator"), routes)

        def resolve(path: str) -> str | None:
            for prefix, name in routes:
                if path == prefix or path.startswith(prefix):
                    return name
            return None

        for path in ("/api/job", "/api/job/answer", "/api/job/pause", "/api/job/resume",
                     "/api/job/resume_run", "/api/req/confirm_snapshot",
                     "/api/req/checkpoints", "/api/req/suggestions"):
            self.assertEqual(resolve(path), "requirements", f"{path} 没落到需求模块")

    def test_requirement_pending_shows_in_rail_and_todo_chip(self):
        """需求侧 awaiting_human 时：左栏讨论显示待答/阻断，顶栏芯片给出需求待答并点击跳到讨论。"""
        for token in ("reqPending", "reqBlocking", "awaitingAnswer",
                      "待答 ${reqPending.length} 项（阻断 ${reqBlocking} 项）",
                      "待处理：需求待答", "等待人工处理：${reqPending.length} 项待答"):
            self.assertIn(token, self.js, f"需求待答提示缺少 {token}")
        self.assertIn('if (reqPendingNow.length) { selectStage("discussion"); return; }', self.js)

    def test_download_binding_and_stale_page_prompt(self):
        """U01：下载请求携带工程/运行/修订绑定；非 2xx 时给出页面过期提示并同步上下文。"""
        for token in ("data-download-zip", "downloadBinding", "downloadUrl(",
                      "project_id", "run_id", "revision", "页面已过期",
                      "downloadWorkspaceZip", "handleDownloadFailure",
                      "syncProjectContext({ forceReload: true, silent: true })",
                      'downloadUrl("/api/file", { path })',
                      "data-download-hint", ".crdownload"):
            self.assertIn(token, self.js, f"下载绑定缺少 {token}")

    def test_acceptance_layers_card_and_blocking(self):
        """U03：五层验收状态分层展示；can_confirm=false 时禁止确认并列出阻断。"""
        for token in ("acceptanceLayersCard", "验收状态分层", "代码生成", "模块测试",
                      "T-ACC 独立验收（HTTP + 浏览器）", "最终语义评审", "是否允许确认交付",
                      "data-acceptance-layer", "交付被阻断", "禁止确认", "允许确认",
                      "可确认（未技术验收）", "确认按钮已禁用"):
            self.assertIn(token, self.js, f"验收分层缺少 {token}")
        self.assertIn("if (gate && gate.can_confirm === true)", self.js)
        self.assertIn("viewState()?.delivery_gate?.can_confirm !== true", self.js)
        self.assertIn("p.delivery_gate?.can_confirm ? \"\" : \"disabled\"", self.js)

    def test_tacc_evidence_route(self):
        """U03：可视化服务按白名单读取 T-ACC 证据（含浏览器截图）。"""
        for token in ("_tacc_evidence", "/api/tacc/evidence", "tacc-control",
                      "EVEDENCE_TYPE_UNSUPPORTED" if False else "EVIDENCE_TYPE_UNSUPPORTED",
                      "image/png"):
            self.assertIn(token, self.server, f"证据读取路由缺少 {token}")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证下载绑定与过期冲突处理")
    def test_download_binding_query_and_stale_conflict(self):
        """U01：下载 URL 携带 project_id/run_id/revision；409 过期响应给出提示并同步工程上下文。"""
        js = (Path(__file__).resolve().parents[1] / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8")
        start = js.index("/* U01：下载请求绑定当前工程")
        end = js.index("function closeFileView()")
        script = r"""
const assert = require("node:assert/strict");
const S = { activeProjectId: "prj_a", activeEpoch: 5, progressRun: "run_a" };
const state = { status: "delivery_pending", run_id: "run_a", instance_id: "inst_a",
  project_id: "prj_a", active_epoch: 5, revision: 7 };
const viewState = () => state;
const toasts = [];
const toast = (m, t) => toasts.push({ m, t });
const errorMessage = (e) => e.message;
let synced = 0;
const syncProjectContext = async () => { synced += 1; };
const fetchCalls = [];
let nextResponse = {
  ok: true, status: 200,
  headers: { get: () => 'attachment; filename="ideaflow-demo.zip"' },
  blob: async () => ({}),
  json: async () => ({}),
};
global.fetch = async (url) => { fetchCalls.push(url); return nextResponse; };
const setTimeout = (fn) => fn();
const document = {
  createElement: () => ({ click() {}, remove() {} }),
  body: { appendChild() {} },
};
const URL = { createObjectURL: () => "blob:x", revokeObjectURL: () => {} };
""" + js[start:end] + r"""
(async () => {
  // 1. 绑定参数：优先 progress.revision / project_id / run_id
  assert.equal(downloadBinding().project_id, "prj_a");
  assert.equal(downloadBinding().run_id, "run_a");
  assert.equal(downloadBinding().revision, "7");
  assert.equal(downloadUrl("/api/workspace/download"),
    "/api/workspace/download?project_id=prj_a&run_id=run_a&revision=7");
  assert.match(downloadUrl("/api/file", { path: "a b.txt" }),
    /\/api\/file\?project_id=prj_a&run_id=run_a&revision=7&path=a\+b\.txt$/);

  // 2. ZIP 下载走 fetch，成功时不弹错
  const ok = await downloadWorkspaceZip();
  assert.equal(ok, true);
  assert.ok(fetchCalls[0].startsWith("/api/workspace/download?project_id=prj_a"));
  assert.equal(toasts.length, 0);

  // 3. 409 过期：提示页面过期并触发工程上下文同步，而不是把错误页当文件下载
  nextResponse = { ok: false, status: 409, json: async () => ({
    error: { code: "PROJECT_CONTEXT_CHANGED", message: "活跃工程已改变" } }) };
  const ok2 = await downloadWorkspaceZip();
  assert.equal(ok2, false);
  assert.equal(synced, 1);
  assert.match(toasts[toasts.length - 1].m, /页面已过期/);
  assert.match(toasts[toasts.length - 1].m, /活跃工程已改变/);

  // 4. 单文件下载同样携带绑定；非 2xx 不抛未捕获异常
  nextResponse = { ok: true, status: 200, json: async () => ({ content: "hello" }) };
  await downloadWorkspaceFile("README.md");
  assert.ok(fetchCalls[fetchCalls.length - 1].includes("/api/file?"));
  assert.ok(fetchCalls[fetchCalls.length - 1].includes("path=README.md"));
  nextResponse = { ok: false, status: 404, json: async () => ({ error: "FILE_NOT_FOUND", message: "文件不存在" }) };
  await downloadWorkspaceFile("missing.txt");
  assert.match(toasts[toasts.length - 1].m, /下载失败/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证验收分层渲染")
    def test_acceptance_layers_render_states(self):
        """U03：分层卡片渲染失败阻断、可确认交付、等待人工门三种状态，并展示 T-ACC 截图证据。"""
        js = (Path(__file__).resolve().parents[1] / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8")
        start = js.index("function acceptanceLayersCard()")
        end = js.index("function deliveryStatStrip(")
        script = r"""
const assert = require("node:assert/strict");
const S = { mode: "live", betaLoaded: true };
let state = {};
const allTasks = [];
let review = null;
const viewState = () => state;
const tasks = () => allTasks;
const finalReviewOf = () => review;
const icon = () => "";
const esc = (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const fullReplay = () => false;
const loadBetaArtifacts = () => {};
""" + js[start:end] + r"""
const shot = "C:\\Projects\\IdeaFlow\\demo-tacc-control\\attempts\\attempt-01\\web\\screenshots\\home.png";
S.beta = {
  report: { status: "failed", exit_code: 1, checks: [{ status: "passed" }, { status: "failed" }],
    evidence: [{ kind: "web_evidence", path: "C:\\Projects\\IdeaFlow\\demo-tacc-control\\attempts\\attempt-01\\web\\web_evidence.json" },
               { kind: "home", path: shot }] },
  webEvidence: { runtime: { url: "http://127.0.0.1:8000/" }, screenshots: [shot], console_errors: ["x"] },
};
allTasks.push({ task_id: "T1", kind: "code", status: "done" },
              { task_id: "T2", kind: "code", status: "failed" },
              { task_id: "T1T", kind: "test", status: "done" },
              { task_id: "T2T", kind: "test", status: "pending" });
review = { verdict: "issues_found", findings: [{ id: "F1" }], summary: "验收证据不足" };
state = {
  waiting_on: null,
  delivery_gate: { can_confirm: false, reasons: ["T-ACC 尚未通过", "最终语义评审未通过"] },
};
const blocked = acceptanceLayersCard();
assert.match(blocked, /验收状态分层/);
assert.match(blocked, /data-acceptance-layer="code"/);
assert.match(blocked, /data-acceptance-layer="test"/);
assert.match(blocked, /data-acceptance-layer="tacc"/);
assert.match(blocked, /data-acceptance-layer="review"/);
assert.match(blocked, /data-acceptance-layer="delivery"/);
assert.match(blocked, /禁止确认/);
assert.match(blocked, /当前版本不允许确认交付/);
assert.match(blocked, /T-ACC 尚未通过/);
assert.match(blocked, /最终语义评审未通过/);
assert.match(blocked, /1\/2 个代码任务完成，失败：T2/);
assert.match(blocked, /1\/3 个测试任务完成|1\/2 个测试任务完成/);
assert.match(blocked, /T-ACC 独立验收（HTTP \+ 浏览器）/);
assert.match(blocked, /http:\/\/127\.0\.0\.1:8000\//);
assert.match(blocked, /控制台错误 1 条/);
assert.match(blocked, /浏览器截图：<\/b>1 张/);
assert.match(blocked, /\/api\/tacc\/evidence\?path=/);
assert.match(blocked, /home\.png/);
assert.match(blocked, /发现问题 · 发现 1 项/);

state = { waiting_on: null, delivery_gate: { can_confirm: true, technical_verified: true, reasons: [] } };
const passed = acceptanceLayersCard();
assert.match(passed, /允许确认/);
assert.match(passed, /均已通过，可以确认交付/);
assert.doesNotMatch(passed, /当前版本不允许确认交付/);

state = { waiting_on: null, delivery_gate: { can_confirm: true, technical_verified: false,
  reasons: ["历史任务或离线演示仅确认记录，不代表技术验收通过。"] } };
const mockOk = acceptanceLayersCard();
assert.match(mockOk, /可确认（未技术验收）/);
assert.match(mockOk, /历史任务或离线演示仅确认记录/);
assert.match(mockOk, /没有「技术验收通过」记录/);

state = { waiting_on: { gate_type: "plan_approval", object_id: "PLAN-X" },
  delivery_gate: { can_confirm: false, reasons: ["仍有未完成任务或人工门"] } };
allTasks.length = 0;
S.beta = null;
const waiting = acceptanceLayersCard();
assert.match(waiting, /等待人工门/);
assert.match(waiting, /当前等待人工门：plan_approval · PLAN-X/);
assert.match(waiting, /正常等待，不是卡死/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_imported_spec_and_execution_ui(self):
        self.assertIn('id="specBindingSummary"', self.html)
        css = (self.web / "app.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"#todoChip\s*\{[^}]*max-width")
        self.assertRegex(css, r"\.topbar \.chip[^{}]*\{[^}]*white-space: nowrap[^}]*text-overflow: ellipsis")
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {querySelector: key => nodes[key] ||= {
  dataset: {}, options: [], classList: {toggle() {}}, addEventListener() {}
}};
const location = {search: "", href: "http://localhost/"};
const window = {location};
""" + self.js.rsplit("init();", 1)[0] + r"""
const p = S.progress = {spec: {status:"confirmed", version:1}, plan_id:"PLAN-X", total:12,
  plan_review:{issues:[{severity:"minor"}]}, phase:"graph", status:"waiting_human",
  waiting_on:{gate_type:"plan_approval"}, generated_file_count:0, unverified_count:0,
  manual_placeholder_count:0, tasks:Array.from({length:12}, () => ({status:"pending"}))};
function stage(key) {
  return displayStages()[STAGE_INDEX[key]];
}
S.progress = {spec:p.spec};
assert.equal(stage("spec").state, "done");
S.progress = p;
assert.equal(stage("spec").state, "done");
assert.equal(stage("plan").state, "running");
p.phase = "execution";
p.waiting_on = {gate_type:"scaffold_failed", object_id:"PLAN-X", detail:"SCENARIO_REUSED <bad>\nline2"};
assert.equal(stage("plan").state, "done");
assert.equal(stage("plan").blocked, null);
assert.match(gateBanner(p.waiting_on), /SCENARIO_REUSED &lt;bad&gt;\nline2/);
assert.match(gateBanner({gate_type:"t_acc_failed",reason:"reason only"}), /reason only/);
S.events = ["plan_validated","human_gate_entered","scaffold_failed","human_gate_entered",
  "decision_recorded","human_gate_exited","scaffold_ready","t_acc_failed"].map((action,seq)=>({action,seq}));
assert.deepEqual(eventsForStage(S.events,"execution").map(e=>e.seq),[2,3,4,5,6,7]);
renderStageInspector("execution");
assert.match($("#inspector").innerHTML, /scaffold_failed/);
assert.equal(showExecutionRisk(),false);
p.tasks[0].status="done";
assert.equal(showExecutionRisk(),true);
p.tasks[0].status="pending";
renderTopbar();
assert.match($("#todoChip").title, /scaffold_failed.*PLAN-X/);
p.phase="delivery";
assert.equal(showExecutionRisk(),true);
p.generated_file_count=1;
assert.equal(showExecutionRisk(),false);
orchBackend="cli";
updateModelSummary();
assert.match($("#specBindingSummary").textContent,/CLI/);
orchBackend="api";
models.profiles=[{id:"m",name:"TestModel"}];
models.bindings.orchestrator={default:"m"};
updateModelSummary();
assert.match($("#specBindingSummary").textContent,/API.*TestModel/);
"""
        result = subprocess.run(["node", "-"], input=script.encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_spec_import_run_preserves_stage_progress_and_scaffold_gate_actions(self):
        """入口 2 直接导入规格启动编排后，左栏与阶段标题不得被洗白成未开始；scaffold_failed 需提供重试入口。"""
        self.assertIn(
            "if (!fullReplay() && !viewJob() && !viewRunDetail() && !p.spec && !p.total && !p.plan_id)",
            self.js,
        )
        self.assertIn('scaffold_failed: "execution"', self.js)
        self.assertIn('waitStage !== S.stage', self.js)
        self.assertIn('重试检查', self.js)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证讨论失败态与待答恢复态")
    def test_discussion_error_resuming_and_todo_chip_no_misleading_empty(self):
        """讨论阶段失败态与刚提交完待答问题的恢复态，不得误显「讨论数据没有被保存」；顶栏待处理芯片文案紧凑且宽度合理。"""
        self.assertIn("#todoChip { max-width: clamp(220px, 24vw, 380px); }", self.css)
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {querySelector: key => nodes[key] ||= {
  dataset: {}, options: [], classList: {toggle() {}}, addEventListener() {}
}};
const location = {search: "", href: "http://localhost/"};
const window = {location};
""" + self.js.rsplit("init();", 1)[0] + r"""
render = () => {};

// 1. 失败态：无 disc 时应渲染明确失败视图，包含失败原因、重试/新建按钮和已确认答复，不得出现「讨论数据没有被保存」
S.mode = "live";
S.progress = {};
S.runDetail = null;
S.jobResult = null;
S.job = {
  id: "job-err-1",
  state: "error",
  error: { message: "模型调用超时：upstream timeout" },
  pending_questions: [],
  answered_questions: [
    { question_id: "Q-1", answer: "采用单页交互", actor: "human:web", created_at: "2026-01-01T00:00:00Z" }
  ],
};
const errHtml = pageDiscussion();
assert.doesNotMatch(errHtml, /讨论数据没有被保存/);
assert.doesNotMatch(errHtml, /旧版本需求模块/);
assert.match(errHtml, /需求分析失败/);
assert.match(errHtml, /模型调用超时：upstream timeout/);
assert.match(errHtml, /data-retry-job/);
assert.match(errHtml, /data-nr="idea"/);
assert.match(errHtml, /采用单页交互/);

// 2. 顶栏待处理芯片：在 awaiting_human 有 2 项阻断待答时展示紧凑文案，完整文案在 title
S.job = {
  id: "job-wait-1",
  state: "awaiting_human",
  state_version: 2,
  pending_questions: [
    { id: "Q-1", text: "问题1", blocking: true },
    { id: "Q-2", text: "问题2", blocking: true },
  ],
  answered_questions: [],
};
renderTopbar();
assert.equal($("#todoChip").hidden, false);
assert.equal($("#todoChip").textContent, "待处理：需求待答 2（阻断 2）");
assert.equal($("#todoChip").title, "待处理：需求待答 2 项（阻断 2 项）");

// 3. 提交最后一道待答问题后（markAnswerLocally + waiting_answers 空队列），不闪烁「讨论数据没有被保存」
markAnswerLocally("Q-1", "答复1");
assert.equal(S.job.state, "awaiting_human");
markAnswerLocally("Q-2", "答复2");
assert.equal(S.job.pending_questions.length, 0);
assert.equal(S.job.state, "running");
assert.equal(jobRunning(), true);
const resumingHtml = pageDiscussion();
assert.doesNotMatch(resumingHtml, /讨论数据没有被保存/);
assert.match(resumingHtml, /需求分析进行中/);
assert.match(resumingHtml, /答复2/);

// 后端短暂返回 waiting_answers + 空 pending_questions 时同样不误落入 stageEmpty
S.job = {
  id: "job-wait-1",
  state: "waiting_answers",
  pending_questions: [],
  answered_questions: [{ question_id: "Q-2", answer: "答复2" }],
};
assert.equal(jobRunning(), true);
const waitingEmptyHtml = pageDiscussion();
assert.doesNotMatch(waitingEmptyHtml, /讨论数据没有被保存/);
assert.match(waitingEmptyHtml, /需求分析进行中/);

// applyAnswerResult 收到后端仍标 awaiting_human 但 pending_questions 为空时，也切回 running
applyAnswerResult({ job: { state: "awaiting_human", pending_questions: [] } }, "Q-2", "答复2");
assert.equal(S.job.state, "running");
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 做语法检查")
    def test_app_js_parses(self):
        result = subprocess.run(["node", "--check", str(self.web / "app.js")],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证全景流程图回归")
    def test_panorama_entry2_spec_execution_edges_gates_and_navigation(self):
        """全景流程图回归：入口 2 ⑤ 规格不误标跳过、执行子图补齐环节且不误染红、人工门含任务与排队数、展开自动聚焦。"""
        js = self.js
        pan_start = js.index("const PAN_ROLE_META = [")
        pan_end = js.index("function portOf(", pan_start)
        pan_src = js[pan_start:pan_end]

        self.assertIn('S.overviewMode = "compact";', js)
        self.assertIn('.dot.skipped', self.css)
        self.assertIn('.pan-shape-diamond .pan-node-title', self.css)
        self.assertIn('.pan-edge-back-failed', self.css)

        script = r"""
const assert = require("node:assert/strict");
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
const GENERIC_FAILURE = /^(执行失败|任务失败|失败|执行失败，退出码非 0|command failed|failed)$/i;
const PAUSED_TEXT = "已暂停";
const S = {
  mode: "live",
  stage: "execution",
  view: "panorama",
  overviewMode: "compact",
  panZoom: "fit",
  panOffset: { x: 0, y: 0 },
  panAutoFocus: false,
  selected: null,
  handoffError: "",
  summary: null,
  beta: null,
  workspace: { files: Array.from({ length: 11 }, (_, i) => ({ path: `src/f${i}.py`, size: 100 })) },
  progress: {
    status: "waiting_human",
    phase: "execution",
    plan_id: "PLAN-E2",
    plan_version: 1,
    total: 6,
    done: 2,
    pending_gate_count: 4,
    spec: { spec_id: "SPEC-DEMO", version: 2, status: "confirmed", hash: "sha256:abc" },
    waiting_on: { gate_type: "task_failed", object_id: "T1T", reason: "pytest failed" },
    tasks: [
      { task_id: "T1", name: "核心引擎", kind: "code", status: "done", depends_on: [], design_refs: ["M1"], artifact_ids: ["A1"] },
      { task_id: "T2", name: "接口适配", kind: "code", status: "done", depends_on: ["T1"], design_refs: ["M2"], artifact_ids: ["A2"] },
      { task_id: "T1T", name: "核心测试", kind: "test", status: "failed", depends_on: ["T1"], repair_round: 3, max_retry: 3,
        evidence: [{ command: "pytest tests/test_core.py", exit_code: 1, stdout_tail: "AssertionError: expected 2" }] },
      { task_id: "T2T", name: "接口测试", kind: "test", status: "failed", depends_on: ["T2"], repair_round: 2, max_retry: 3,
        evidence: [{ command: "pytest tests/test_api.py", exit_code: 2, stdout_tail: "ImportError: missing mod" }] },
      { task_id: "T1R", name: "核心评审", kind: "review", status: "pending", depends_on: ["T1T"] },
      { task_id: "T2R", name: "接口评审", kind: "review", status: "pending", depends_on: ["T2T"] },
    ],
  },
  events: [
    { seq: 1, action: "scaffold_ready", detail: "ok" },
    { seq: 2, action: "task_dispatched", detail: "T1" },
  ],
};
const esc = s => String(s ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const $ = () => null;
const viewState = () => S.progress;
const getResult = () => ({});
const viewJob = () => null;
const viewRunDetail = () => null;
const viewEvents = () => S.events;
const tasks = () => S.progress.tasks;
const isTestTask = t => t.kind === "test";
const isReviewTask = t => t.kind === "review";
const graphTasks = () => tasks().filter(t => !isTestTask(t) && !isReviewTask(t));
const graphLayers = () => [["T1"], ["T2"]];
const graphEdges = () => [{ from: "T1", to: "T2", type: "force" }];
const taskById = id => tasks().find(t => t.task_id === id) || null;
const testsFor = id => tasks().filter(t => isTestTask(t) && (t.depends_on || []).includes(id));
const reviewsFor = id => tasks().filter(t => isReviewTask(t) && (t.depends_on || []).includes(id));
const currentSpecOf = () => null;
const delivery = () => null;
const boundModel = () => ({ model: "gpt-test" });
const specHumanGate = () => ({ state: "done", ready: false, audit: null, text: "已确认并提交" });
const progressStats = () => ({ pendingGates: S.progress.pending_gate_count });
const jobRunning = () => false;
const isPaused = () => false;
const isPlanReviewHandled = () => true;
const planReviewText = () => "已处理";
const escalationOf = () => null;
const discussionData = () => ({});
const discussionStatsText = () => "未提供";
const inspectAttrs = () => "";
const arrangementButtons = () => "";
const portOf = (_, fb) => fb;
const gateStage = gt => ({ plan_approval: "graph", task_failed: "execution", scaffold_failed: "execution", delivery_confirm: "delivery" }[gt] || "execution");
const isGeneratedEvidence = ev => !ev || ev.command === "manual" || String(ev.command || "").startsWith("codegen");
const latestEvidenceText = t => (t && t.evidence && t.evidence.length ? String(t.evidence[t.evidence.length - 1].stdout_tail || "") : "");
const failureReasonOf = (g, t) => String(g?.reason || latestEvidenceText(t) || "");
const computeStages = () => STAGES.map(st => ({
  ...st,
  state: st.key === "spec" ? "done" : (["plan", "graph"].includes(st.key) ? "done" : (st.key === "execution" ? "waiting" : "pending")),
  meta: st.key === "spec" ? "入口 2 已导入 · v2 · 已确认" : "ok",
}));
""" + pan_src + r"""
// 1. 入口 2：仅 ①~④ 跳过，⑤ 设计规格保持 done 且不显示 0 模块
const ctx = panContext();
assert.equal(ctx.entry2Active, true);
for (const k of ["discussion", "snapshot", "draft", "review"]) {
  assert.equal(ctx.stages[k].state, "skipped");
  assert.equal(ctx.stages[k].meta, "入口 2 跳过");
}
assert.equal(ctx.stages.spec.state, "done");
assert.match(ctx.stages.spec.meta, /入口 2 已导入.*v2.*已确认/);

const specSub = buildSubgraph("spec", ctx);
assert.doesNotMatch(specSub.svg, /0 模块/);
assert.match(specSub.svg, /入口 2 已导入/);
assert.match(specSub.svg, /data-node-id="spec-gate"[^>]*data-state="done"|data-state="done"[^>]*data-node-id="spec-gate"/);

// 2. 总览：⑤ 规格与硬门 1 为 done，阻塞人工门含任务 ID 与排队数
const compact = buildCompactOverview(ctx);
assert.match(compact.svg, /data-state="done" data-node-id="stage-spec"/);
assert.match(compact.svg, /data-state="done" data-node-id="gate-spec"/);
assert.match(compact.svg, /T1T · 共 4 项排队/);

// 3. 边状态着色：上游成功不染红，未开始不染红
assert.equal(panEdgeState("done", "failed"), "done");
assert.equal(panEdgeState("pending", "done"), "pending");
assert.equal(panEdgeState("failed", "pending"), "pending");
assert.equal(panEdgeState("failed", "waiting"), "failed");

// 4. 执行子图：含装配准备、T-ACC、人工门、定向自修、跨模块依赖，且产物落盘为 done 且无误染红叉
const execSub = buildSubgraph("execution", ctx);
assert.match(execSub.svg, /data-node-id="exec-scaffold"/);
assert.match(execSub.svg, /data-node-id="exec-tacc"/);
assert.match(execSub.svg, /data-node-id="exec-human-gate"/);
assert.match(execSub.svg, /T1T · 共 4 项排队/);
assert.match(execSub.svg, /data-state="done" data-node-id="exec-artifacts"/);
assert.match(execSub.svg, /11 份产物已落盘/);
assert.match(execSub.svg, /自修 3\/3 · exit=1/);
assert.match(execSub.svg, /data-flow="self-heal-T1"/);
assert.match(execSub.svg, /依赖 T1/);
assert.match(execSub.svg, /data-edge-dep="1"/);
assert.doesNotMatch(execSub.svg, /pan-edge-breaker/);

// 5. 全部展开自动定位到活跃/阻塞阶段（execution）
const expanded = buildExpandedOverview(ctx);
assert.equal(expanded.focusKey, "execution");
assert.ok(expanded.focusBox && expanded.focusBox.y > 0);
S.overviewMode = "expanded";
const html = panorama();
assert.match(html, /data-focus-stage="execution"/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证全景流程图第 9 轮打磨回归")
    def test_panorama_round9_scroll_preserve_failure_anchor_and_dev_error(self):
        """第 9 轮打磨回归：展开轮询保留滚动位置、阻断转人工从真实失败节点连出、Scaffold 防截断、失败代码节点展示报错摘要。"""
        js = self.js
        pan_start = js.index("const PAN_ROLE_META = [")
        pan_end = js.index("function portOf(", pan_start)
        pan_src = js[pan_start:pan_end]

        self.assertIn("capturePanScroll(host);", js)
        self.assertIn(".pan-node.pan-state-failed .pan-node-model", self.css)

        script = r"""
const assert = require("node:assert/strict");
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
const GENERIC_FAILURE = /^(执行失败|任务失败|失败|执行失败，退出码非 0|command failed|failed)$/i;
const PAUSED_TEXT = "已暂停";
const window = { addEventListener() {}, removeEventListener() {} };
const S = {
  mode: "live",
  stage: "execution",
  view: "panorama",
  overviewMode: "expanded",
  panZoom: "fit",
  panOffset: { x: 0, y: 0 },
  panAutoFocus: false,
  panScroll: null,
  selected: null,
  handoffError: "",
  summary: null,
  beta: null,
  workspace: { files: [{ path: "src/a.py", size: 42 }] },
  progress: {
    status: "waiting_human",
    phase: "execution",
    plan_id: "PLAN-R9",
    plan_version: 1,
    total: 8,
    done: 3,
    pending_gate_count: 2,
    spec: { spec_id: "SPEC-R9", version: 1, status: "confirmed", hash: "sha256:r9" },
    waiting_on: { gate_type: "task_failed", object_id: "T1T", reason: "pytest failed" },
    tasks: [
      { task_id: "T1", name: "核心引擎", kind: "code", status: "done", depends_on: [], artifact_ids: ["A1"] },
      { task_id: "T2", name: "存储模块", kind: "code", status: "done", depends_on: ["T1"], artifact_ids: ["A2"] },
      { task_id: "T3", name: "解析模块", kind: "code", status: "failed", depends_on: ["T1"],
        evidence: [{ command: "codegen", exit_code: 1, stdout_tail: "SyntaxError: invalid token" }] },
      { task_id: "T4", name: "接口适配", kind: "code", status: "failed", depends_on: ["T2"],
        last_error: "WEAK_TEST: assert True only" },
      { task_id: "T1T", name: "核心测试", kind: "test", status: "failed", depends_on: ["T1"], repair_round: 3, max_retry: 3,
        evidence: [{ command: "pytest tests/test_core.py", exit_code: 1, stdout_tail: "AssertionError: boom" }] },
      { task_id: "T2T", name: "存储测试", kind: "test", status: "done", depends_on: ["T2"] },
      { task_id: "T3T", name: "解析测试", kind: "test", status: "pending", depends_on: ["T3"] },
      { task_id: "T4T", name: "接口测试", kind: "test", status: "pending", depends_on: ["T4"] },
    ],
  },
  events: [{ seq: 1, action: "scaffold_ready", detail: "ok" }],
};
const esc = s => String(s ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const $ = () => null;
const viewState = () => S.progress;
const getResult = () => ({});
const viewJob = () => null;
const viewRunDetail = () => null;
const viewEvents = () => S.events;
const tasks = () => S.progress.tasks;
const isTestTask = t => t.kind === "test";
const isReviewTask = t => t.kind === "review";
const graphTasks = () => tasks().filter(t => !isTestTask(t) && !isReviewTask(t));
const graphLayers = () => [["T1"], ["T2", "T3"], ["T4"]];
const graphEdges = () => [{ from: "T1", to: "T2" }, { from: "T1", to: "T3" }, { from: "T2", to: "T4" }];
const taskById = id => tasks().find(t => t.task_id === id) || null;
const testsFor = id => tasks().filter(t => isTestTask(t) && (t.depends_on || []).includes(id));
const reviewsFor = id => tasks().filter(t => isReviewTask(t) && (t.depends_on || []).includes(id));
const currentSpecOf = () => null;
const delivery = () => null;
const boundModel = () => ({ model: "gpt-test" });
const specHumanGate = () => ({ state: "done", ready: false, audit: null, text: "已确认" });
const progressStats = () => ({ pendingGates: S.progress.pending_gate_count });
const jobRunning = () => false;
const isPaused = () => false;
const isPlanReviewHandled = () => true;
const planReviewText = () => "已处理";
const escalationOf = () => null;
const discussionData = () => ({});
const discussionStatsText = () => "未提供";
const inspectAttrs = () => "";
const arrangementButtons = () => "";
const portOf = (_, fb) => fb;
const gateStage = gt => ({ plan_approval: "graph", task_failed: "execution", scaffold_failed: "execution", delivery_confirm: "delivery" }[gt] || "execution");
const isGeneratedEvidence = ev => !ev || ev.command === "manual" || String(ev.command || "").startsWith("codegen");
const latestEvidenceText = t => (t && t.evidence && t.evidence.length ? String(t.evidence[t.evidence.length - 1].stdout_tail || "") : "");
const failureReasonOf = (g, t) => String(g?.reason || latestEvidenceText(t) || "");
const computeStages = () => STAGES.map(st => ({
  ...st,
  state: ["spec", "plan", "graph"].includes(st.key) ? "done" : (st.key === "execution" ? "waiting" : "pending"),
  meta: "ok",
}));
""" + pan_src + r"""
// 1. 「全部展开」轮询重绘保留 scrollLeft / scrollTop，仅首次切入或聚焦阶段变化时自动聚焦
function makeHost(mode, focusStage, fx, fy) {
  const canvas = {
    scrollLeft: 0,
    scrollTop: 0,
    clientWidth: 800,
    clientHeight: 500,
    dataset: { focusStage, focusX: String(fx), focusY: String(fy), focusW: "400", focusH: "260", scale: "1" },
    classList: { add() {}, remove() {} },
    addEventListener() {},
  };
  const stage = { style: {} };
  const shell = { dataset: { overviewMode: mode } };
  return {
    canvas,
    querySelector(sel) {
      if (sel === "#panCanvas") return canvas;
      if (sel === "#panStage") return stage;
      if (sel === ".pan-shell") return shell;
      return null;
    },
    querySelectorAll() { return []; },
  };
}

S.overviewMode = "expanded";
S.panAutoFocus = true;
S.panScroll = null;
const host1 = makeHost("expanded", "execution", 1200, 900);
bindPanorama(host1);
assert.equal(S.panAutoFocus, false);
assert.equal(host1.canvas.scrollLeft, 1000);
assert.equal(host1.canvas.scrollTop, 780);

// 模拟用户滚动 + 轮询重绘（同一 overviewMode & 同一 focusStage）：不得跳回 0
host1.canvas.scrollLeft = 640;
host1.canvas.scrollTop = 410;
capturePanScroll(host1);
const host2 = makeHost("expanded", "execution", 1200, 900);
bindPanorama(host2);
assert.equal(host2.canvas.scrollLeft, 640);
assert.equal(host2.canvas.scrollTop, 410);

// 聚焦阶段变化（execution -> delivery）：触发重新居中聚焦
capturePanScroll(host2);
const host3 = makeHost("expanded", "delivery", 2200, 900);
bindPanorama(host3);
assert.equal(host3.canvas.scrollLeft, 2000);
assert.equal(host3.canvas.scrollTop, 780);

// 2. 「⑧ 执行」子图：阻断转人工连线绑定到真实失败节点（优先 waiting_on.object_id，再回退首个 failed）
let execSub = buildSubgraph("execution", panContext());
assert.match(execSub.svg, /data-from="exec-T1-t"[^>]*d="M [^"]+"[^>]*\/>(<text[^>]*>阻断转人工<\/text>)/);
assert.doesNotMatch(execSub.svg, /data-from="exec-T4-t"/);

// 切换 waiting_on 到 T4：从 exec-T4 连出
S.progress.waiting_on = { gate_type: "task_failed", object_id: "T4", reason: "WEAK_TEST" };
execSub = buildSubgraph("execution", panContext());
assert.match(execSub.svg, /data-from="exec-T4"[^>]*\/>(<text[^>]*>阻断转人工<\/text>)/);

// 无 waiting_on 时回退到首个 failed 节点（把 T1T 改为 done、T3 改为 done，仅 T4 失败，T4T 待完成）
S.progress.waiting_on = null;
S.progress.tasks.find(t => t.task_id === "T1T").status = "done";
S.progress.tasks.find(t => t.task_id === "T3").status = "done";
execSub = buildSubgraph("execution", panContext());
assert.match(execSub.svg, /data-from="exec-T4"[^>]*\/>(<text[^>]*>阻断转人工<\/text>)/);
assert.doesNotMatch(execSub.svg, /data-from="exec-T4-t"/);

// scaffold_failed / t_acc_failed 分别从 exec-scaffold / exec-tacc 连出
S.progress.waiting_on = { gate_type: "scaffold_failed", object_id: "PLAN-R9" };
execSub = buildSubgraph("execution", panContext());
assert.match(execSub.svg, /data-from="exec-scaffold"[^>]*\/>(<text[^>]*>装配阻断转人工<\/text>)/);

S.progress.waiting_on = { gate_type: "t_acc_failed", object_id: "T-ACC" };
execSub = buildSubgraph("execution", panContext());
assert.match(execSub.svg, /data-from="exec-tacc"[^>]*\/>(<text[^>]*>验收转人工<\/text>)/);

// 3. 装配准备文案不截断 & 失败写代码节点展示报错摘要
S.progress.waiting_on = { gate_type: "task_failed", object_id: "T4", reason: "WEAK_TEST" };
S.progress.tasks.find(t => t.task_id === "T3").status = "failed";
execSub = buildSubgraph("execution", panContext());
assert.match(execSub.svg, /装配准备 · Scaffold/);
assert.doesNotMatch(execSub.svg, /Scaffol…/);
// T4 写代码节点展示 last_error 摘要（WEAK_TEST）
const t4Match = execSub.svg.match(/<g [^>]*data-node-id="exec-T4"[^>]*>.*?<\/g>/);
assert.ok(t4Match, "exec-T4 node should exist");
assert.match(t4Match[0], /pan-node-model[^>]*>WEAK_TEST/);
// T3 写代码节点无 last_error 时展示 evidence 报错摘要（SyntaxError）
const t3Match = execSub.svg.match(/<g [^>]*data-node-id="exec-T3"[^>]*>.*?<\/g>/);
assert.ok(t3Match, "exec-T3 node should exist");
assert.match(t3Match[0], /pan-node-model[^>]*>SyntaxError/);

// 空任务列表分支下装配准备标题同样不截断
S.progress.tasks = [];
const emptyExecSub = buildSubgraph("execution", panContext());
assert.match(emptyExecSub.svg, /装配准备 · Scaffold/);
assert.doesNotMatch(emptyExecSub.svg, /Scaffol…/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


class FixtureContractTest(unittest.TestCase):
    """夹具的 Progress 必须逐字段过契约，前端才不是照着「想象中的字段」写的。"""

    @classmethod
    def setUpClass(cls):
        try:
            import yaml
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("未安装 pyyaml")
        import progress_fixture as fixture

        cls.progress = fixture.Fixture().progress()
        openapi = yaml.safe_load((V2 / "openapi.yaml").read_text(encoding="utf-8"))
        schemas = {path.name: load_schema(path.name) for path in V2.glob("*.json")}
        schemas.update(openapi["components"]["schemas"])
        cls.schemas = schemas
        cls.by_file = schemas

    def validate(self, schema: dict, payload) -> list[str]:
        validator = Draft202012Validator(inline(schema, self.by_file))
        return [f"{list(error.absolute_path)} {error.message}"
                for error in sorted(validator.iter_errors(payload), key=str)]

    def test_progress_matches_contract(self):
        errors = self.validate(self.schemas["Progress"], self.progress)
        self.assertEqual([], errors)

    def test_tasks_carry_provenance_and_artifacts(self):
        for task in self.progress["tasks"]:
            errors = self.validate(self.schemas["TaskState"], task)
            self.assertEqual([], errors, task["task_id"])
        self.assertTrue(all(t["requirement_refs"] for t in self.progress["tasks"]))
        self.assertTrue(all(t["design_refs"] for t in self.progress["tasks"]))
        self.assertTrue(any(t.get("artifact_ids") for t in self.progress["tasks"]))

    def test_edges_pass_contract(self):
        for edge in self.progress["edges"]:
            self.assertEqual([], self.validate(self.schemas["Edge"], edge))

    def test_decisions_pass_contract(self):
        self.assertGreaterEqual(len(self.progress["decisions"]), 2)
        for row in self.progress["decisions"]:
            self.assertEqual([], self.validate(load_schema("decision.schema.json"), row))

    def test_delivery_pending_has_draft_delivery(self):
        self.assertEqual("delivery_pending", self.progress["status"])
        delivery = self.progress["delivery"]
        self.assertEqual("draft", delivery["status"])
        self.assertEqual([], self.validate(load_schema("delivery.schema.json"), delivery))
        self.assertEqual(len(self.progress["tasks"]), len(delivery["items"]))
        self.assertEqual("delivery_confirm", self.progress["waiting_on"]["gate_type"])

    def test_confirming_delivery_completes_instance(self):
        import progress_fixture as fixture

        fx = fixture.Fixture()
        fx.human_op({"type": "human_op", "action": "approve", "operator": "tester"})
        payload = fx.progress()
        self.assertEqual("completed", payload["status"])
        self.assertEqual("confirmed", payload["delivery"]["status"])
        self.assertEqual("human:tester", payload["delivery"]["decided_by"])
        self.assertIsNone(payload["waiting_on"])
        self.assertEqual([], self.validate(load_schema("delivery.schema.json"), payload["delivery"]))
        self.assertIn("delivery", [row["target_type"] for row in payload["decisions"]])

    def test_reject_requires_reason(self):
        import progress_fixture as fixture

        fx = fixture.Fixture()
        with self.assertRaises(ValueError):
            fx.human_op({"type": "human_op", "action": "reject", "operator": "tester"})



class FullReplayTest(unittest.TestCase):
    def test_full_replay_splices_sources_and_preserves_legacy_proxy(self):
        import importlib.util
        import threading
        from http.server import ThreadingHTTPServer
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.parse import parse_qs, urlsplit
        from urllib.request import build_opener, ProxyHandler

        loader = importlib.util.spec_from_file_location(
            "full_replay_server", ROOT / "modules/visualization/server.py")
        module = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(module)
        spec_ref = {"spec_id": "SPEC-1", "version": 1, "hash": "a" * 64}
        timestamp = "2026-12-09T07:00:00+00:00"
        req = [{"seq": seq, "ts": timestamp, "stage": stage, "action": action, "summary": action}
               for seq, (stage, action) in enumerate([("discussion", "run_created"),
                                                       ("spec", "spec_confirmed")])]
        orch = [{"seq": seq, "ts": timestamp, "object_type": kind, "action": action,
                 "detail": action, "object_id": object_id}
                for seq, kind, action, object_id in [(1, "instance", "created", "INST-1"),
                    (2, "decision", "decision_recorded", "D-1"),
                    (3, "delivery", "delivery_confirmed", "DEL-1")]]

        def upstream(method, url, payload=None, timeout=None):
            route = urlsplit(url)
            params = parse_qs(route.query)
            seq = int(params["seq"][0]) if "seq" in params else None
            if route.path == "/api/req/replay":
                if params.get("run_id") == ["unrelated"]:
                    return 200, {"frames": req, "total": len(req),
                                 "spec_ref": {**spec_ref, "hash": "b" * 64}}
                if params.get("run_id") != ["req-1"]:
                    return 200, {"frames": [], "total": 0}
                if seq is None:
                    return 200, {"frames": req, "total": len(req), "spec_ref": spec_ref}
                return 200, {**req[seq], "state": {"id": "req-1", "human_confirmed": seq == 1}}
            if route.path == "/api/progress":
                return 200, {"event_log": orch, "has_more": False, "plan_id": "PLAN-1",
                             "spec_ref": spec_ref, "decisions": [{"decision_id": "D-1",
                                                                  "action": "approve", "target_type": "plan"}]}
            if route.path == "/api/replay":
                return 200, {"state": {"total": seq, "spec_ref": spec_ref}, "edges": [], "at": timestamp}
            raise AssertionError(url)

        with ThreadingHTTPServer(("127.0.0.1", 0), module.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            opener = build_opener(ProxyHandler({}))

            def get(path):
                try:
                    with opener.open(f"http://127.0.0.1:{server.server_port}{path}", timeout=4) as response:
                        return response.status, json.load(response)
                except HTTPError as error:
                    with error:
                        return error.code, json.load(error)

            try:
                with patch.object(module, "_http_json", side_effect=upstream):
                    status, index = get("/api/full-replay/index?run_id=req-1")
                    self.assertEqual(status, 200)
                    self.assertEqual((index["total"], index["req_count"], index["orch_count"]), (6, 2, 4))
                    self.assertEqual([row["global_seq"] for row in index["frames"]], list(range(6)))
                    self.assertEqual(index["milestones"], {"spec_confirm": 1, "plan_approval": 4,
                                                           "delivery_confirm": 5})
                    frame = get("/api/full-replay?run_id=req-1&seq=0")[1]
                    self.assertEqual(frame["source"], "requirements")
                    self.assertEqual(frame["orch_state"]["total"], 0)
                    self.assertFalse(frame["req_state"]["human_confirmed"])
                    frame = get("/api/full-replay?run_id=req-1&seq=5")[1]
                    self.assertEqual(frame["orch_state"]["total"], 3)
                    self.assertTrue(frame["req_state"]["human_confirmed"])
                    for query in ("", "?run_id=old"):
                        index = get("/api/full-replay/index" + query)[1]
                        self.assertEqual(index["req_count"], 0)
                        self.assertEqual(index["total"], 4)
                    other = get("/api/full-replay/index?run_id=unrelated")[1]
                    self.assertEqual((other["req_count"], other["orch_count"]), (2, 0))
                    self.assertEqual(get("/api/full-replay?seq=4")[0], 400)
                    with patch.object(module.Handler, "_proxy", autospec=True) as proxy:
                        proxy.side_effect = lambda handler, method: handler._json(200, {"legacy": method})
                        self.assertEqual(get("/api/replay?seq=2"), (200, {"legacy": "GET"}))
            finally:
                server.shutdown()
                thread.join(timeout=4)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证回放状态")
    def test_full_replay_keeps_live_state_and_ignores_stale_frames(self):
        js = (ROOT / "modules/visualization/web/app.js").read_text(encoding="utf-8")
        start = js.index("async function enterReplay(")
        end = js.index("const tasks = ", start)
        script = """
const assert = require("node:assert/strict");
const progress = {instance_id: "live", total: 99};
const runDetail = {id: "req-1", spec: {status: "confirmed"}};
const S = {progress, runDetail, job: null, jobResult: null, mode: "live", events: [],
           stage: "execution", view: "stage", selected: null};
const STAGES = [{key: "discussion"}, {key: "execution"}];
const STAGE_INDEX = {discussion: 0, execution: 1};
let workspaceGeneration = 1;
const runIdOf = () => "req-1";
const document = {body: {dataset: {}}};
const $ = () => null;
const render = () => {};
const toast = () => {};
let release;
let delay = false;
const getJson = async url => {
  if (url.includes("/index")) return {total: 2, frames: [{stage:"discussion"}, {stage:"execution"}]};
  if (delay) await new Promise(resolve => { release = resolve; });
  return url.includes("seq=0") ? {source:"requirements", stage:"discussion",
    req_state:{id:"req-1", idea:"historic"}, orch_state:{total:0}, edges:[]}
    : {source:"orchestrator", stage:"execution", req_state:{id:"req-1"}, orch_state:{total:5}, edges:[]};
};
""" + js[start:end] + """
(async () => {
  await enterReplay(0);
  assert.equal(viewState().total, 0);
  assert.equal(S.stage, "discussion");
  assert.equal(getResult().idea, "historic");
  await enterReplay(1);
  assert.equal(viewState().total, 5);
  assert.equal(S.progress, progress);
  assert.equal(S.runDetail, runDetail);
  delay = true;
  const stale = enterReplay(0);
  await new Promise(setImmediate);
  exitReplay();
  release();
  await stale;
  assert.equal(S.mode, "live");
  assert.equal(S.stage, "execution");
  assert.equal(viewState(), progress);
  assert.equal(getResult(), runDetail);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_execution_refreshes_workspace_after_initial_load_and_narrow_topbar(self):
        js = (ROOT / "modules/visualization/web/app.js").read_text(encoding="utf-8")
        css = (ROOT / "modules/visualization/web/app.css").read_text(encoding="utf-8")
        self.assertIn('if (S.mode === "live" && !S.workspaceLoaded) loadWorkspace();', js)
        self.assertNotIn('if (S.mode === "live" && !S.workspace && !S.workspaceLoaded) loadWorkspace();', js)
        self.assertIn("S.lastWorkspaceKey = workspaceKey;", js)
        self.assertIn(".topbar-context { min-width: 200px; }", css)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证入口 1 CLI 模式逻辑")
    def test_entry1_cli_mode_unblocks_start_and_updates_summary(self):
        js = (ROOT / "modules/visualization/web/app.js").read_text(encoding="utf-8")
        health_start = js.index("async function loadHealth()")
        health_end = js.index("let summaryRequestGeneration", health_start)
        nr_start = js.index("function serverHasLlmConfig()")
        nr_end = js.index("async function refreshAfterStart()", nr_start)
        summary_start = js.index("function boundModel(")
        summary_end = js.index("async function refreshModels()", summary_start)
        script = """
const assert = require("node:assert/strict");
const S = { health: null, job: null, jobResult: null, runDetail: null, traceReq: "", traceResponse: null };
const NR = { jobId: "", tab: "idea", busy: false, fileRead: null };
let specHandoffBusy = false;
let orchBackend = "cli";
let models = { profiles: [], bindings: { requirements: {}, orchestrator: {} }, sync: {} };
const elements = new Map();
function $(sel) {
  if (!elements.has(sel)) {
    elements.set(sel, {
      value: "", checked: true, hidden: false, disabled: false, textContent: "",
      classList: { toggle() {} }, focus() {},
    });
  }
  return elements.get(sel);
}
const posted = [];
let healthResponse = { ok: true, orchestrator: { payload: { backend: "cli" } }, requirements: { payload: { llm_configured: false, cli_configured: true } } };
const getJson = async () => healthResponse;
const postJson = async (path, payload) => {
  posted.push({ path, payload });
  return { job_id: "job-cli-1" };
};
const postRawJson = async () => ({});
const viewState = () => ({ status: "created" });
const INSTANCE_LABEL = {};
const render = () => {};
const saveRunContext = () => {};
const selectStage = () => {};
const toast = () => {};
const loadJob = async () => {};
const location = { href: "http://127.0.0.1:8765/" };
const history = { replaceState() {} };
""" + js[health_start:health_end] + "\n" + js[nr_start:nr_end] + "\n" + js[summary_start:summary_end] + """
(async () => {
  // 1. 初始无 health 时，live 且无 API 配置应报错
  $("#nrIdea").value = "构建一个任务系统";
  $("#nrConfirmedBy").value = "张三";
  $("#nrLive").checked = true;
  await startNewRun();
  assert.equal($("#nrError").hidden, false);
  assert.match($("#nrError").textContent, /请在模型配置中心绑定需求模块的默认模型/);
  assert.equal(posted.length, 0);

  // 2. loadHealth 拉回 requirements.cli_configured=true（即使 orchBackend 未变），应刷新摘要显示 cli
  await loadHealth();
  assert.equal(reqHasCliConfig(), true);
  assert.equal(useReqCliBackend(true), true);
  assert.equal(useReqCliBackend(false), false);
  assert.match($("#bindingSummary").textContent, /需求默认：cli/);
  assert.match($("#bindingSummary").textContent, /编排默认：cli/);

  // 3. 纯 CLI 模式下点击开始应放行，并向 /api/generate 透传 backend: "cli"
  await startNewRun();
  assert.equal($("#nrError").hidden, true);
  assert.equal(posted.length, 1);
  assert.equal(posted[0].path, "/api/generate");
  assert.equal(posted[0].payload.backend, "cli");
  assert.equal(posted[0].payload.live, true);

  // 4. 若服务端有 llm_configured 但 orchBackend 为 cli 且未绑定模型，仍走 cli；若 orchBackend 为 api 则不走 cli
  S.health.requirements.payload.llm_configured = true;
  assert.equal(useReqCliBackend(true), true);
  orchBackend = "api";
  assert.equal(useReqCliBackend(true), false);

  // 5. 若绑定了需求模块默认模型，不走 cli 且摘要显示模型名
  orchBackend = "cli";
  models.profiles = [{ id: "p1", name: "GPT-Test" }];
  models.bindings.requirements = { default: "p1" };
  assert.equal(useReqCliBackend(true), false);
  updateModelSummary();
  assert.match($("#bindingSummary").textContent, /需求默认：GPT-Test/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


class WorkbenchFixesAndPanoramaRichnessTest(unittest.TestCase):
    """覆盖规格确认状态同步、过期 job_id 404 静默清理、对比表/三件套入口及全景流程图详实度。"""

    @classmethod
    def setUpClass(cls):
        cls.web = ROOT / "modules" / "visualization" / "web"
        cls.js = (cls.web / "app.js").read_text(encoding="utf-8")
        cls.css = (cls.web / "app.css").read_text(encoding="utf-8")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证规格确认同步与过期 job 404 清理")
    def test_spec_confirmed_sync_and_stale_job_404_cleanup(self):
        self.assertRegex(self.css, r"table\.tradeoff-grid\s*\{[^}]*table-layout:\s*fixed")
        self.assertIn(".gate-banner.confirmed", self.css)
        self.assertIn(".snapshot-pack-card", self.css)
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], classList: { toggle() {} }, addEventListener() {}
  },
  querySelectorAll: () => [],
};
const store = new Map();
const localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
};
const location = { href: "http://127.0.0.1:8765/", search: "" };
const history = {
  replaceState(_s, _t, url) {
    const u = typeof url === "string" ? new URL(url, "http://127.0.0.1:8765/") : url;
    location.href = u.toString();
    location.search = u.search;
  },
};
const window = { location, history };
""" + self.js.rsplit("init();", 1)[0] + r"""
render = () => {};
const toasts = [];
toast = (msg, tone) => toasts.push({ msg, tone });

(async () => {
  // 1. 规格已确认后：specHumanGate 为 done/ready=false，顶栏 #todoChip 隐藏，左栏不为待人工核对确认，规格页切为只读已确认横幅
  S.mode = "live";
  S.progress = {};
  S.job = { id: "job-c1", state: "done", confirmed_by: "林工" };
  S.jobResult = {
    run_id: "run-c1",
    files: { proposal: true, prd: true },
    snapshot: {
      snapshot_id: "REQSET-1",
      version: 1,
      confirmed_by: "林工",
      items: [{ id: "R-1", type: "requirement", text: "支持实时同步", priority: "must" }],
    },
    tradeoffs: {
      items: [{
        requirement_id: "R-1",
        requirement: "支持实时同步",
        a: { choice: "单页轮询", reason: "实现简单", cost_days: 2, satisfies: "full" },
        b: { choice: "WebSocket 推送", reason: "延迟更低", cost_days: 4, satisfies: "full" },
        delta_days: 2,
        summary: "A 方案更稳健",
      }],
    },
    audits: [{ spec_version: 1, passed: true, counts: { blocking: 0, major: 0, minor: 0 } }],
    spec: {
      spec_id: "SPEC-C1",
      version: 1,
      status: "confirmed",
      confirmed_by: "林工",
      confirmed_at: "2026-12-15T08:00:00Z",
      hash: "sha256:confirmed1",
      modules: [{ id: "M1", name: "核心引擎", estimate_days: 3, acceptance_items: ["ACC-1"] }],
    },
  };
  S.runDetail = { id: "run-c1", ...S.jobResult };

  const gate = specHumanGate();
  assert.equal(gate.state, "done");
  assert.equal(gate.ready, false);

  renderTopbar();
  assert.equal($("#todoChip").hidden, true);

  const specStage = displayStages()[STAGE_INDEX.spec];
  assert.equal(specStage.state, "done");
  assert.doesNotMatch(specStage.meta, /待人工核对确认/);

  const specHtml = pageSpec();
  assert.doesNotMatch(specHtml, /data-confirm-spec-handoff/);
  assert.match(specHtml, /data-spec-confirmed="1"/);
  assert.match(specHtml, /林工/);

  // 顶部 stageHead 不渲染已确认重复横幅
  assert.equal(specGateBanner(false), "");

  // 2. 方案草案对比表带固定列宽类名；需求快照页包含三件套快捷入口与跳转规格按钮
  const ttHtml = tradeoffTable(S.jobResult.tradeoffs);
  assert.match(ttHtml, /class="grid tradeoff-grid"/);
  assert.match(ttHtml, /class="col-topic"/);
  const snapHtml = pageSnapshot();
  assert.match(snapHtml, /需求三件套快捷入口/);
  assert.match(snapHtml, /proposal\.md/);
  assert.match(snapHtml, /正式需求 PRD/);
  assert.match(snapHtml, /需求快照 JSON/);
  assert.match(snapHtml, /data-stage="spec"/);

  // 3. 干净首页从 localStorage 恢复过期 job_id 时，遇到 404 自动静默清理，不报错也不继续轮询
  S.job = null;
  S.jobResult = null;
  S.runDetail = null;
  S.errors = {};
  toasts.length = 0;
  localStorage.setItem(RUN_CONTEXT_KEY, JSON.stringify({ jobId: "job-expired-404", runId: "", entry: "idea", at: Date.now() }));
  location.href = "http://127.0.0.1:8765/";
  location.search = "";

  const restored = restoreRunContext();
  assert.equal(restored, true);
  assert.equal(jobIdFromUrl(), "job-expired-404");

  let jobFetchCount = 0;
  globalThis.fetch = async (url) => {
    jobFetchCount++;
    return {
      ok: false,
      status: 404,
      headers: { get: () => "application/json" },
      text: async () => JSON.stringify({ error: { code: "NOT_FOUND", message: "job not found" } }),
    };
  };
  await loadJob(true);
  assert.equal(jobFetchCount, 1);
  assert.equal(jobIdFromUrl(), "");
  assert.equal(localStorage.getItem(RUN_CONTEXT_KEY), null);
  assert.equal(S.job, null);
  assert.equal(S.errors.job, null);
  assert.equal(toasts.length, 0);

  // 再次轮询 loadJob(false) 不会再触发 404 请求
  await loadJob(false);
  assert.equal(jobFetchCount, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证入口 1 全景流程图详实内容与下钻子图")
    def test_panorama_entry1_rich_cards_guide_and_subgraphs(self):
        js = self.js
        pan_start = js.index("const PAN_ROLE_META = [")
        pan_end = js.index("function portOf(", pan_start)
        pan_src = js[pan_start:pan_end]

        script = r"""
const assert = require("node:assert/strict");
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
const GENERIC_FAILURE = /^(执行失败|任务失败|失败)$/i;
const PAUSED_TEXT = "已暂停";
const S = {
  mode: "live",
  stage: "spec",
  view: "panorama",
  overviewMode: "compact",
  panZoom: "fit",
  panOffset: { x: 0, y: 0 },
  panAutoFocus: false,
  selected: null,
  handoffError: "",
  summary: null,
  beta: null,
  workspace: { files: [] },
  progress: {},
  events: [],
};
const sampleResult = {
  run_id: "run-e1-rich",
  files: { proposal: true, prd: true },
  snapshot: {
    snapshot_id: "REQSET-001",
    version: 1,
    confirmed_by: "林工",
    hash: "sha256:abcdef1234567890",
    items: [
      { id: "R-1", type: "requirement", text: "支持多角色并行讨论并生成共识纪要" },
      { id: "R-2", type: "requirement", text: "支持单需求反向追溯至代码与证据" },
      { id: "C-1", type: "constraint", text: "纯静态前端零外部构建依赖" },
    ],
  },
  features: {
    features: [
      { id: "F-1", name: "共识黑板", description: "多角色主张与异议记录" },
      { id: "F-2", name: "追溯视图", description: "需求到验收与任务的映射" },
    ],
  },
  drafts: [
    {
      group: "A", group_name: "交付优先", commit_days: 5, attempts: 0,
      summary: "复用现有静态架构快速闭环",
      decisions: [{ id: "D-1", choice: "直接扩展现有视图" }, { id: "D-2", choice: "保持零依赖" }],
    },
    {
      group: "B", group_name: "体验优先", commit_days: 8, attempts: 1,
      summary: "引入独立交互式画布与动画引擎",
      decisions: [{ id: "D-3", choice: "全新画布引擎" }],
    },
  ],
  tradeoffs: { items: [{ requirement_id: "R-1", delta_days: 3, summary: "A 方案更可控" }] },
  reviews: {
    verdict: { base_draft: "DRAFT-A", weighted: 2.94, reason: "A 方案交付风险更低且满足全部约束" },
    drafts: {
      A: { weighted: 2.94, disagreements: [{ id: "DG-1" }], criteria: [{ key: "fit" }, { key: "risk" }] },
      B: { weighted: 2.36, disagreements: [{ id: "DG-2" }, { id: "DG-3" }], criteria: [{ key: "fit" }, { key: "risk" }] },
    },
  },
  audits: [{ spec_version: 1, passed: true, counts: { blocking: 0, major: 0, minor: 0 } }],
  spec: {
    spec_id: "SPEC-001",
    version: 1,
    status: "confirmed",
    confirmed_by: "林工",
    base_draft: "DRAFT-A",
    commit_days: 5,
    modules: [
      { id: "M1", name: "共识引擎", estimate_days: 2, acceptance_items: ["ACC-1", "ACC-2"] },
      { id: "M2", name: "追溯视图", estimate_days: 3, acceptance_items: ["ACC-3"] },
    ],
  },
};
const sampleJob = {
  id: "job-e1-rich",
  state: "done",
  confirmed_by: "林工",
  pending_questions: [],
  answered_questions: [{ question_id: "Q-1", answer: "优先交付闭环" }],
  result: sampleResult,
};
const sampleDisc = {
  claims: [
    { id: "CLM-1", role: "ba", text: "核心路径需要 3 步内完成闭环" },
    { id: "CLM-2", role: "tech", text: "保持单文件静态托管" },
    { id: "CLM-3", role: "risk", text: "必须保留硬门人工签核" },
  ],
  objections: [{ id: "OBJ-1", role: "skeptic", text: "需防范工期膨胀" }],
  responses: [{ id: "RSP-1", objection: "OBJ-1" }],
  options: [{ id: "OPT-1" }, { id: "OPT-2" }],
  decisions: [{ id: "DEC-1" }],
  board: {
    consensus: { label: "已达成共识" },
    pseudo_check: { note: "无伪共识" },
  },
  matrix: {
    matrix: [{ cells: [{ stance: "agree" }, { stance: "agree" }, { stance: "conditional" }] }],
  },
  disc: { stages: [{ key: "clarify", done: true }, { key: "diverge", done: true }, { key: "guard", done: true }] },
};
const esc = s => String(s ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const $ = () => null;
const viewState = () => S.progress;
const getResult = () => sampleResult;
const viewJob = () => sampleJob;
const viewRunDetail = () => ({ id: "run-e1-rich", ...sampleResult });
const viewEvents = () => S.events;
const tasks = () => [];
const isTestTask = () => false;
const isReviewTask = () => false;
const graphTasks = () => [];
const graphLayers = () => [];
const graphEdges = () => [];
const taskById = () => null;
const testsFor = () => [];
const reviewsFor = () => [];
const currentSpecOf = () => sampleResult.spec;
const delivery = () => null;
const boundModel = () => ({ model: "gpt-test" });
const specHumanGate = () => ({ state: "done", ready: false, audit: sampleResult.audits[0], text: "规格已确认" });
const progressStats = () => ({ pendingGates: 0 });
const jobRunning = () => false;
const isPaused = () => false;
const isPlanReviewHandled = () => false;
const planReviewText = () => "";
const escalationOf = () => null;
const discussionData = () => sampleDisc;
const discussionStatsText = () => "统计中";
const inspectAttrs = (type, id) => `data-inspect-type="${esc(type)}" data-inspect-id="${esc(id)}"`;
const arrangementButtons = () => "";
const portOf = (_, fb) => fb;
const gateStage = () => "spec";
const isGeneratedEvidence = () => false;
const latestEvidenceText = () => "";
const failureReasonOf = () => "";
const computeStages = () => STAGES.map(st => ({
  ...st,
  state: ["discussion", "snapshot", "draft", "review", "spec"].includes(st.key) ? "done" : "pending",
  meta: "ok",
}));
""" + pan_src + r"""
const ctx = panContext();

// 1. 顶部流程引导与状态图例
const panHtml = panorama();
assert.match(panHtml, /pan-guide-bar/);
assert.match(panHtml, /需求产出阶段（1–5）/);
assert.match(panHtml, /硬门 1 规格确认/);
assert.match(panHtml, /编排交付阶段（6–9）/);
assert.match(panHtml, /已完成/);
assert.match(panHtml, /进行中/);
assert.match(panHtml, /待人工门/);
assert.match(panHtml, /未开始/);

// 2. 精简总览节点展示 5 个需求阶段真实数据摘要
const compact = buildCompactOverview(ctx);
assert.match(compact.svg, /3主张 · 1异议/);
assert.match(compact.svg, /REQSET 001 v1 · 2需\/1约/);
assert.match(compact.svg, /2项功能 · 确认：林工/);
assert.match(compact.svg, /A 5天 vs B 8天 · 推A/);
assert.match(compact.svg, /A 2\.94 vs B 2\.36 · 3分歧/);
assert.match(compact.svg, /v1 · 2模块 · 3验收 · 5天/);
assert.match(compact.svg, /阻断0 · 重要0 · 轻微0 · 已确认/);
assert.match(compact.svg, /已确认 · 林工/);

// 3. 全部展开模式分组头展示真实摘要
const expanded = buildExpandedOverview(ctx);
assert.match(expanded.svg, /A 2\.94 vs B 2\.36/);
assert.match(expanded.svg, /v1 · 2模块 · 3验收 · 5天/);

// 4. 5 个需求侧下钻子图内容详实且含检查器联动属性
for (const key of ["discussion", "snapshot", "draft", "review", "spec"]) {
  const sub = buildSubgraph(key, ctx);
  assert.ok(sub.svg.includes("data-inspect-type="), `${key} 子图缺少检查器联动属性`);
}
const discSub = buildSubgraph("discussion", ctx);
assert.match(discSub.svg, /人工澄清门/);
assert.match(discSub.svg, /2赞同 · 1有条件/);

const snapSub = buildSubgraph("snapshot", ctx);
assert.match(snapSub.svg, /功能清单 \(2 项\)/);
assert.match(snapSub.svg, /共识黑板、追溯视图/);
assert.match(snapSub.svg, /确认人：林工/);

const draftSub = buildSubgraph("draft", ctx);
assert.match(draftSub.svg, /5天 · 2条决策/);
assert.match(draftSub.svg, /复用现有静态架构快速闭环/);
assert.match(draftSub.svg, /1 项权衡 · 3 条决策/);

const revSub = buildSubgraph("review", ctx);
assert.match(revSub.svg, /A 2\.94 vs B 2\.36/);
assert.match(revSub.svg, /3 处分歧 · 2 个评审维度/);
assert.match(revSub.svg, /推荐基线：DRAFT-A/);

const specSub = buildSubgraph("spec", ctx);
assert.match(specSub.svg, /模块：共识引擎、追溯视图/);
assert.match(specSub.svg, /阻断 0 · 重要 0 · 轻微 0/);
assert.match(specSub.svg, /已确认 · 林工/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证全景收口修复与 ?run= 恢复态")
    def test_panorama_polish_gate1_inspector_and_run_restore(self):
        self.assertIn(".pan-node.pan-state-ready", self.css)
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", classList: { toggle() {} }, addEventListener() {}
  },
  querySelectorAll: () => [],
};
const store = new Map();
const localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
};
const location = { href: "http://127.0.0.1:8765/?run=run-disk-1", search: "?run=run-disk-1" };
const history = { replaceState() {} };
const window = { location, history };
""" + self.js.rsplit("init();", 1)[0] + r"""
render = () => {};

// 构造 ?run= 磁盘恢复态（无内存 /api/job，仅 S.runDetail）
S.mode = "live";
S.job = null;
S.jobResult = null;
S.progress = {};
S.events = [];
S.runDetail = {
  id: "run-disk-1",
  files: { proposal: true, prd: true },
  snapshot: {
    snapshot_id: "REQSET-009",
    version: 1,
    confirmed_by: "林工",
    hash: "sha256:snap1234567890abcdef",
    items: [
      { id: "R-1", type: "requirement", text: "功能需求 1" },
      { id: "R-2", type: "requirement", text: "功能需求 2" },
      { id: "C-1", type: "constraint", text: "约束 1" },
      { id: "O-1", type: "open", text: "待澄清 1" },
      { id: "O-2", type: "open", text: "待澄清 2" },
      { id: "O-3", type: "open", text: "待澄清 3" },
      { id: "O-4", type: "open", text: "待澄清 4" },
      { id: "O-5", type: "open", text: "待澄清 5" },
      { id: "O-6", type: "open", text: "待澄清 6" },
    ],
  },
  features: {
    features: Array.from({ length: 7 }, (_, i) => ({ id: `F-${i + 1}`, name: `功能${i + 1}` })),
  },
  drafts: [
    {
      group: "A", group_name: "稳健闭环", commit_days: 5, summary: "快速闭环",
      decisions: [{ id: "D-1", choice: "原生静态页面" }, { id: "D-2", choice: "最小变更" }],
    },
    {
      group: "B", group_name: "高扩展架构", commit_days: 9, summary: "插件化架构",
      decisions: [{ id: "D-3", choice: "微前端拆分" }],
    },
  ],
  tradeoffs: {
    items: [
      {
        requirement_id: "R-1", requirement: "状态同步",
        a: { choice: "轮询", reason: "简单", cost_days: 2, satisfies: "full" },
        b: { choice: "WebSocket", reason: "低延迟", cost_days: 4, satisfies: "full" },
        delta_days: 2, summary: "A 方案更稳健",
      },
      {
        requirement_id: "R-2", requirement: "画布渲染",
        a: { choice: "内联 SVG", reason: "零依赖", cost_days: 3, satisfies: "full" },
        b: { choice: "独立引擎", reason: "动画丰富", cost_days: 5, satisfies: "full" },
        delta_days: 2, summary: "SVG 易于维护",
      },
    ],
  },
  reviews: {
    verdict: { base_draft: "DRAFT-A", reason: "交付可控" },
    drafts: {
      A: { weighted: 2.91, disagreements: [{ id: "DG-1" }], criteria: [{ key: "fit" }] },
      B: { weighted: 2.40, disagreements: [{ id: "DG-2" }], criteria: [{ key: "fit" }] },
    },
  },
  audits: [{ spec_version: 1, passed: true, counts: { blocking: 0, major: 1, minor: 2 } }],
  spec: {
    spec_id: "SPEC-RUN1",
    version: 1,
    status: "confirmed",
    confirmed_by: "林工",
    confirmed_at: "2026-12-15T08:30:00Z",
    base_draft: "DRAFT-A",
    hash: "sha256:abcdef0123456789fedcba9876543210",
    modules: [{ id: "M1", name: "核心引擎", estimate_days: 3, acceptance_items: ["ACC-1"] }],
  },
};

const ctx = panContext();
const compact = buildCompactOverview(ctx);
const expanded = buildExpandedOverview(ctx);
const specSub = buildSubgraph("spec", ctx);
const planSub = buildSubgraph("plan", ctx);
const draftSub = buildSubgraph("draft", ctx);

// 1. 精简总览：入口 1 / ② 需求快照 / ④ 评审整合 & PRD 零截断且 sub2 与右下角「详情↗」严格分离
assert.match(compact.svg, />入口 1 · 一句话需求<\/text>/);
assert.match(compact.svg, />7项功能 · 6待澄清 · 确认：林工<\/text>/);
assert.match(compact.svg, />基线 DRAFT-A · PRD 已生成<\/text>/);

const snapNodeMatch = compact.svg.match(/<g[^>]*data-node-id="stage-snapshot"[^>]*>.*?<\/g><\/g>/);
assert.ok(snapNodeMatch, "应找到 stage-snapshot 节点");
const snapSub2Y = Number(snapNodeMatch[0].match(/class="pan-node-sub2"[^>]*y="(\d+)"/)[1]);
const snapActY = Number(snapNodeMatch[0].match(/data-open-stage="snapshot"[^>]*transform="translate\((\d+),(\d+)\)"/)[2]);
assert.ok(snapSub2Y + 8 <= snapActY, `快照 sub2(y=${snapSub2Y}) 应严格位于详情按钮(y=${snapActY})上方`);

const shortNode = panNode({
  x: 0, y: 0, w: 178, h: 72, shape: "doc", state: "done",
  title: "② 需求快照", sub: "REQSET 009 v1", sub2: "7项功能 · 6待澄清 · 确认：林工",
  openStage: "snapshot", nodeId: "short-snap",
});
assert.match(shortNode, /class="pan-node-sub2" x="10"[^>]*text-anchor="start"/);

// 2. 精简总览跨泳道连线（SHA-256 -> 任务计划）与下泳道标题完全分离、零穿字
const lowerLabelMatch = compact.svg.match(/<text class="pan-lane-label" x="(\d+)" y="(\d+)">编排交付阶段/);
assert.ok(lowerLabelMatch, "应找到下泳道标题");
const labelX = Number(lowerLabelMatch[1]);
const labelY = Number(lowerLabelMatch[2]);
const bridgePathMatch = compact.svg.match(/data-flow="hash-to-plan"[^>]*\sd="([^"]+)"/);
assert.ok(bridgePathMatch, "应找到 hash-to-plan 跨泳道连线");
const dStr = bridgePathMatch[1];
const horizMatch = dStr.match(/Q \d+ (\d+) \d+ \1 L (\d+) \1 Q (\d+) \1 \3 \d+ L \3 (\d+)/);
assert.ok(horizMatch, `桥接线应为圆角折线路径: ${dStr}`);
const turnY = Number(horizMatch[1]);
const dropX = Number(horizMatch[3]);
assert.ok(turnY <= labelY - 20, `折线水平段 y=${turnY} 应严格位于下泳道标题 y=${labelY} 上方`);
assert.ok(dropX + 60 <= labelX, `折线竖直段 x=${dropX} 应严格位于下泳道标题 x=${labelX} 左侧`);

// 3. 硬门 1 签核后（未交接编排器）：SHA-256 门禁文案与状态联动 + 硬门 1 点击检查器专属详情
assert.match(compact.svg, /data-state="ready" data-node-id="gate-sha256"[^>]*data-inspect-type="substep" data-inspect-id="plan-hash"/);
assert.match(compact.svg, /已签核 · 待编排交接/);
assert.doesNotMatch(compact.svg, /待规格签核交接/);
assert.match(expanded.svg, /data-state="ready" data-node-id="exp-sha256"/);
assert.match(expanded.svg, /已签核 · 待编排交接/);
assert.match(planSub.svg, /data-state="ready" data-node-id="plan-hash"/);
assert.match(planSub.svg, /已签核 · 待编排交接/);

assert.match(compact.svg, /data-node-id="gate-spec"[^>]*data-inspect-type="substep" data-inspect-id="spec-gate"/);
assert.doesNotMatch(compact.svg, /data-node-id="gate-spec"[^>]*data-jump=/);
assert.match(specSub.svg, /data-node-id="spec-gate"[^>]*data-inspect-type="substep" data-inspect-id="spec-gate"/);
assert.doesNotMatch(specSub.svg, /data-node-id="spec-gate"[^>]*data-jump=/);

renderContentInspector({ type: "substep", id: "spec-gate" });
const gateInsp = $("#inspector").innerHTML;
assert.match(gateInsp, /硬门 1 · 规格确认/);
assert.match(gateInsp, /SPEC-RUN1/);
assert.match(gateInsp, /v1/);
assert.match(gateInsp, /已确认/);
assert.match(gateInsp, /林工/);
assert.match(gateInsp, /2026-12-15 08:30:00/);
assert.match(gateInsp, /阻断 0 · 重要 1 · 轻微 2/);
assert.match(gateInsp, /sha256:abcdef0123456789…/);
assert.match(gateInsp, /已签核 · 待编排交接/);

// 已交接编排器（handedOff = true）：SHA-256 门禁保持 done 态与「需求模块 → 编排器 已通过」
S.progress = { spec: S.runDetail.spec, total: 3, done: 0, tasks: [] };
const ctxHanded = panContext();
const compactHanded = buildCompactOverview(ctxHanded);
const expandedHanded = buildExpandedOverview(ctxHanded);
assert.match(compactHanded.svg, /data-state="done" data-node-id="gate-sha256"/);
assert.match(compactHanded.svg, /需求模块 → 编排器 已通过/);
assert.match(expandedHanded.svg, /data-state="done" data-node-id="exp-sha256"/);
assert.match(expandedHanded.svg, /需求模块 → 编排器 已通过/);
S.progress = {};

// 4. ?run= 磁盘恢复态阶段检查器不误报「本次从规格入口进入，需求分析未参与」
renderStageInspector("discussion");
const restoredInsp = $("#inspector").innerHTML;
assert.match(restoredInsp, /已从运行目录恢复需求产物（\/api\/run）/);
assert.doesNotMatch(restoredInsp, /本次从规格入口进入，需求分析未参与/);

// 5. ?run= 恢复态草案 tradeoffs 在 pageDraft / 检查器 / 全景图（compact/draft子图/expanded）完整生效
const draftPageHtml = pageDraft();
assert.match(draftPageHtml, /A \/ B 权衡对比/);
assert.match(draftPageHtml, /A 方案更稳健/);
assert.match(draftPageHtml, /SVG 易于维护/);
assert.equal(ctx.facts.draft.tradeoffs.length, 2);
assert.match(compact.svg, /2项权衡/);
assert.match(draftSub.svg, /2 项权衡 · 3 条决策/);
assert.match(expanded.svg, /2 项权衡 · 3 条决策/);
renderContentInspector({ type: "draft", id: "all" });
assert.match($("#inspector").innerHTML, /A 方案更稳健/);

// 真正从入口 2 规格导入（无 job 且无 runDetail）时，仍保留原提示
S.runDetail = null;
S.progress = { spec: { spec_id: "SPEC-IMP", version: 1, status: "confirmed" }, total: 2, tasks: [] };
renderStageInspector("discussion");
assert.match($("#inspector").innerHTML, /本次从规格入口进入，需求分析未参与（无 \/api\/job）/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证错误遮罩与宽表滚动保护")
    def test_overlay_and_narrow_viewport_anti_clipping(self):
        """BUG-E1-06 及窄屏响应加固：错误遮罩卡片防裁切/换行，顶栏 CTA 不静默裁切，三栏与宽表窄屏受控。"""
        css = self.css
        # 1. .overlay / .overlay-card / .overlay-actions 防裁切与折行规则
        self.assertRegex(css, r"\.overlay\s*\{[^}]*padding:\s*12px[^}]*overflow:\s*auto[^}]*box-sizing:\s*border-box")
        self.assertRegex(
            css,
            r"\.overlay-card\s*\{[^}]*max-width:\s*min\(460px,\s*calc\(100%\s*-\s*24px\)\)[^}]*min-width:\s*0",
        )
        self.assertRegex(
            css,
            r"\.overlay-card\s*\{[^}]*max-height:\s*100%[^}]*overflow-y:\s*auto",
        )
        self.assertRegex(
            css,
            r"\.overlay-card\s*\{[^}]*overflow-wrap:\s*anywhere[^}]*word-break:\s*break-word",
        )
        self.assertRegex(css, r"\.overlay-actions\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertRegex(css, r"\.overlay-actions\s+\.btn\s*\{[^}]*white-space:\s*normal")

        # 2. 窄屏断点下缩小 --rail / --inspector，顶栏允许换行且右侧 CTA 不被静默裁切
        self.assertRegex(css, r"\.topbar-cta\s*\{[^}]*position:\s*sticky[^}]*right:\s*0")
        self.assertRegex(css, r"@media\s*\(max-width:\s*1080px\)\s*\{[\s\S]*--rail:\s*164px;\s*--inspector:\s*248px;")
        self.assertRegex(css, r"@media\s*\(max-width:\s*1080px\)\s*\{[\s\S]*\.topbar\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertRegex(css, r"@media\s*\(max-width:\s*960px\)\s*\{[\s\S]*--rail:\s*148px;\s*--inspector:\s*216px;")
        self.assertRegex(css, r"@media\s*\(max-width:\s*760px\)\s*\{[\s\S]*\.workbench\s*\{")

        # 2b. BUG-E1-11 极窄屏（<= 760px / <= 560px，含 390x844）：全视口固定遮罩、状态栏防横向溢出、运行下拉框防截断
        self.assertRegex(
            css,
            r"@media\s*\(max-width:\s*760px\)\s*\{[\s\S]*\.overlay\s*\{[^}]*position:\s*fixed[^}]*inset:\s*0[^}]*z-index:\s*60",
        )
        self.assertRegex(css, r"\.modal\s*\{[^}]*z-index:\s*70")
        self.assertRegex(
            css,
            r"grid-template-rows:\s*minmax\(var\(--topbar\),\s*auto\)\s+minmax\(0,\s*1fr\)\s+minmax\(var\(--statusbar\),\s*auto\)",
        )
        self.assertRegex(
            css,
            r"@media\s*\(max-width:\s*760px\)\s*\{[\s\S]*\.statusbar\s*\{[^}]*flex-wrap:\s*wrap[^}]*overflow-x:\s*hidden",
        )
        self.assertRegex(
            css,
            r"@media\s*\(max-width:\s*560px\)\s*\{[\s\S]*\.pickers\s*\{[^}]*flex-wrap:\s*wrap[\s\S]*\.picker\s+select\s*\{[^}]*max-width:\s*none",
        )

        # 3. 宽表滚动容器保护（.table-scroll / .stage-table-scroll）
        self.assertRegex(
            css,
            r"\.table-scroll,\s*\.stage-table-scroll\s*\{[^}]*max-width:\s*100%[^}]*min-width:\s*0[^}]*overflow-x:\s*auto",
        )

        # 4. Node 运行态断言：renderOverlay 长错误文案与宽表滚动容器包裹
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", textContent: "", hidden: false,
    classList: { toggle() {} }, addEventListener() {},
  },
  querySelectorAll: () => [],
};
const location = { href: "http://127.0.0.1:8765/", search: "" };
const window = { location };
""" + self.js.rsplit("init();", 1)[0] + r"""
S.mode = "live";
S.progress = {};
S.errors = {};
S.runDetail = null;
S.jobResult = null;
S.job = {
  id: "job-err-e1-06",
  state: "error",
  error: { message: "内部整理未完成：4 项（Q-013、Q-015、Q-018、Q-021）未收敛。" },
};
renderOverlay();
assert.equal($("#overlay").hidden, false);
assert.equal($("#overlay").dataset.kind, "error");
assert.equal($("#overlayTitle").textContent, "需求分析失败");
assert.match($("#overlayText").textContent, /内部整理未完成：4 项（Q-013、Q-015、Q-018、Q-021）未收敛。可以点重试/);
assert.doesNotMatch($("#overlayText").textContent, /。。/);
assert.equal($("#overlayRetry").hidden, false);
assert.equal($("#overlayNewRun").hidden, false);

// 宽表均具备 .stage-table-scroll 横向滚动保护
const tradeoffHtml = tradeoffTable({
  items: [{ requirement_id: "R-1", requirement: "宽表测试", a: { choice: "A" }, b: { choice: "B" }, delta_days: 1, summary: "权衡" }],
});
assert.match(tradeoffHtml, /^<div class="stage-table-scroll"><table class="grid tradeoff-grid">/);
const gateWaitHtml = gateWaitTable([
  { gate_type: "plan_approval", object_id: "PLAN-1", actor: "human:tester", entered_at: "2026-12-15T00:00:00Z", exited_at: "2026-12-15T00:01:00Z", seconds: 60 },
]);
assert.match(gateWaitHtml, /^<div class="stage-table-scroll"><table class="grid gate-waits-table">/);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证规格已确认未提交与待人工决策置顶")
    def test_confirmed_spec_unsubmitted_handoff_and_escalation_priority(self):
        """P0 #4 & P2 #9：规格 confirmed 但未提交编排器可一键提交；存在 escalation 时待人工决策置顶且自审查编辑按钮弱化。"""
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", textContent: "", hidden: false,
    classList: { toggle() {} }, addEventListener() {},
  },
  querySelectorAll: () => [],
};
const location = { href: "http://127.0.0.1:8765/", search: "" };
const window = { location };
const store = new Map();
const localStorage = {
  getItem: key => (store.has(key) ? store.get(key) : null),
  setItem: (key, val) => store.set(key, String(val)),
  removeItem: key => store.delete(key),
};
const fetchedUrls = [];
const fetch = async url => {
  fetchedUrls.push(url);
  return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };
};
""" + self.js.rsplit("init();", 1)[0] + r"""
render = () => {};
const toasts = [];
toast = (msg, tone) => toasts.push({ msg, tone });
const selectedStages = [];
selectStage = stage => selectedStages.push(stage);
pollProgress = async () => {
  S.progress = {
    instance_id: "INST-NEW-1",
    plan_id: "PLAN-NEW-1",
    plan_version: 1,
    total: 3,
    spec: S.jobResult.spec,
    waiting_on: { gate_type: "plan_approval", object_id: "PLAN-NEW-1" },
  };
};

(async () => {
  // 1. [P0 #4] 规格已 confirmed（例如点完 A/B/C 自动复审后产出 v3），但编排器尚未启动（submitted=false）
  S.mode = "live";
  S.progress = {};
  S.job = { id: "job-v3", state: "done", live: false };
  S.jobResult = {
    run_id: "run-v3",
    audits: [{ spec_version: 3, passed: true, counts: { blocking: 0, major: 0, minor: 0 }, issues: [] }],
    spec: {
      spec_id: "SPEC-V3",
      version: 3,
      status: "confirmed",
      confirmed_by: "human:web",
      confirmed_at: "2026-12-16T10:00:00Z",
      hash: "sha256:v3hash",
      architecture: "模块化分层架构",
      modules: [{ id: "M1", name: "核心模块", estimate_days: 2, acceptance_items: ["ACC-1"] }],
    },
  };
  S.runDetail = { id: "run-v3", ...S.jobResult };

  const gateBefore = specHumanGate();
  assert.equal(gateBefore.state, "done");
  assert.equal(gateBefore.ready, false);
  assert.equal(gateBefore.submitted, false);
  assert.equal(gateBefore.canSubmit, true);

  const specHtmlBefore = pageSpec();
  assert.match(specHtmlBefore, /data-spec-confirmed="1"/);
  assert.match(specHtmlBefore, /data-submit-confirmed-spec/);
  assert.match(specHtmlBefore, /提交编排器 · 生成任务计划/);
  assert.match(stageActions("spec"), /data-submit-confirmed-spec/);
  assert.match(specGateBanner(true), /data-submit-confirmed-spec/);

  // 一键触发提交编排器：直连 /api/start-from-run，无需弹窗签字，完成后切至 plan 页
  await submitConfirmedSpecToOrchestrator();
  assert.equal(fetchedUrls.length, 1);
  assert.match(fetchedUrls[0], /^\/api\/start-from-run\?run_id=run-v3&codegen=off$/);
  assert.deepEqual(selectedStages, ["plan"]);

  // 已提交编排器后，收起按钮并显示「已确认并提交」
  handoffTrack = null;
  const gateAfter = specHumanGate();
  assert.equal(gateAfter.state, "done");
  assert.equal(gateAfter.submitted, true);
  assert.equal(gateAfter.canSubmit, false);
  const specHtmlAfter = pageSpec();
  assert.doesNotMatch(specHtmlAfter, /data-submit-confirmed-spec/);
  assert.match(specHtmlAfter, /已确认并提交/);
  assert.doesNotMatch(stageActions("spec"), /data-submit-confirmed-spec/);

  // 2. [P2 #9] 存在 escalation 时：待人工决策置顶于自审查明细上方，明细含提示且编辑按钮弱化
  S.progress = {};
  S.jobResult = {
    run_id: "run-esc",
    audits: [{
      spec_version: 2,
      passed: false,
      counts: { blocking: 1, major: 0, minor: 0 },
      issues: [{
        id: "ISS-1",
        type: "SCHEDULE_CONFLICT",
        label: "工期冲突",
        severity: "blocking",
        message: "工期超出约束 C-03",
        constraint_ids: ["C-03"],
      }],
    }],
    spec: {
      spec_id: "SPEC-ESC",
      version: 2,
      status: "awaiting_human",
      architecture: "分层架构",
      modules: [{ id: "M1", name: "模块 A", estimate_days: 5, acceptance_items: ["ACC-1"] }],
      escalation: {
        id: "HUMAN-Q-1",
        type: "SCHEDULE_CONFLICT",
        question: "预计工期超出上限，请选择方案",
        recommended: "A",
        options: [
          { key: "A", label: "按期交付 MVP" },
          { key: "B", label: "延期交付全量" },
        ],
      },
    },
  };
  S.runDetail = { id: "run-esc", ...S.jobResult };

  const escSpecHtml = pageSpec();
  const escIdx = escSpecHtml.indexOf("待人工决策");
  const auditIdx = escSpecHtml.indexOf("自审查明细");
  assert.ok(escIdx > 0 && auditIdx > 0, "页面应同时包含待人工决策与自审查明细");
  assert.ok(escIdx < auditIdx, `待人工决策(${escIdx})应置顶于自审查明细(${auditIdx})上方`);
  assert.match(escSpecHtml, /建议优先使用上方「待人工决策」一键方案/);
  assert.match(escSpecHtml, /class="btn ghost small audit-edit-subtle" data-edit-item="C-03"/);

  // 无 escalation 时不显示该提示且不添加弱化类
  S.jobResult.spec.escalation = null;
  S.runDetail.spec.escalation = null;
  const noEscAuditHtml = auditDetails({ collapsible: true });
  assert.doesNotMatch(noEscAuditHtml, /建议优先使用上方「待人工决策」一键方案/);
  assert.doesNotMatch(noEscAuditHtml, /audit-edit-subtle/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_desktop_1280_overflow_and_narrow_390_space_css(self):
        """P2 #10：1280×900 状态栏与检查器防溢出，390×844 窄屏为规格正文保留充足可视滚动高度。"""
        css = self.css
        # 1. 底部 .statusbar 支持折行与省略，防止最右侧 #sbSync 被裁切
        self.assertRegex(css, r"\.statusbar\s*\{[^}]*flex-wrap:\s*wrap[^}]*overflow-x:\s*hidden")
        self.assertRegex(css, r"\.statusbar\s*>\s*span\s*\{[^}]*min-width:\s*0[^}]*text-overflow:\s*ellipsis")
        self.assertRegex(css, r"\.statusbar\s*>\s*#sbSync\s*\{[^}]*flex:\s*0\s+0\s+auto")
        # 2. 右侧 .inspector 长无空格字符串强制折行且禁用横向滚动条
        self.assertRegex(
            css,
            r"\.inspector\s*\{[^}]*overflow-x:\s*hidden[^}]*overflow-wrap:\s*anywhere[^}]*word-break:\s*break-word",
        )
        self.assertRegex(css, r"\.insp-kv\s*\{[^}]*minmax\(0,\s*1fr\)")
        self.assertRegex(css, r"\.insp-sub\s*\{[^}]*overflow-wrap:\s*anywhere[^}]*word-break:\s*break-word")
        self.assertRegex(css, r"\.inspect-fields\s+dd\s*\{[^}]*overflow-wrap:\s*anywhere[^}]*word-break:\s*break-word")
        # 3. <= 760px / <= 560px（含 390×844）收紧固定区并保留中间可视滚动高度
        self.assertRegex(css, r"@media\s*\(max-width:\s*760px\)\s*\{[\s\S]*\.viewport\s*\{[^}]*min-height:\s*280px")
        self.assertRegex(css, r"@media\s*\(max-width:\s*560px\)\s*\{[\s\S]*\.viewport\s*\{[^}]*min-height:\s*300px")
        # 4. P2 #9 弱化编辑按钮与提示样式存在
        self.assertIn(".audit-escalation-hint", css)
        self.assertIn(".btn.audit-edit-subtle", css)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证 CLI Bot 模型配置中心")
    def test_cli_bot_model_center_presets_probe_bindings_and_sync(self):
        """模型配置中心：支持 CLI Bot 卡片渲染、快捷预设新增、角色自由绑定、CLI 探针参数与同步反馈。"""
        html = (self.web / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-model-step="1">第一步 · 管理 API 与 CLI Bot</button>', html)
        self.assertIn(".profile-kind-badge.kind-cli", self.css)
        self.assertIn(".profile-row-cli", self.css)

        js = self.js
        start = js.index("const modelRoles = {")
        end = js.index("/* =====================================================================\n   精细全景流程图", start)
        if end < 0:
            end = js.index("const PAN_ROLE_META", start)
        snippet = js[start:end]

        script = r"""
const assert = require("node:assert/strict");
const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const S = { mode: "live" };
const reqHasCliConfig = () => false;
const errorMessage = (e) => e.message;
const render = () => {};
const toasts = [];
const toast = (msg, tone) => toasts.push({ msg, tone });
const posted = [];
let nextTestResp = { ok: true, latency_ms: 42, model: "gemini-4-hydrogen-medium", reply: "已就绪 · agy (1.2.3)", error: "" };
let nextSaveResp = null;

function makeNode(extra = {}) {
  return {
    value: "",
    textContent: "",
    innerHTML: "",
    hidden: false,
    disabled: false,
    dataset: {},
    classes: new Set(),
    classList: {
      toggle(cls, force) {
        if (force === undefined) {
          if (this._set.has(cls)) this._set.delete(cls);
          else this._set.add(cls);
        } else if (force) this._set.add(cls);
        else this._set.delete(cls);
      },
      contains(cls) { return this._set.has(cls); },
    },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    replaceChildren() { this.innerHTML = ""; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    setCustomValidity() {},
    ...extra,
  };
}
function initNode(extra = {}) { const n = makeNode(extra); n.classList._set = n.classes; return n; }

const dom = new Map();
function $(sel) {
  if (!dom.has(sel)) dom.set(sel, initNode());
  return dom.get(sel);
}

// 轻量模拟 #modelsPanel，在 renderModelPanel() 写入 innerHTML 后解析卡片与控件句柄
let panelState = { rows: [], presets: [], selects: [] };
function buildPanelSim(panel) {
  const html = panel.innerHTML;
  panelState = { rows: [], presets: [], selects: [] };

  // 解析 preset 按钮
  for (const m of html.matchAll(/data-cli-preset="([^"]+)"/g)) {
    panelState.presets.push(initNode({ dataset: { cliPreset: m[1] } }));
  }
  // 解析 Step 1 profile 行
  for (const m of html.matchAll(/<section class="([^"]*profile-row[^"]*)" data-profile="(\d+)" data-profile-mode="(cli|api)">([\s\S]*?)<\/section>/g)) {
    const [, cls, idx, mode, body] = m;
    const out = initNode({ textContent: "" });
    const probeBtn = initNode();
    const removeBtn = initNode();
    const discoverBtn = initNode();
    const cliDiscoverBtn = initNode();
    const picker = initNode({ hidden: true });
    const inputs = [];
    for (const im of body.matchAll(/data-field="([^"]+)"/g)) {
      inputs.push(initNode({ dataset: { field: im[1] } }));
    }
    const cliFields = [];
    for (const cm of body.matchAll(/data-cli-field="([^"]+)"/g)) {
      cliFields.push(initNode({ dataset: { cliField: cm[1] } }));
    }
    const row = initNode({
      className: cls,
      dataset: { profile: idx, profileMode: mode },
      innerHTML: body,
      _out: out,
      _probe: probeBtn,
      _remove: removeBtn,
      _discover: discoverBtn,
      _cliDiscover: cliDiscoverBtn,
      _picker: picker,
      _inputs: inputs,
      _cliFields: cliFields,
      querySelector(sel) {
        if (sel === ".probe-result") return out;
        if (sel === ".probe") return probeBtn;
        if (sel === ".remove") return removeBtn;
        if (sel === ".discover") return discoverBtn;
        if (sel === ".cli-discover") return cliDiscoverBtn;
        if (sel === ".model-picker") return picker;
        if (sel === 'input[data-field="model"]') return inputs.find(x => x.dataset.field === "model") || initNode();
        if (sel === 'input[data-cli-field="model"]') return cliFields.find(x => x.dataset.cliField === "model") || initNode();
        return null;
      },
      querySelectorAll(sel) {
        if (sel === "input[data-field]") return inputs;
        if (sel === "input") return inputs;
        if (sel === "[data-cli-field]") return cliFields;
        return [];
      },
    });
    panelState.rows.push(row);
  }
  // 解析 Step 2 角色下拉
  for (const m of html.matchAll(/<select data-module="([^"]+)" data-role="([^"]+)">([\s\S]*?)<\/select>/g)) {
    panelState.selects.push(initNode({ dataset: { module: m[1], role: m[2] }, innerHTML: m[3] }));
  }
  // 注入动态按钮到 dom
  if (html.includes('id="addProfile"')) dom.set("#addProfile", initNode());
  if (html.includes('id="addCliProfile"')) dom.set("#addCliProfile", initNode());
  if (html.includes('id="orchBackend"')) dom.set("#orchBackend", initNode());
  if (html.includes('id="bulkProfile"')) dom.set("#bulkProfile", initNode());
  if (html.includes('id="applyBulk"')) dom.set("#applyBulk", initNode());
}

const modelsPanel = initNode();
Object.defineProperty(modelsPanel, "innerHTML", {
  get() { return this._html || ""; },
  set(v) { this._html = v; buildPanelSim(this); },
});
modelsPanel.querySelectorAll = (sel) => {
  if (sel === "[data-profile]") return panelState.rows;
  if (sel === "[data-cli-preset]") return panelState.presets;
  if (sel === "[data-module]") return panelState.selects;
  return [];
};
dom.set("#modelsPanel", modelsPanel);

const step1Btn = initNode({ dataset: { modelStep: "1" } });
const step2Btn = initNode({ dataset: { modelStep: "2" } });
const modelsDialog = initNode({
  querySelectorAll(sel) { return sel === "[data-model-step]" ? [step1Btn, step2Btn] : []; },
  querySelector() { return null; },
});
dom.set("#modelsDialog", modelsDialog);

const getJson = async (url) => {
  if (url === "/api/llm/config") {
    return {
      profiles: [
        { id: "p-api-1", name: "DeepSeek", model: "deepseek-chat", base_url: "https://api.deepseek.com/v1", timeout: 120, extra_body: {}, has_key: true, api_key_masked: "sk-***" },
        {
          id: "cli-agy",
          name: "Antigravity (agy)",
          mode: "cli",
          cli_config: {
            command: ["agy", "--fast"],
            protocol: "agy-jsonl",
            model: "gemini-4-hydrogen-medium",
            timeout_seconds: 180,
            max_retries: 1,
            reuse_session: false,
            isolated_workspace: true,
            env_allowlist: [],
          },
          has_key: false,
          api_key_masked: "",
        },
      ],
      bindings: {
        requirements: { default: "cli-agy", feature: "p-api-1" },
        orchestrator: { default: "cli-agy", repair: "cli-agy" },
      },
      sync: { requirements: true, orchestrator: true, cli: true },
      cli_protocols: ["agy-jsonl", "codex-jsonl", "claude-jsonl", "gemini-jsonl", "workbuddy-jsonl", "qwen-jsonl", "opencode-jsonl", "json"],
      cli_efforts: ["", "low", "medium", "high", "xhigh"],
    };
  }
  if (url === "/api/health") return { backend: "cli" };
  return {};
};
const postJson = async (url, payload) => {
  posted.push({ url, payload: JSON.parse(JSON.stringify(payload)) });
  if (url === "/api/llm/test") return nextTestResp;
  if (url === "/api/llm/config") return nextSaveResp || { ...payload, sync: { requirements: true, orchestrator: true, cli: true } };
  if (url === "/api/llm/models") {
    if (payload && payload.mode === "cli") {
      return { ok: true, models: ["gemini-4-neon-high", "gemini-4-hydrogen-medium"], latency_ms: 35, error: "" };
    }
    return { ok: true, models: ["deepseek-chat"], latency_ms: 20 };
  }
  return {};
};
const history = { replaceState() {} };
""" + snippet + r"""
(async () => {
  // 1. 验证 modelRoles 完整覆盖新增角色
  for (const r of ["default", "ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer", "feature", "group-A", "group-B"]) {
    assert.ok(modelRoles.requirements[r], "requirements 缺少角色 " + r);
  }
  for (const r of ["default", "codegen", "deps", "spec_parse", "plan_review", "impact", "product_profile", "repair", "final_review"]) {
    assert.ok(modelRoles.orchestrator[r], "orchestrator 缺少角色 " + r);
  }

  // 2. 初始化并打开配置弹窗 -> Step 1 渲染 API 与 CLI 卡片
  bindModelControls();
  await $("#btnModels").onclick();
  assert.equal(modelStep, 1);
  assert.equal(panelState.rows.length, 2);
  assert.equal(panelState.rows[0].dataset.profileMode, "api");
  assert.equal(panelState.rows[1].dataset.profileMode, "cli");
  assert.match(panelState.rows[1].innerHTML, /CLI Bot/);
  assert.match(panelState.rows[1].innerHTML, /value="agy --fast"/);
  assert.match(panelState.rows[1].innerHTML, /agy-jsonl（推荐）/);
  assert.match(panelState.rows[1].innerHTML, /codex-jsonl（推荐）/);
  assert.match(panelState.rows[1].innerHTML, /gemini-4-hydrogen-medium/);
  assert.match(panelState.rows[1].innerHTML, /填程序名（如 agy）或完整 \.exe 路径，支持空格附带固定参数/);
  assert.match(panelState.rows[1].innerHTML, /data-cli-field="reasoning_effort"/);
  assert.match(panelState.rows[1].innerHTML, /默认（由模型决定）/);
  assert.match(panelState.rows[1].innerHTML, /低（low）/);
  assert.match(panelState.rows[1].innerHTML, /中（medium）/);
  assert.match(panelState.rows[1].innerHTML, /高（high）/);
  assert.match(panelState.rows[1].innerHTML, /极高（xhigh）/);
  assert.match(panelState.rows[1].innerHTML, /class="btn cli-discover"/);
  assert.match(panelState.rows[1].innerHTML, /class="model-picker"/);

  // 3. 验证顶部模型摘要包含 CLI Bot 计数与名称
  assert.match($("#btnModels").textContent, /2 配置 \/ 1 CLI/);
  assert.equal($("#btnModels").classList.contains("model-ready"), true);
  assert.match($("#bindingSummary").textContent, /需求默认：\[CLI\] Antigravity \(agy\)/);
  assert.match($("#bindingSummary").textContent, /编排默认：\[CLI\] Antigravity \(agy\)/);
  assert.match($("#specBindingSummary").textContent, /编排后端：CLI · 模型：\[CLI\] Antigravity \(agy\)/);

  // 4. 点击 CLI 卡片「测试连通」，校验探针参数与 reply/error 展示
  const cliRow = panelState.rows[1];
  await cliRow._probe.onclick();
  const cliProbeCall = posted.find(x => x.url === "/api/llm/test");
  assert.ok(cliProbeCall, "应调用 /api/llm/test");
  assert.equal(cliProbeCall.payload.mode, "cli");
  assert.deepEqual(cliProbeCall.payload.cli_config.command, ["agy", "--fast"]);
  assert.equal(cliProbeCall.payload.cli_config.protocol, "agy-jsonl");
  assert.match(cliRow._out.textContent, /已就绪 · agy \(1\.2\.3\).*42 ms/);

  nextTestResp = { ok: false, latency_ms: 5, model: "", reply: "", error: "找不到本地 CLI 可执行文件：agy" };
  await cliRow._probe.onclick();
  assert.equal(cliRow._out.textContent, "找不到本地 CLI 可执行文件：agy");

  // 4.5 CLI 探测模型 -> 展开下拉框 -> 点选回填到模型输入框；修改命令清空旧探测缓存
  await cliRow._cliDiscover.onclick();
  const cliModelsCall = posted.find(x => x.url === "/api/llm/models" && x.payload.mode === "cli");
  assert.ok(cliModelsCall, "应调用 /api/llm/models 且携带 mode: cli");
  assert.equal(cliModelsCall.payload.cli_config.protocol, "agy-jsonl");
  assert.equal(cliRow._picker.hidden, false);
  assert.match(cliRow._picker.innerHTML, /gemini-4-neon-high/);
  assert.match(cliRow._out.textContent, /已探测 2 个可用模型 · 35 ms/);
  assert.equal(discoveredModels.get("cli-agy").list.length, 2);

  cliRow._picker.value = "gemini-4-neon-high";
  cliRow._picker.onchange();
  assert.equal(draftModels.profiles[1].cli_config.model, "gemini-4-neon-high");
  assert.equal(cliRow.querySelector('input[data-cli-field="model"]').value, "gemini-4-neon-high");
  assert.match(cliRow._out.textContent, /已选择模型：gemini-4-neon-high/);

  // 4.6 思考强度下拉 -> 更新 cli_config.reasoning_effort
  const effortField = cliRow._cliFields.find(x => x.dataset.cliField === "reasoning_effort");
  effortField.value = "high";
  effortField.onchange();
  assert.equal(draftModels.profiles[1].cli_config.reasoning_effort, "high");

  // 5. 修改 CLI 命令文本 -> 解析为数组并清空旧的模型探测缓存
  const cmdField = cliRow._cliFields.find(x => x.dataset.cliField === "command");
  cmdField.value = "agy --model fast";
  cmdField.oninput();
  assert.deepEqual(draftModels.profiles[1].cli_config.command, ["agy", "--model", "fast"]);
  assert.equal(discoveredModels.has("cli-agy"), false);
  assert.equal(cliRow._picker.hidden, true);

  // 6. 点击快捷预设新增 Codex / Antigravity / Claude / Gemini
  assert.equal(panelState.presets.length, 4);
  const codexPresetBtn = panelState.presets.find(b => b.dataset.cliPreset === "codex");
  codexPresetBtn.onclick();
  assert.equal(draftModels.profiles.length, 3);
  const addedCodex = draftModels.profiles[2];
  assert.equal(addedCodex.mode, "cli");
  assert.equal(addedCodex.name, "Codex");
  assert.equal(addedCodex.cli_config.protocol, "codex-jsonl");
  assert.deepEqual(addedCodex.cli_config.command, ["codex"]);
  assert.equal(addedCodex.cli_config.isolated_workspace, true);

  // 点击「+ 新增 CLI Bot」按钮
  $("#addCliProfile").onclick();
  assert.equal(draftModels.profiles.length, 4);
  assert.equal(draftModels.profiles[3].mode, "cli");

  // 7. 切到第二步 · 分配角色，验证 [CLI]/[API] 前缀、说明文案与全部角色下拉
  step2Btn.onclick();
  assert.equal(modelStep, 2);
  assert.match(modelsPanel.innerHTML, /支持在下方为每个需求\/编排角色自由绑定任意 API 模型或本地 CLI Bot/);
  assert.match(modelsPanel.innerHTML, /\[API\] DeepSeek/);
  assert.match(modelsPanel.innerHTML, /\[CLI\] Antigravity \(agy\)/);
  assert.match(modelsPanel.innerHTML, /\[CLI\] Codex/);
  assert.equal(panelState.selects.length, Object.keys(modelRoles.requirements).length + Object.keys(modelRoles.orchestrator).length);

  // 一键全部设为新增的 Codex CLI Bot
  $("#bulkProfile").value = addedCodex.id;
  $("#applyBulk").onclick();
  assert.equal(draftModels.bindings.requirements.default, addedCodex.id);
  assert.equal(draftModels.bindings.orchestrator.default, addedCodex.id);
  assert.equal(draftModels.bindings.requirements.feature, "");
  assert.equal(draftModels.bindings.orchestrator.repair, "");

  // 8. 切回第一步删除 Codex 配置 -> 同步清理 bindings 中的引用
  step1Btn.onclick();
  const codexRow = panelState.rows[2];
  codexRow._remove.onclick();
  assert.equal(draftModels.profiles.some(p => p.id === addedCodex.id), false);
  assert.equal(draftModels.bindings.requirements.default, "");
  assert.equal(draftModels.bindings.orchestrator.default, "");

  // 9. 保存配置 -> 校验 reasoning_effort 随 cli_config 提交，且 Toast 包含「本机 CLI 配置已同步」
  await $("#saveModels").onclick();
  const saveCall = posted.filter(x => x.url === "/api/llm/config").at(-1);
  assert.ok(saveCall, "应调用 POST /api/llm/config");
  const savedAgy = saveCall.payload.profiles.find(p => p.id === "cli-agy");
  assert.equal(savedAgy.cli_config.reasoning_effort, "high");
  assert.ok(toasts.length >= 1);
  assert.match(toasts[toasts.length - 1].msg, /本机 CLI 配置已同步/);
  assert.equal(toasts[toasts.length - 1].tone, "ok");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证 t_acc_* / scaffold_failed 人工门动作与事件")
    def test_tacc_and_scaffold_recheck_gate_buttons_and_approve_events(self):
        """t_acc_* 与 scaffold_failed 人工门必须渲染可触发 approve 的重新验收/重新检查按钮，且不发送 retry。"""
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
function makeNode(key) {
  return {
    key,
    innerHTML: "",
    textContent: "",
    value: "",
    hidden: false,
    disabled: false,
    dataset: {},
    options: [],
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {},
    focus() {},
    remove() {},
    before() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}
const document = {
  querySelector: (key) => (key === "#modalText" || key === "#modalTextField" ? null : (nodes[key] ||= makeNode(key))),
  querySelectorAll: () => [],
  createElement: (tag) => makeNode(tag),
  addEventListener() {},
};
const location = { search: "", href: "http://localhost/", hash: "" };
const window = { location };
const posted = [];
const fetch = async (url, options = {}) => {
  if (options && options.method === "POST") {
    posted.push({ url, payload: JSON.parse(options.body || "{}") });
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    text: async () => JSON.stringify({ ok: true }),
    json: async () => ({ ok: true }),
  };
};
""" + self.js.rsplit("init();", 1)[0] + r"""
const toasts = [];
pollProgress = async () => {};
toast = (msg, tone) => { toasts.push({ msg, tone }); };

(async () => {
  S.mode = "live";
  S.stage = "execution";
  S.view = "process";
  S.workspaceLoaded = true;
  S.workspace = { files: [] };
  S.events = [];

  for (const [gateType, objectId, expectedLabel] of [
    ["t_acc_input_error", "T-ACC", "重新验收"],
    ["t_acc_failed", "T-ACC", "重新验收"],
    ["t_acc_internal_error", "T-ACC", "重新验收"],
    ["scaffold_failed", "PLAN-1", "重新检查"],
  ]) {
    S.progress = {
      instance_id: "INST-1",
      plan_id: "PLAN-1",
      plan_version: 1,
      phase: "execution",
      status: "waiting_human",
      total: 1,
      done: 0,
      waiting_on: { gate_type: gateType, object_id: objectId, reason: "gate blocked" },
      tasks: [
        { task_id: "T1", name: "实现模块", status: "done", evidence: [] },
      ],
    };

    // 1. 阶段动作栏、横幅、运行概览、阶段检查器均渲染可触发 approve 的按钮且不含 retry
    const actionsHtml = stageActions("execution");
    assert.match(actionsHtml, new RegExp(`data-gate-op="approve"[^>]*>${expectedLabel}<`));
    assert.match(actionsHtml, /data-gate-op="reject"/);
    assert.doesNotMatch(actionsHtml, /data-task-op="retry"/);

    const bannerHtml = gateBanner(S.progress.waiting_on);
    assert.match(bannerHtml, new RegExp(`data-gate-op="approve"[^>]*>${expectedLabel}<`));
    assert.match(bannerHtml, /data-gate-op="reject"/);
    assert.doesNotMatch(bannerHtml, /data-task-op="retry"/);

    renderRunOverview();
    assert.match($("#inspector").innerHTML, new RegExp(`data-gate-op="approve"[^>]*>${expectedLabel}<`));

    renderStageInspector("execution");
    assert.match($("#inspector").innerHTML, new RegExp(`data-gate-op="approve"[^>]*>${expectedLabel}<`));

    // 2. 点击重新验收 / 重新检查 -> 发送 human_op + action:"approve"（不得带 plan_id/plan_version 或 retry）
    const before = posted.length;
    await onRecheckGateOp("approve", S.progress.waiting_on);
    assert.equal(posted.length, before + 1);
    assert.deepEqual(posted[before], {
      url: "/api/events",
      payload: {
        type: "human_op",
        action: "approve",
        operator: "web",
        reason: "人工确认重新检查",
      },
    });
  }

  // 3. 若 object_id 同时出现在 tasks 列表中且状态为 failed：执行页和任务检查器也必须渲染重新验收而非重试
  S.progress = {
    instance_id: "INST-2",
    plan_id: "PLAN-2",
    plan_version: 2,
    phase: "execution",
    status: "waiting_human",
    total: 1,
    done: 0,
    waiting_on: { gate_type: "t_acc_failed", object_id: "T-ACC", reason: "acceptance failed" },
    tasks: [
      { task_id: "T-ACC", name: "整体验收", status: "failed", evidence: [] },
    ],
  };
  const execHtml = pageExecution();
  assert.match(execHtml, /data-gate-op="approve"[^>]*>重新验收</);
  assert.doesNotMatch(execHtml, /data-task-op="retry"/);

  renderTaskInspector("T-ACC");
  const taskInspHtml = $("#inspector").innerHTML;
  assert.match(taskInspHtml, /data-gate-op="approve"[^>]*>重新验收</);
  assert.match(taskInspHtml, /data-gate-op="reject"/);
  assert.doesNotMatch(taskInspHtml, /data-op="retry"/);

  // 防御性拦截：即使直接调用 onTaskOp("retry", task) 也不得发送 action:"retry"
  const beforeGuard = posted.length;
  onTaskOp("retry", S.progress.tasks[0]);
  assert.equal(posted.length, beforeGuard);

  // 4. 驳回/中止操作（action:"reject"）必须要求填写理由，填完后发送 human_op + action:"reject"
  await onRecheckGateOp("reject", S.progress.waiting_on);
  assert.equal($("#modal").hidden, false);
  $("#modalReason").value = "";
  await modalHandler();
  assert.equal(posted.length, beforeGuard, "空理由不得提交 reject");
  assert.equal($("#modalError").hidden, false);

  $("#modalReason").value = "确认中止验收";
  await modalHandler();
  assert.equal(posted.length, beforeGuard + 1);
  assert.deepEqual(posted[beforeGuard], {
    url: "/api/events",
    payload: {
      type: "human_op",
      action: "reject",
      operator: "web",
      reason: "确认中止验收",
    },
  });

  // 5. 回放模式下不渲染可写按钮
  S.mode = "replay";
  assert.equal(recheckGateButtons(S.progress.waiting_on), "");
  assert.doesNotMatch(stageActions("execution"), /data-gate-op="approve"/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证交付页获取与运行成品卡片")
    def test_delivery_guide_card_full_and_degraded_states(self):
        """交付页顶部需渲染获取与运行成品卡片，并在回放或无成品文件时优雅降级。"""
        self.assertIn(".delivery-guide-card", self.css)
        self.assertIn(".delivery-code-box", self.css)
        self.assertIn("overflow-wrap: anywhere", self.css)
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
function makeNode(key) {
  return {
    key,
    innerHTML: "",
    textContent: "",
    value: "",
    hidden: false,
    disabled: false,
    dataset: {},
    options: [],
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {},
    focus() {},
    remove() {},
    before() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}
const document = {
  querySelector: (key) => (nodes[key] ||= makeNode(key)),
  querySelectorAll: () => [],
  createElement: (tag) => makeNode(tag),
  addEventListener() {},
};
const location = { search: "", href: "http://localhost/", hash: "" };
const window = { location };
let mockWorkspace = {
  root_dir: "C:\\Projects\\IdeaFlow\\demo_calc",
  files: [
    { path: "README.md", size: 256 },
    { path: "src/cli.py", size: 1024 },
    { path: "app_manifest.json", size: 512 },
  ],
};
const fetch = async (url) => {
  if (url === "/api/workspace") {
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      text: async () => JSON.stringify(mockWorkspace),
      json: async () => mockWorkspace,
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    text: async () => JSON.stringify({}),
    json: async () => ({}),
  };
};
""" + self.js.rsplit("init();", 1)[0] + r"""
render = () => {};

(async () => {
  // 1. loadWorkspace 保存 root_dir 到 S.workspaceRoot
  S.mode = "live";
  S.stage = "delivery";
  S.view = "process";
  await loadWorkspace();
  assert.equal(S.workspaceRoot, "C:\\Projects\\IdeaFlow\\demo_calc");

  // 2. 存在 dlv + root_dir + workspace files + app_manifest.json
  S.betaLoaded = true;
  S.beta = {
    manifest: {
      app_name: "计算器 CLI",
      app_type: "cli",
      stage: "verified",
      entrypoint: {
        path: "src/cli.py",
        readme_path: "README.md",
        start_command: "python src/cli.py",
        usage_examples: ["python src/cli.py 1.5+2"],
      },
    },
    report: { status: "passed", checks: [] },
    files: mockWorkspace.files,
    rootDir: mockWorkspace.root_dir,
    error: "",
  };
  S.progress = {
    status: "delivery_pending",
    phase: "delivery",
    total: 1,
    done: 1,
    generated_file_count: 2,
    unverified_count: 0,
    manual_placeholder_count: 0,
    tasks: [{ task_id: "T1", name: "实现计算器", status: "done", evidence: [] }],
    delivery: {
      delivery_id: "DLV-001",
      status: "draft",
      items: [{ task_id: "T1", acceptance: "passed", artifact_ids: ["A1"] }],
    },
  };

  const fullHtml = pageDelivery();
  assert.match(fullHtml, /获取与运行成品/);
  assert.match(fullHtml, /<a class="btn primary delivery-download-btn" href="\/api\/workspace\/download"[^>]*data-download-zip="1"[^>]*>/);
  assert.match(fullHtml, /下载成品压缩包 \(\.zip\)/);
  assert.match(fullHtml, /C:\\Projects\\IdeaFlow\\demo_calc/);
  assert.match(fullHtml, /data-copy="C:\\Projects\\IdeaFlow\\demo_calc"/);
  assert.match(fullHtml, /cd &quot;C:\\Projects\\IdeaFlow\\demo_calc&quot;; python src\/cli\.py 1\.5\+2/);
  assert.match(fullHtml, /复制路径/);
  assert.match(fullHtml, /复制运行命令/);
  assert.match(fullHtml, /data-file="README\.md"[^>]*>.*查看 README\.md/);
  assert.match(fullHtml, /data-file="src\/cli\.py"[^>]*>.*查看入口代码/);
  // 卡片位于统计 chips 下方、任务结论表上方
  assert.ok(fullHtml.indexOf("stat-strip") < fullHtml.indexOf("data-delivery-guide"));
  assert.ok(fullHtml.indexOf("data-delivery-guide") < fullHtml.indexOf("stage-table-scroll"));

  // 3. 无 manifest 时兜底 main.py 与 python main.py，且无 root_dir 时降级为相对命令
  mockWorkspace = {
    files: [{ path: "README.md", size: 120 }, { path: "main.py", size: 300 }],
  };
  await loadWorkspace();
  assert.equal(S.workspaceRoot, "");
  S.beta = { manifest: null, report: null, files: mockWorkspace.files, rootDir: "", error: "" };
  const legacyHtml = pageDelivery();
  assert.match(legacyHtml, /href="\/api\/workspace\/download"/);
  assert.match(legacyHtml, /data-file="README\.md"/);
  assert.match(legacyHtml, /data-file="main\.py"/);
  assert.doesNotMatch(legacyHtml, /本地成品路径/);
  assert.match(legacyHtml, /data-copy="python main\.py"/);

  // 4. 无交付记录（dlv=null）但存在成品文件时仍展示引导卡片
  S.progress.delivery = null;
  const noDlvHtml = pageDelivery();
  assert.match(noDlvHtml, /还没有交付记录/);
  assert.match(noDlvHtml, /获取与运行成品/);
  assert.match(noDlvHtml, /href="\/api\/workspace\/download"/);

  // 5. 无工作区文件时下载按钮禁用置灰并提示原因，不报错
  S.progress.delivery = {
    delivery_id: "DLV-002",
    status: "draft",
    items: [],
  };
  S.workspace = { files: [] };
  S.workspaceRoot = "";
  S.beta = { manifest: null, report: null, files: [], rootDir: "", error: "" };
  const emptyWsHtml = pageDelivery();
  assert.match(emptyWsHtml, /获取与运行成品/);
  assert.doesNotMatch(emptyWsHtml, /href="\/api\/workspace\/download"/);
  assert.match(emptyWsHtml, /disabled/);
  assert.match(emptyWsHtml, /暂无可下载的成品文件/);

  // 6. 回放模式下优雅降级，下载禁用并提示回放只读
  S.workspace = { root_dir: "C:\\Projects\\IdeaFlow\\demo_calc", files: [{ path: "main.py", size: 100 }] };
  S.workspaceRoot = "C:\\Projects\\IdeaFlow\\demo_calc";
  S.mode = "replay";
  S.replay = { state: S.progress, edges: [], seq: 1 };
  const replayHtml = pageDelivery();
  assert.match(replayHtml, /获取与运行成品/);
  assert.doesNotMatch(replayHtml, /href="\/api\/workspace\/download"/);
  assert.match(replayHtml, /回放模式下只读/);
  assert.match(replayHtml, /disabled/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证入口 1 CLI 绑定与嵌套错误解析")
    def test_req_cli_backend_and_api_nested_error_parsing(self):
        """入口 1 绑定 CLI Bot 时 useReqCliBackend 返回 true；api() 兼容嵌套与扁平错误体，绝不出现 [object Object]。"""
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  querySelector: (key) => (nodes[key] ||= {
    dataset: {}, options: [], classList: { toggle() {}, add() {}, remove() {} }, addEventListener() {},
  }),
  querySelectorAll: () => [],
  addEventListener() {},
};
const location = { search: "", href: "http://localhost/", hash: "" };
const window = { location };
let mockResponse = null;
const fetch = async () => mockResponse;
""" + self.js.rsplit("init();", 1)[0] + r"""
(async () => {
  // 1. requirements.default 绑定 CLI Bot profile 时，useReqCliBackend(true) 必须返回 true
  models = {
    profiles: [
      { id: "cli-codex-astra", name: "Codex CLI", mode: "cli", cli_config: { command: ["codex"] } },
      { id: "api-main", name: "API Model", mode: "api", model: "gpt-4o" },
    ],
    bindings: { requirements: { default: "cli-codex-astra" } },
    sync: {},
  };
  S.health = { requirements: { payload: { llm_configured: true, cli_configured: true } } };
  orchBackend = "api";
  assert.equal(useReqCliBackend(true), true);
  assert.equal(useReqCliBackend(false), false);

  // 即使 S.health 尚未刷新 cli_configured，只要绑定了 mode === "cli" 的 profile 也应返回 true
  S.health = { requirements: { payload: { llm_configured: false, cli_configured: false } } };
  assert.equal(useReqCliBackend(true), true);

  // 2. requirements.default 绑定 API profile 时，useReqCliBackend(true) 必须返回 false
  models.bindings.requirements.default = "api-main";
  S.health = { requirements: { payload: { llm_configured: false, cli_configured: true } } };
  orchBackend = "cli";
  assert.equal(useReqCliBackend(true), false);

  // 3. 未绑定 requirements.default 时，保持原兜底逻辑
  models.bindings.requirements.default = "";
  S.health = { requirements: { payload: { llm_configured: false, cli_configured: true } } };
  orchBackend = "api";
  assert.equal(useReqCliBackend(true), true);
  S.health = { requirements: { payload: { llm_configured: true, cli_configured: true } } };
  assert.equal(useReqCliBackend(true), false);
  orchBackend = "cli";
  assert.equal(useReqCliBackend(true), true);
  S.health = { requirements: { payload: { llm_configured: false, cli_configured: false } } };
  assert.equal(useReqCliBackend(true), false);

  // 4. api() 收到需求模块嵌套错误体 { error: { code, message } }（HTTP 400）
  mockResponse = {
    ok: false,
    status: 400,
    text: async () => JSON.stringify({
      error: { code: "LLM_NOT_CONFIGURED", message: "请先分配需求模块的默认模型" },
    }),
  };
  await assert.rejects(
    () => api("/api/generate", { method: "POST" }),
    (err) => {
      assert.equal(err.status, 400);
      assert.equal(err.message, "请先分配需求模块的默认模型");
      assert.equal(err.code, "LLM_NOT_CONFIGURED");
      assert.equal(errorCode(err), "LLM_NOT_CONFIGURED");
      assert.doesNotMatch(err.message, /\[object Object\]/);
      assert.doesNotMatch(String(err.code), /\[object Object\]/);
      return true;
    }
  );

  // 5. api() 兼容编排模块扁平错误体 { error: "CODE", message: "..." } 与仅 { error: "CODE" }
  mockResponse = {
    ok: false,
    status: 409,
    text: async () => JSON.stringify({ error: "SPEC_AUDIT_MISMATCH", message: "规格哈希不匹配" }),
  };
  await assert.rejects(
    () => api("/api/start", { method: "POST" }),
    (err) => err.message === "规格哈希不匹配" && err.code === "SPEC_AUDIT_MISMATCH"
  );

  mockResponse = {
    ok: false,
    status: 409,
    text: async () => JSON.stringify({ error: "NOT_TERMINAL" }),
  };
  await assert.rejects(
    () => api("/api/summary"),
    (err) => err.message === "NOT_TERMINAL" && err.code === "NOT_TERMINAL"
  );

  // 6. api() 收到空对象 error: {} 时回退到 HTTP 状态码，不出现 [object Object]
  mockResponse = {
    ok: false,
    status: 500,
    text: async () => JSON.stringify({ error: {} }),
  };
  await assert.rejects(
    () => api("/api/generate"),
    (err) => err.message === "HTTP 500" && err.code === "" && !err.message.includes("[object Object]")
  );
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证入口 1 新建运行清空旧绿灯状态与快速运行命令兼容性")
    def test_entry1_new_run_resets_completed_orchestrator_and_quick_run_shell_compat(self):
        """入口 1 新建运行应先 /api/reset 清空上轮 completed(17/17) 残留绿灯；快速运行命令按平台区分 ; 与 &&。"""
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
function makeNode(key) {
  return {
    key,
    innerHTML: "",
    textContent: "",
    value: "",
    checked: false,
    hidden: false,
    disabled: false,
    dataset: {},
    options: [],
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {},
    setAttribute() {},
    focus() {},
    remove() {},
    before() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}
const document = {
  querySelector: (key) => (nodes[key] ||= makeNode(key)),
  querySelectorAll: () => [],
  createElement: (tag) => makeNode(tag),
  addEventListener() {},
};
const location = { search: "", href: "http://127.0.0.1:8765/", hash: "" };
const history = {
  replaceState(_s, _t, url) {
    const resolved = new URL(String(url), location.href);
    location.href = resolved.href;
    location.search = resolved.search;
    location.hash = resolved.hash;
  },
};
const window = { location, history };
const storage = new Map();
const localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
};
const posted = [];
const fetch = async (url, options = {}) => {
  const method = (options && options.method) || "GET";
  const body = options && options.body ? JSON.parse(options.body) : null;
  if (method === "POST") posted.push({ url, body });
  if (url === "/api/reset") {
    return {
      ok: true, status: 200,
      text: async () => JSON.stringify({ reset: true, status: "created" }),
    };
  }
  if (url === "/api/generate") {
    return {
      ok: true, status: 200,
      text: async () => JSON.stringify({ job_id: "job-fresh-2" }),
    };
  }
  return { ok: true, status: 200, text: async () => JSON.stringify({}) };
};
""" + self.js.rsplit("init();", 1)[0] + r"""
render = () => {};
loadJob = async () => {};
toast = () => {};

(async () => {
  // 1. 构造编排器处于上一轮 completed (17/17) 绿灯完成态
  const oldTasks = Array.from({ length: 17 }, (_, i) => ({
    task_id: `T${i + 1}`,
    name: `旧任务 ${i + 1}`,
    status: "done",
    depends_on: i > 0 ? [`T${i}`] : [],
  }));
  S.mode = "live";
  S.progress = {
    status: "completed",
    phase: "delivery",
    done: 17,
    total: 17,
    plan_id: "PLAN-OLD-1",
    plan_version: 1,
    graph_id: "G-OLD-1",
    tasks: oldTasks,
    edges: [{ from: "T1", to: "T2" }],
    layers: [["T1"], ["T2"]],
    delivery: { delivery_id: "DLV-OLD", status: "confirmed", items: [] },
    spec: { status: "confirmed", version: 1 },
  };
  S.events = [
    { seq: 1, action: "plan_validated", ts: "2026-01-01T00:00:00Z" },
    { seq: 2, action: "graph_built", ts: "2026-01-01T00:01:00Z" },
    { seq: 3, action: "task_dispatched", ts: "2026-01-01T00:02:00Z" },
    { seq: 4, action: "delivery_created", ts: "2026-01-01T00:03:00Z" },
  ];
  S.cursor = 4;
  S.summary = { status: "completed", total: 17, done: 17 };
  S.beta = { manifest: { app_name: "OldApp" } };
  S.betaLoaded = true;
  S.workspace = { root_dir: "C:\\Old\\App", files: [{ path: "main.py", size: 10 }] };
  S.workspaceRoot = "C:\\Old\\App";
  S.workspaceLoaded = true;

  const beforeMap = Object.fromEntries(displayStages().map((st) => [st.key, st.state]));
  assert.equal(beforeMap.plan, "done");
  assert.equal(beforeMap.graph, "done");
  assert.equal(beforeMap.execution, "done");
  assert.equal(beforeMap.delivery, "done");

  // 2. 通过入口 1 发起新运行：应先 POST /api/reset，再 POST /api/generate，且清空旧状态与阶段条绿灯
  NR.tab = "idea";
  NR.busy = false;
  $("#nrIdea").value = "构建一个全新的日程助手";
  $("#nrConfirmedBy").value = "测试员";
  $("#nrLive").checked = false;
  await startNewRun();

  assert.equal(posted.length, 2);
  assert.equal(posted[0].url, "/api/reset");
  assert.equal(posted[1].url, "/api/generate");
  assert.equal(S.progress.status, "created");
  assert.equal(S.progress.done, 0);
  assert.equal(S.progress.total, 0);
  assert.deepEqual(S.progress.tasks, []);
  assert.equal(S.progress.delivery, null);
  assert.deepEqual(S.events, []);
  assert.equal(S.summary, null);
  assert.equal(S.beta, null);
  assert.deepEqual(S.workspace, []);
  assert.equal(S.workspaceRoot, "");

  const afterMap = Object.fromEntries(displayStages().map((st) => [st.key, st.state]));
  assert.equal(S.stage, "discussion");
  assert.notEqual(afterMap.discussion, "done");
  assert.equal(afterMap.plan, "pending");
  assert.equal(afterMap.graph, "pending");
  assert.equal(afterMap.execution, "pending");
  assert.equal(afterMap.delivery, "pending");

  // 3. S.progress 尚未拉取（null）时也应可靠调用 /api/reset 并设为干净初态
  S.progress = null;
  await resetPreviousRun($("#nrStatus"));
  assert.equal(posted.length, 3);
  assert.equal(posted[2].url, "/api/reset");
  assert.equal(S.progress.status, "created");
  assert.equal(S.progress.done, 0);
  assert.equal(S.progress.total, 0);

  // 4. deliveryQuickRunCommand 对 Windows 盘符路径使用 "; "，对 POSIX 路径使用 "&&"
  const manifest = { entrypoint: { usage_examples: ["python src/cli.py --help"] } };
  assert.equal(
    deliveryQuickRunCommand(manifest, "C:\\Projects\\IdeaFlow\\demo_calc", "src/cli.py"),
    'cd "C:\\Projects\\IdeaFlow\\demo_calc"; python src/cli.py --help'
  );
  assert.equal(
    deliveryQuickRunCommand(manifest, "D:/Projects/demo_calc", "src/cli.py"),
    'cd "D:/Projects/demo_calc"; python src/cli.py --help'
  );
  assert.equal(
    deliveryQuickRunCommand(manifest, "/home/dev/demo_calc", "src/cli.py"),
    'cd "/home/dev/demo_calc" && python src/cli.py --help'
  );
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_m4_project_management_ui_and_epoch_headers(self):
        """M4：隔离工程管理、检查点回退、历史入口 1 切换与多标签页 409 防串写。"""
        web_dir = Path(__file__).resolve().parents[1] / "modules" / "visualization" / "web"
        html = (web_dir / "index.html").read_text(encoding="utf-8")
        js = (web_dir / "app.js").read_text(encoding="utf-8")
        css = (web_dir / "app.css").read_text(encoding="utf-8")
        for token in ('id="projectSel"', 'id="runSel"', 'id="nrNewProject"', 'id="nrProjectName"',
                      'id="tabCheckpoints"', 'id="tabProjects"', 'id="createProjectForm"', 'id="projectList"'):
            self.assertIn(token, html, f"index.html 缺少 M4 控件 {token}")
        for token in ("X-IdeaFlow-Project", "X-IdeaFlow-Epoch", "PROJECT_CONTEXT_CHANGED",
                      "/api/projects", "/checkpoints", "/rollback", "/api/runs",
                      "createIsolatedProject", "switchProject", "rollbackToCheckpoint", "syncProjectContext"):
            self.assertIn(token, js, f"app.js 缺少 M4 逻辑 {token}")
        for token in ('.paused-badge[data-state="pausing"]', '.paused-badge[data-state="interrupted"]',
                      ".cp-kind.auto", ".project-entry.is-active"):
            self.assertIn(token, css, f"app.css 缺少 M4 样式 {token}")

        api_start = js.index("let projectContextSyncing = false;")
        api_end = js.index("const postJson = ")
        pause_start = js.index("const PROJECT_LIFECYCLE_LABEL = {")
        pause_end = js.index("function computeStages()")
        script = """
const assert = require("node:assert/strict");
const S = { mode: "live", activeProjectId: "prj_a", activeEpoch: 3, projectLifecycle: "running", progress: { status: "running", total: 4 }, projects: [] };
let pauseBusy = false, synced = 0, toasts = [], fetched = [];
const viewState = () => S.progress;
const viewJob = () => null;
const renderTopbar = () => {};
const render = () => {};
const toast = (msg, tone) => toasts.push({ msg, tone });
const errorMessage = (e) => e.message;
const pollProgress = async () => {};
const loadJob = async () => {};
const refreshProjects = async () => {};
const syncProjectContext = async () => { synced += 1; };
let nextFetch = async () => ({ ok: true, status: 200, text: async () => "{}" });
global.fetch = async (path, opts) => { fetched.push({ path, opts }); return nextFetch(path, opts); };
""" + js[api_start:api_end] + """
const postJson = (path, payload) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
""" + js[pause_start:pause_end] + """
(async () => {
  // 1. 写请求自动携带 X-IdeaFlow-Project 与 X-IdeaFlow-Epoch，GET 与 /switch 不携带
  await api("/api/progress");
  assert.equal(fetched[0].opts.headers["X-IdeaFlow-Project"], undefined);
  await postJson("/api/events", { type: "human_op" });
  assert.equal(fetched[1].opts.headers["X-IdeaFlow-Project"], "prj_a");
  assert.equal(fetched[1].opts.headers["X-IdeaFlow-Epoch"], "3");
  await postJson("/api/projects/prj_b/switch", {});
  assert.equal(fetched[2].opts.headers["X-IdeaFlow-Project"], undefined);

  // 2. 409 PROJECT_CONTEXT_CHANGED 自动刷新代次并触发同步
  nextFetch = async () => ({
    ok: false, status: 409,
    text: async () => JSON.stringify({ error: { code: "PROJECT_CONTEXT_CHANGED", message: "活跃工程已改变", active_project_id: "prj_b", active_epoch: 4 } })
  });
  await assert.rejects(() => postJson("/api/events", { type: "human_op" }), /活跃工程已改变/);
  assert.equal(S.activeProjectId, "prj_b");
  assert.equal(S.activeEpoch, 4);
  assert.equal(synced, 1);

  // 3. 工程恢复时若 execution_held=true 且无人工门自动补发 resume_all；若有人工门则绝不自动放行
  S.projectLifecycle = "paused";
  S.progress = { status: "running", total: 4, paused: true, execution_held: true, waiting_on: null };
  fetched = [];
  nextFetch = async (path) => ({
    ok: true, status: 200,
    text: async () => JSON.stringify(path.endsWith("/resume")
      ? { lifecycle: "running", paused: false, active_epoch: 4, progress: { status: "running", total: 4, execution_held: true, waiting_on: null } }
      : { ok: true })
  });
  await toggleGlobalPause();
  assert.equal(fetched[0].path, "/api/projects/prj_b/resume");
  assert.equal(fetched[1].path, "/api/events");

  S.projectLifecycle = "paused";
  S.progress = { status: "waiting_human", total: 4, paused: true, execution_held: true, waiting_on: { gate_type: "plan_approval" } };
  fetched = [];
  nextFetch = async () => ({
    ok: true, status: 200,
    text: async () => JSON.stringify({ lifecycle: "running", paused: false, active_epoch: 4, progress: { status: "waiting_human", total: 4, execution_held: true, waiting_on: { gate_type: "plan_approval" } } })
  });
  await toggleGlobalPause();
  assert.equal(fetched.length, 1);
  assert.equal(fetched[0].path, "/api/projects/prj_b/resume");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证需求阶段检查点、回退与断点续跑前端逻辑")
    def test_req_stage_checkpoints_rollback_and_resume_ui(self):
        """需求阶段检查点标签/作用域徽标/筛选、rcp_ 统一回退、跨重启/回退后断点续跑与恢复横幅。"""
        web_dir = Path(__file__).resolve().parents[1] / "modules" / "visualization" / "web"
        js = (web_dir / "app.js").read_text(encoding="utf-8")
        css = (web_dir / "app.css").read_text(encoding="utf-8")

        for token in (
            'req_discussion_gate: "讨论待答复"',
            'req_discussion_done: "需求讨论完成"',
            'req_snapshot_ready: "需求快照就绪"',
            'req_drafts_ready: "草案评审完成"',
            'req_spec_ready: "需求规格就绪"',
            "CHECKPOINT_SCOPE_LABEL",
            "checkpointScopeOf",
            "checkpointSummaryText",
            "filterCheckpointsByScope",
            "renderCheckpointPanelHtml",
            "rollbackConfirmMessage",
            "resumeProject",
            "canResumeRequirementRun",
            "reqResumeBanner",
            "resumed_from_disk",
            "already_done",
            "req_rollback",
            'startsWith("rcp_")',
            "已从检查点/缓存恢复需求任务并继续执行",
            "该需求运行已完成，已加载最新规格产物",
            "从断点继续运行",
            "查看检查点",
        ):
            self.assertIn(token, js, f"app.js 缺少需求检查点/续跑逻辑 {token}")

        for token in (
            ".cp-scope.requirements",
            ".cp-scope.combined",
            ".cp-scope.orchestrator",
            ".cp-filter-bar",
            ".cp-filter-chip",
            ".req-resume-banner",
        ):
            self.assertIn(token, css, f"app.css 缺少样式 {token}")

        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  body: { dataset: {} },
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], hidden: false,
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {}, replaceChildren() {},
  },
  querySelectorAll: () => [],
};
let currentUrl = new URL("http://localhost/?job=stale_job_1");
const location = {
  get href() { return currentUrl.toString(); },
  set href(v) { currentUrl = new URL(v); },
  get search() { return currentUrl.search; },
  get hash() { return currentUrl.hash; },
};
const history = {
  replaceState(_s, _t, u) {
    if (typeof u === "string") currentUrl = new URL(u, currentUrl);
    else if (u instanceof URL) currentUrl = new URL(u.toString());
  },
};
const store = new Map();
const localStorage = {
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
};
const window = { location, history, localStorage, addEventListener() {} };
const fetched = [];
let mockFetch = async () => ({ ok: true, status: 200, text: async () => "{}" });
global.fetch = async (path, opts) => {
  fetched.push({ path, method: (opts && opts.method) || "GET", body: opts && opts.body });
  return mockFetch(path, opts);
};
""" + js.rsplit("init();", 1)[0] + r"""
const toasts = [];
toast = (msg, tone) => toasts.push({ msg, tone });
render = () => {};
renderTopbar = () => {};

(async () => {
  // 1. 检查点列表渲染：作用域徽标、需求阶段标签、摘要与筛选芯片
  const sampleCps = [
    {
      checkpoint_id: "rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      source: "requirements",
      scope: "requirements",
      stage: "req_discussion_gate",
      kind: "auto",
      name: "讨论第 2 轮待答",
      created_at: "2026-12-19T01:00:00Z",
      run_id: "run_req_001",
      summary: { phase: "discussion", round: 2, answered_count: 3, has_discussion: true },
    },
    {
      checkpoint_id: "rcp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      source: "requirements",
      scope: "requirements",
      stage: "req_spec_ready",
      kind: "auto",
      name: "规格已生成",
      created_at: "2026-12-19T01:10:00Z",
      run_id: "run_req_001",
      summary: { phase: "spec", has_spec: true, spec_version: 2 },
    },
    {
      checkpoint_id: "cp_cccccccccccccccccccccccccccccccc",
      source: "orchestrator",
      scope: "combined",
      stage: "plan_ready",
      kind: "auto",
      name: "计划待审",
      created_at: "2026-12-19T01:20:00Z",
      req_run_id: "run_req_001",
      req_checkpoint_id: "rcp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    },
    {
      checkpoint_id: "cp_dddddddddddddddddddddddddddddddd",
      source: "orchestrator",
      scope: "orchestrator",
      stage: "pre_delivery",
      kind: "auto",
      name: "交付前",
      created_at: "2026-12-19T01:30:00Z",
    },
  ];
  const allHtml = renderCheckpointPanelHtml(sampleCps, "cp_dddddddddddddddddddddddddddddddd", "all");
  assert.match(allHtml, /cp-scope requirements[^>]*>需求阶段/);
  assert.match(allHtml, /cp-scope combined[^>]*>全链路/);
  assert.match(allHtml, /cp-scope orchestrator[^>]*>编排阶段/);
  assert.match(allHtml, /阶段：讨论待答复/);
  assert.match(allHtml, /第 2 轮 · 已答 3 项/);
  assert.match(allHtml, /阶段：需求规格就绪/);
  assert.match(allHtml, /规格 v2/);
  assert.match(allHtml, /全部 \(4\)/);
  assert.match(allHtml, /需求阶段 \(2\)/);
  assert.match(allHtml, /编排阶段 \(2\)/);
  assert.equal(filterCheckpointsByScope(sampleCps, "requirements").length, 2);
  assert.equal(filterCheckpointsByScope(sampleCps, "orchestrator").length, 2);

  // 2. 回退确认文案区分编排回退到需求 vs 需求阶段内回退
  S.checkpoints = sampleCps;
  S.progress = { started: true, status: "running", total: 6 };
  const crossMsg = rollbackConfirmMessage("rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  assert.match(crossMsg, /编排阶段/);
  assert.match(crossMsg, /回退前保护点/);
  assert.match(crossMsg, /继续运行/);

  S.progress = { started: false, status: "created", total: 0 };
  const reqOnlyMsg = rollbackConfirmMessage("rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  assert.match(reqOnlyMsg, /需求阶段检查点/);
  assert.match(reqOnlyMsg, /回退前保护点/);
  assert.match(reqOnlyMsg, /继续运行/);

  // 3. 统一回退到 rcp_（resumable=true，无 spec -> 切到 discussion，清空旧 jobId 并加载 run）
  S.activeProjectId = "prj_1";
  S.activeEpoch = 4;
  S.jobId = "stale_job_1";
  S.job = { id: "stale_job_1", state: "running" };
  S.projects = [{ project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", lifecycle: "running" }];
  toasts.length = 0;
  fetched.length = 0;
  mockFetch = async (path, opts) => {
    if (path === "/api/projects/prj_1/rollback") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({
          project: { project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", req_job_id: null, lifecycle: "paused" },
          progress: { started: false, status: "created", total: 0, lifecycle: "paused", project_id: "prj_1", active_epoch: 5 },
          active_project_id: "prj_1",
          active_epoch: 5,
          checkpoint: { checkpoint_id: "rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", stage: "req_discussion_gate", name: "讨论第 2 轮待答" },
          pre_rollback_checkpoint_id: "cp_prot",
          scope: "requirements",
          resumable: true,
          req_rollback: {
            ok: true,
            run_id: "run_req_001",
            resumable: true,
            checkpoint: { checkpoint_id: "rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", stage: "req_discussion_gate" },
            run: { id: "run_req_001", discussion: { round: 2, roles: [], stages: [] } },
          },
        }),
      };
    }
    if (path === "/api/projects") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ active_project_id: "prj_1", active_epoch: 5, projects: [{ project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", lifecycle: "paused" }] }) };
    }
    if (path === "/api/runs") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ runs: [{ id: "run_req_001" }] }) };
    }
    if (path.startsWith("/api/progress")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ started: false, status: "created", total: 0, lifecycle: "paused", project_id: "prj_1", active_epoch: 5 }) };
    }
    if (path === "/api/run?id=run_req_001") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ id: "run_req_001", discussion: { round: 2, roles: [], stages: [] } }) };
    }
    if (path === "/api/projects/prj_1/checkpoints") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ project_id: "prj_1", active_checkpoint_id: "rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", checkpoints: sampleCps }) };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await rollbackToCheckpoint("prj_1", "rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  assert.equal(S.jobId, "");
  assert.equal(S.job, null);
  assert.equal(S.runDetail?.id, "run_req_001");
  assert.equal(S.stage, "discussion");
  assert.equal(S.projectLifecycle, "paused");
  assert.equal(S.activeCheckpointId, "rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  assert.ok(fetched.some(f => f.path === "/api/run?id=run_req_001"));
  assert.ok(toasts.some(t => /继续运行/.test(t.msg)));

  // 4. 恢复横幅：paused + !S.jobId + !started + req_run_id 时三处入口 1 页面均展示
  assert.equal(canResumeRequirementRun(), true);
  for (const html of [pageOverview(), pageDiscussion(), pageSpec()]) {
    assert.match(html, /req-resume-banner/);
    assert.match(html, /data-resume-project="1"/);
    assert.match(html, /从断点继续运行/);
    assert.match(html, /data-open-checkpoints="1"/);
    assert.match(html, /查看检查点/);
  }
  // interrupted 时同样展示；started=true 或 paused+有活 jobId 时不展示
  S.projectLifecycle = "interrupted";
  S.progress.lifecycle = "interrupted";
  S.projects[0].lifecycle = "interrupted";
  assert.equal(canResumeRequirementRun(), true);
  S.projectLifecycle = "paused";
  S.progress.lifecycle = "paused";
  S.projects[0].lifecycle = "paused";
  S.jobId = "live_job_1";
  assert.equal(canResumeRequirementRun(), false);
  S.jobId = "";
  S.progress.started = true;
  assert.equal(canResumeRequirementRun(), false);
  S.progress.started = false;

  // 5. resumeProject：返回 req_job_id + resumed_from_disk=true 时绑定新 job、轮询 /api/job、切到 discussion
  S.view = "overview";
  S.stage = "execution";
  toasts.length = 0;
  fetched.length = 0;
  mockFetch = async (path) => {
    if (path === "/api/projects/prj_1/resume") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({
          project: { project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", req_job_id: "job_resumed_99", lifecycle: "running" },
          progress: { started: false, status: "created", total: 0, lifecycle: "running", project_id: "prj_1", active_epoch: 5 },
          active_project_id: "prj_1",
          active_epoch: 5,
          lifecycle: "running",
          paused: false,
          req_job_id: "job_resumed_99",
          resumed_from_disk: true,
        }),
      };
    }
    if (path === "/api/job?id=job_resumed_99") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ job: { id: "job_resumed_99", state: "running", live_progress: { phase: "discussion" } } }) };
    }
    if (path === "/api/projects") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ active_project_id: "prj_1", active_epoch: 5, projects: [{ project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", req_job_id: "job_resumed_99", lifecycle: "running" }] }) };
    }
    if (path === "/api/runs") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ runs: [{ id: "run_req_001" }] }) };
    }
    if (path.startsWith("/api/progress")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ started: false, status: "created", total: 0, lifecycle: "running", project_id: "prj_1", active_epoch: 5 }) };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await resumeProject();
  assert.equal(S.jobId, "job_resumed_99");
  assert.equal(S.stage, "discussion");
  assert.equal(canResumeRequirementRun(), false);
  assert.ok(fetched.some(f => f.path === "/api/job?id=job_resumed_99"));
  assert.ok(toasts.some(t => t.msg === "已从检查点/缓存恢复需求任务并继续执行"));

  // 6. resumeProject：already_done=true 时清 S.jobId、加载 runDetail、切到 spec 并弹提示
  toasts.length = 0;
  fetched.length = 0;
  mockFetch = async (path) => {
    if (path === "/api/projects/prj_1/resume") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({
          project: { project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", req_job_id: null, lifecycle: "idle" },
          progress: { started: false, status: "created", total: 0, lifecycle: "idle", project_id: "prj_1", active_epoch: 5 },
          active_project_id: "prj_1",
          active_epoch: 5,
          lifecycle: "idle",
          paused: false,
          already_done: true,
        }),
      };
    }
    if (path === "/api/run?id=run_req_001") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ id: "run_req_001", spec: { spec_id: "SPEC-1", version: 2, status: "awaiting_human", modules: [] } }) };
    }
    if (path === "/api/projects") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ active_project_id: "prj_1", active_epoch: 5, projects: [{ project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", lifecycle: "idle" }] }) };
    }
    if (path === "/api/runs") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ runs: [{ id: "run_req_001" }] }) };
    }
    if (path.startsWith("/api/progress")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ started: false, status: "created", total: 0, lifecycle: "idle", project_id: "prj_1", active_epoch: 5 }) };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await resumeProject();
  assert.equal(S.jobId, "");
  assert.equal(S.runDetail?.spec?.spec_id, "SPEC-1");
  assert.equal(S.stage, "spec");
  assert.ok(toasts.some(t => t.msg === "该需求运行已完成，已加载最新规格产物"));

  // 7. 回退到含 spec 的 rcp_（resumable=false）自动切到 spec
  toasts.length = 0;
  mockFetch = async (path) => {
    if (path === "/api/projects/prj_1/rollback") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({
          project: { project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", req_job_id: null, lifecycle: "idle" },
          progress: { started: false, status: "created", total: 0, lifecycle: "idle", project_id: "prj_1", active_epoch: 6 },
          active_project_id: "prj_1",
          active_epoch: 6,
          checkpoint: { checkpoint_id: "rcp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", stage: "req_spec_ready", name: "规格已生成" },
          pre_rollback_checkpoint_id: "cp_prot_2",
          scope: "requirements",
          resumable: false,
          req_rollback: {
            ok: true,
            run_id: "run_req_001",
            resumable: false,
            checkpoint: { checkpoint_id: "rcp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", stage: "req_spec_ready" },
            run: { id: "run_req_001", spec: { spec_id: "SPEC-1", version: 2, status: "awaiting_human", modules: [] } },
          },
        }),
      };
    }
    if (path === "/api/projects") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ active_project_id: "prj_1", active_epoch: 6, projects: [{ project_id: "prj_1", name: "测试工程", req_run_id: "run_req_001", lifecycle: "idle" }] }) };
    }
    if (path === "/api/runs") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ runs: [{ id: "run_req_001" }] }) };
    }
    if (path.startsWith("/api/progress")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ started: false, status: "created", total: 0, lifecycle: "idle", project_id: "prj_1", active_epoch: 6 }) };
    }
    if (path === "/api/run?id=run_req_001") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ id: "run_req_001", spec: { spec_id: "SPEC-1", version: 2, status: "awaiting_human", modules: [] } }) };
    }
    if (path === "/api/projects/prj_1/checkpoints") {
      return { ok: true, status: 200, text: async () => JSON.stringify({ project_id: "prj_1", active_checkpoint_id: "rcp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", checkpoints: sampleCps }) };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await rollbackToCheckpoint("prj_1", "rcp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
  assert.equal(S.stage, "spec");
  assert.ok(toasts.some(t => /规格产物/.test(t.msg)));

  // 8. 回归：编排器 /api/progress 不带 started 字段，但有 plan_id/total 时，暂停态不得误显“需求断点”横幅
  S.progress = { plan_id: "PLAN-SPEC-001", status: "blocked", total: 22, lifecycle: "paused" };
  S.projectLifecycle = "paused";
  S.jobId = "";
  S.job = null;
  assert.equal(isOrchestratorStarted(S.progress), true);
  assert.equal(canResumeRequirementRun(), false);
  assert.equal(reqResumeBanner(), "");
  assert.match(rollbackConfirmMessage("rcp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"), /编排阶段/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


class EventStreamSyncTest(unittest.TestCase):
    """前端按后端事件流同步：重连不重复、换运行清空旧事件。"""

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证讨论阶段进度")
    def test_discussion_substages_mark_skipped_and_finished_states(self):
        app_js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(
            encoding="utf-8")
        script = r"""
const assert = require("node:assert/strict");
""" + app_js.rsplit("init();", 1)[0] + r"""
const mid = {substage: "gate", spec_step: "discussion",
  completed_substages: ["clarify", "diverge", "baseline", "critique"],
  completed_spec_steps: []};
assert.equal(discussionLiveFinished(mid), false);
const stages = discussionStagesFor(null, mid);
const byKey = Object.fromEntries(stages.map(s => [s.key, s]));
assert.equal(byKey.respond.done, true, "门禁前未触发的修订与复核不应显示未完成");
assert.equal(byKey.gate.active, true);
const after = {substage: "gate", spec_step: "drafts",
  completed_substages: ["clarify", "diverge", "baseline", "critique"],
  completed_spec_steps: ["discussion", "snapshot"]};
assert.equal(discussionLiveFinished(after), true);
assert.ok(discussionStagesFor(null, after).every(s => s.done && !s.active));
// 新一轮审查开始后，上一轮留下的“修订与复核”完成记录不应越过当前活动阶段显示为完成。
const nextRound = {substage: "critique", round: 3, spec_step: "discussion",
  completed_substages: ["clarify", "diverge", "baseline", "critique", "respond"],
  completed_spec_steps: []};
const roundStages = Object.fromEntries(discussionStagesFor(null, nextRound).map(s => [s.key, s]));
assert.equal(roundStages.critique.active, true);
assert.equal(roundStages.respond.done, false, "旧轮次的修订与复核不能显示为当前轮已完成");
assert.equal(roundStages.gate.done, false);
assert.equal(discussionStagesFor(null, nextRound).filter(s => s.done).length, 3);
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证人工建议完成后的规格导航")
    def test_feedback_poll_opens_confirmed_spec_and_keeps_history_viewable(self):
        app_js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8")
        script = r"""
const assert = require("node:assert/strict");
const visits = [];
const requests = [];
const discussionRoom = {innerHTML: ""};
const location = {assign: href => visits.push(href)};
const stageHost = {innerHTML: "", querySelectorAll: () => [], querySelector: (selector) => {
  const runId = /data-feedback-run="([^"]+)"/.exec(stageHost.innerHTML)?.[1];
  return selector === "[data-feedback-run]" && runId ? {dataset: {feedbackRun: runId}} : null;
}};
const elements = {"[data-feedback-discussion]": discussionRoom, "#view-process": stageHost,
  "#view-graph": {}, "#view-board": {}};
const document = {querySelector: selector => elements[selector] || null,
  querySelectorAll: () => []};
const feedback = {
  id: "FB-001", run_id: "source", target: {id: "R-06"}, text: "更新验收说明",
  impact: {stage: "baseline", recheck: ["baseline"], reuse: [], requirements: ["R-06"], modules: [], acceptance: []},
  status: "failed", error: "复核发现冲突", live_progress: {completed_substages: ["respond", "critique"]},
  discussion: {stages: []}
};
const fetch = async (path) => {
  requests.push(path);
  return {ok: true, text: async () => JSON.stringify({suggestions: [feedback]})};
};
""" + app_js.rsplit("init();", 1)[0] + r"""
(async () => {
  S.jobResult = {run_id: "source"};
  S.stage = "discussion";
  S.view = "process";
  const active = {runId: "source", id: feedback.id, followResult: true};
  S.feedbackDiscussion = active;
  await loadFeedback("source", true);
  assert.equal(visits.length, 0);
  assert.match(discussionRoom.innerHTML, /复核发现冲突/);
  feedback.status = "blocked";
  await loadFeedback("source", true);
  assert.equal(visits.length, 0);

  Object.assign(feedback, {status: "passed", error: "", result_run_id: "result-run", result: {version: 4}});
  S.feedbackDiscussion = {...active, followResult: false};
  await loadFeedback("source", true);
  assert.equal(visits.length, 0);
  assert.match(discussionRoom.innerHTML, /<b>3\/3<\/b>/);

  S.feedbackDiscussion = active;
  S.view = "records";
  await loadFeedback("source", true);
  assert.equal(visits.length, 0);
  S.view = "process";
  await loadFeedback("source", true);
  await loadFeedback("source", true);
  assert.deepEqual(visits, ["?run=result-run#stage=spec&view=process"]);

  S.jobResult = null;
  S.stage = "spec";
  S.runDetail = {id: "result-run", flow: {feedback: {id: feedback.id, source_run_id: "source"}},
    spec: {spec_id: "SPEC-001", version: 4, status: "confirmed", modules: [], hash: "new-hash"}};
  renderOverlay = () => {};
  renderView();
  assert.ok(requests.includes("/api/req/suggestions?run_id=result-run"));
  await new Promise(resolve => setImmediate(resolve));
  const revised = pageSpec();
  assert.match(revised, /role="status"[^>]*>.*修改成功.*规格 v4/);
  assert.match(revised, /更新验收说明/);
  assert.match(revised, /已应用到规格 v4/);
  assert.match(revised, /data-feedback-view="FB-001"/);
  assert.doesNotMatch(revised, /查看本次修订的原版本|查看规格 v4/);
  assert.match(feedbackDiscussionHtml({runId: "result-run", id: feedback.id}), /<b>3\/3<\/b>/);
  S.runDetail.spec.status = "blocked";
  assert.doesNotMatch(pageSpec(), /修改成功/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证事件流同步")
    def test_poll_resets_events_on_new_run_and_dedups_seq(self):
        app_js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(
            encoding="utf-8")
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", textContent: "", hidden: false, value: "",
    classList: { toggle() {}, add() {}, remove() {} }, addEventListener() {},
  },
  querySelectorAll: () => [],
  addEventListener() {},
};
const location = { href: "http://127.0.0.1:8765/", search: "" };
const window = { location };
const localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.has(k) ? this._m.get(k) : null; },
  setItem(k, v) { this._m.set(k, String(v)); },
  removeItem(k) { this._m.delete(k); },
};
const responses = [
  { run_id: "RUN-A", status: "running", done: 0, total: 2, tasks: [],
    event_log: [{ seq: 1, action: "created" }, { seq: 2, action: "a" }], next_since: 2 },
  { run_id: "RUN-A", status: "running", done: 0, total: 2, tasks: [],
    event_log: [{ seq: 2, action: "a" }, { seq: 3, action: "b" }], next_since: 3 },
  { run_id: "RUN-B", status: "running", done: 0, total: 2, tasks: [],
    event_log: [{ seq: 3, action: "stale" }], next_since: 3 },
  { run_id: "RUN-B", status: "running", done: 0, total: 2, tasks: [],
    event_log: [{ seq: 1, action: "b1" }, { seq: 2, action: "b2" }], next_since: 2 },
];
const urls = [];
const fetch = async url => {
  urls.push(url);
  return { ok: true, status: 200, text: async () => JSON.stringify(responses.shift() || {}) };
};
""" + app_js.rsplit("init();", 1)[0] + r"""
render = () => {};
loadSummary = () => {};
loadRecords = async () => {};
ensureLiveSpec = async () => {};
S.mode = "live";
S.view = "graph";
S.cursor = 0;
S.events = [];
S.progressRun = "";
(async () => {
  await pollProgress();
  assert.deepEqual(S.events.map(e => e.action), ["created", "a"]);
  assert.equal(S.cursor, 2);
  await pollProgress();
  assert.deepEqual(S.events.map(e => e.action), ["created", "a", "b"]);
  assert.equal(S.cursor, 3);
  await pollProgress();
  assert.equal(S.progressRun, "RUN-B");
  assert.deepEqual(S.events.map(e => e.action), ["b1", "b2"]);
  assert.equal(S.cursor, 2);
  assert.match(urls[2], /since=3/);
  assert.match(urls[3], /since=0/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证轮询渲染不打断交互")
    def test_auto_render_defers_during_interaction_and_caches_unchanged_html(self):
        app_js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(
            encoding="utf-8")
        self.assertIn("bindInteractionGuards();", app_js)
        self.assertIn("const paint = force ? () => render() : renderAuto;", app_js)
        start = app_js.index("function setHTMLIfChanged(")
        end = app_js.index("function render(force)", start)
        script = r"""
const assert = require("node:assert/strict");
const timers = [];
let now = 10000;
const realSetTimeout = setTimeout;
const realDateNow = Date.now;
global.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
Date.now = () => now;
const S = {};
let renderCalls = 0;
function render() { renderCalls++; }
""" + app_js[start:end] + r"""
markUserInteraction({ isTrusted: true });
assert.equal(S.interactingUntil, now + INTERACTION_QUIET_MS);
renderAuto();
assert.equal(renderCalls, 0, "交互期间不得立即渲染");
assert.equal(S.autoRenderPending, true);
assert.equal(timers.length, 1);
assert.ok(timers[0].ms >= INTERACTION_QUIET_MS, "交互未静默前不应排期渲染");

now += 100;
timers.shift().fn();
assert.equal(renderCalls, 0, "交互仍在持续时必须继续等待，不能替换 DOM");
assert.equal(timers.length, 1);

now += INTERACTION_QUIET_MS + 100;
timers.shift().fn();
assert.equal(renderCalls, 1, "交互结束后合并刷新一次");
assert.equal(S.autoRenderPending, false);

renderAuto(); renderAuto(); renderAuto();
assert.equal(timers.length, 1, "同一刷新窗口内的多次轮询只排一个定时器");
now += 200;
timers.shift().fn();
assert.equal(renderCalls, 2);

let writes = 0;
const el = {
  __v: "",
  set innerHTML(value) { writes++; this.__v = value; },
  get innerHTML() { return this.__v; },
};
assert.equal(setHTMLIfChanged(el, "<b>x</b>"), true);
assert.equal(setHTMLIfChanged(el, "<b>x</b>"), false);
assert.equal(writes, 1, "相同 HTML 不应重建 DOM");
assert.equal(setHTMLIfChanged(el, "<b>y</b>"), true);
assert.equal(writes, 2);

// 程序化恢复滚动/焦点触发的 scroll 事件不应被误判为用户交互
const savedUntil = S.interactingUntil;
now += 50;
uiStateRestoring = true;
markUserInteraction({});
uiStateRestoring = false;
assert.equal(S.interactingUntil, savedUntil);

Date.now = realDateNow;
global.setTimeout = realSetTimeout;
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证入口 2 预检报错与 profile/scaffold 诊断展示")
    def test_spec_import_error_and_profile_scaffold_diagnostics(self):
        """入口 2 导入规格 400/422 报错需完整展示 code 与 message；profile_validation_failed 与 scaffold_failed 需在时间线/诊断区/检查器完整呈现。"""
        js = (ROOT / "modules/visualization/web/app.js").read_text(encoding="utf-8")
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
function makeNode(key) {
  return {
    key,
    innerHTML: "",
    textContent: "",
    value: "",
    checked: false,
    hidden: false,
    disabled: false,
    dataset: {},
    options: [],
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {},
    focus() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}
const document = {
  querySelector: (key) => (nodes[key] ||= makeNode(key)),
  querySelectorAll: () => [],
  createElement: (tag) => makeNode(tag),
  addEventListener() {},
};
const location = { search: "", href: "http://localhost/", hash: "" };
const window = { location };
const history = { replaceState() {} };
const responses = [
  {
    status: 422,
    body: {
      error: {
        code: "CATEGORY_REASON_MISSING",
        message: "验收 ACC-01 排除了 boundary 类别但缺少明确依据",
        details: { hint: "请为 boundary 补充排除依据" },
      },
    },
  },
  {
    status: 400,
    body: {
      error: "BAD_CATEGORY_APPLICABILITY",
      message: "验收 ACC-02 类别适用性字段必须是对象",
    },
  },
  {
    status: 400,
    body: {
      error: "规格 JSON 缺少顶层 acceptance 字段",
    },
  },
];
const fetch = async () => {
  const next = responses.shift();
  return {
    ok: false,
    status: next.status,
    headers: { get: () => "application/json" },
    text: async () => JSON.stringify(next.body),
  };
};
""" + js.rsplit("init();", 1)[0] + r"""
render = () => {};

(async () => {
  NR.tab = "spec";
  $("#nrSpec").value = '{"spec_id":"SPEC-1"}';

  await startNewRun();
  assert.equal($("#nrError").hidden, false);
  assert.match($("#nrError").textContent, /CATEGORY_REASON_MISSING: 验收 ACC-01 排除了 boundary 类别但缺少明确依据/);
  assert.match($("#nrError").textContent, /HTTP 422/);
  assert.match($("#nrError").textContent, /请为 boundary 补充排除依据/);

  await startNewRun();
  assert.match($("#nrError").textContent, /BAD_CATEGORY_APPLICABILITY: 验收 ACC-02 类别适用性字段必须是对象/);
  assert.match($("#nrError").textContent, /HTTP 400/);

  await startNewRun();
  const plainText = $("#nrError").textContent;
  assert.match(plainText, /规格 JSON 缺少顶层 acceptance 字段/);
  assert.equal(plainText.split("规格 JSON 缺少顶层 acceptance 字段").length - 1, 1, "纯字符串 error 不应重复拼接");

  // 验证 profile_validation_failed 与 scaffold_failed 在事件时间线、执行诊断区、检查器与人工门中的完整展示
  const longProfileDetail = "产品画像第 1 次校验未通过（定点补丁 modules:MOD-01）：ValueError: " + "验收 ACC-01 缺少 boundary 场景覆盖，需要补齐对应测试引用 ".repeat(3) + "TAIL_MARKER_PROFILE";
  const longScaffoldDetail = "自动装配准备失败：ValueError: " + "产品画像连续 3 次校验未通过导致无法生成工作区骨架 ".repeat(3) + "TAIL_MARKER_SCAFFOLD";
  S.mode = "live";
  S.stage = "execution";
  S.progress = {
    instance_id: "INST-DIAG",
    plan_id: "PLAN-DIAG",
    plan_version: 1,
    phase: "execution",
    status: "waiting_human",
    total: 1,
    done: 0,
    tasks: [{ task_id: "T1", name: "核心实现", status: "pending", evidence: [] }],
    waiting_on: { gate_type: "scaffold_failed", object_id: "PLAN-DIAG", detail: longScaffoldDetail, reason: longScaffoldDetail },
  };
  S.events = [
    { seq: 1, ts: "2026-12-20T05:00:00Z", action: "plan_validated", object_id: "PLAN-DIAG", detail: "计划校验通过" },
    { seq: 2, ts: "2026-12-20T05:00:05Z", action: "profile_validation_failed", object_id: "PLAN-DIAG", detail: longProfileDetail },
    { seq: 3, ts: "2026-12-20T05:00:12Z", action: "scaffold_failed", object_id: "PLAN-DIAG", detail: longScaffoldDetail },
  ];

  // 1. eventsForStage 将 profile_validation_failed 与 scaffold_failed 正确归入 execution
  assert.deepEqual(eventsForStage(S.events, "execution").map((e) => e.seq), [2, 3]);

  // 2. 事件日志页展示中文友好标签与完整 detail
  const eventsHtml = pageExecutionEvents();
  assert.match(eventsHtml, /画像校验未通过 \(profile_validation_failed\)/);
  assert.match(eventsHtml, /装配检查失败 \(scaffold_failed\)/);
  assert.match(eventsHtml, /TAIL_MARKER_PROFILE/);
  assert.match(eventsHtml, /TAIL_MARKER_SCAFFOLD/);

  // 3. 运行概览与阶段检查器不截断长 detail
  renderRunOverview();
  assert.match($("#inspector").innerHTML, /画像校验未通过 \(profile_validation_failed\)/);
  assert.match($("#inspector").innerHTML, /TAIL_MARKER_PROFILE/);
  assert.match($("#inspector").innerHTML, /TAIL_MARKER_SCAFFOLD/);

  renderStageInspector("execution");
  assert.match($("#inspector").innerHTML, /画像校验未通过 \(profile_validation_failed\)/);
  assert.match($("#inspector").innerHTML, /TAIL_MARKER_PROFILE/);

  // 4. 执行诊断区（executionFocusCard）与人工门横幅（gateBanner）均完整呈现错误详情
  const focusHtml = executionFocusCard([], { running: 0, failed: 0, done: 0 }, 0);
  assert.match(focusHtml, /data-scaffold-diagnostic="1"/);
  assert.match(focusHtml, /装配检查失败 \(scaffold_failed\)/);
  assert.match(focusHtml, /TAIL_MARKER_SCAFFOLD/);

  const bannerHtml = gateBanner(S.progress.waiting_on);
  assert.match(bannerHtml, /装配失败接管/);
  assert.match(bannerHtml, /TAIL_MARKER_SCAFFOLD/);

  // 5. 尚未进入 scaffold_failed 人工门、仅发生 profile_validation_failed 重试时，执行诊断区同样展示画像校验错误
  S.progress.waiting_on = null;
  S.events = S.events.slice(0, 2);
  const retryFocusHtml = executionFocusCard([], { running: 0, failed: 0, done: 0 }, 0);
  assert.match(retryFocusHtml, /画像校验未通过 \(profile_validation_failed\)/);
  assert.match(retryFocusHtml, /TAIL_MARKER_PROFILE/);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证服务重启后入口 1 落盘运行状态与入口 2 区分")
    def test_restart_persisted_req_run_does_not_mark_entry2_skipped(self):
        js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8").rsplit("init();", 1)[0]
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  body: { dataset: {} },
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", textContent: "", hidden: false,
    classList: { toggle() {}, add() {}, remove() {} }, addEventListener() {},
  },
  querySelectorAll: () => [],
};
const location = { href: "http://127.0.0.1:8765/", search: "", hash: "" };
const history = {
  replaceState(_s, _t, nextUrl) {
    const u = new URL(String(nextUrl), "http://127.0.0.1:8765/");
    location.href = u.href;
    location.search = u.search;
    location.hash = u.hash;
  },
};
const window = { location, history };
const store = new Map();
const localStorage = {
  getItem: key => (store.has(key) ? store.get(key) : null),
  setItem: (key, val) => store.set(key, String(val)),
  removeItem: key => store.delete(key),
};
let fetchCalls = [];
let fetchImpl = async () => ({ ok: true, status: 200, text: async () => "{}" });
const fetch = async (url, options) => {
  fetchCalls.push(String(url));
  return fetchImpl(String(url), options);
};
""" + js + r"""
render = () => {};
renderAuto = () => {};
toast = () => {};

(async () => {
  // 1. 入口 1 工程在服务重启后内存 job 丢失，但元数据保留 req_run_id/req_run_ids：不得误标「入口 2 跳过」
  S.mode = "live";
  S.activeProjectId = "prj_a560df283330407da858d11b98d133ab";
  S.projects = [{
    project_id: "prj_a560df283330407da858d11b98d133ab",
    name: "教务系统-全链路实测v2.0",
    req_run_id: "run_edu_v2",
    req_run_ids: ["run_edu_v2"],
    req_job_id: "job_lost_after_restart",
    lifecycle: "running",
  }];
  S.jobId = "";
  S.job = null;
  S.jobResult = null;
  S.runDetail = null;
  S.events = [];
  S.progress = {
    status: "waiting_human",
    phase: "execution",
    plan_id: "PLAN-EDU",
    plan_version: 1,
    total: 30,
    done: 30,
    spec: { spec_id: "SPEC-EDU", version: 2, status: "confirmed", hash: "sha256:edu" },
    tasks: [{ task_id: "T1", name: "核心", kind: "code", status: "done", depends_on: [] }],
    edges: [],
    layers: [["T1"]],
    waiting_on: null,
  };

  let byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  for (const k of ["discussion", "snapshot", "draft", "review"]) {
    assert.equal(byKey[k].state, "done", `${k} should be done instead of skipped`);
    assert.notEqual(byKey[k].meta, "入口 2 跳过");
  }
  assert.equal(byKey.spec.state, "done");
  assert.doesNotMatch(byKey.spec.meta, /入口 2 已导入/);

  let ctx = panContext();
  assert.equal(ctx.entry1Active, true);
  assert.equal(ctx.entry2Active, false);
  for (const k of ["discussion", "snapshot", "draft", "review"]) {
    assert.equal(ctx.stages[k].state, "done");
    assert.notEqual(ctx.stages[k].meta, "入口 2 跳过");
  }

  // 2. /api/job 404（重启后内存 job 丢失）时，自动回落加载落盘 /api/run?id=run_edu_v2
  S.jobId = "job_lost_after_restart";
  location.href = "http://127.0.0.1:8765/?job=job_lost_after_restart";
  location.search = "?job=job_lost_after_restart";
  fetchCalls = [];
  fetchImpl = async (url) => {
    if (url.startsWith("/api/job?id=job_lost_after_restart")) {
      return { ok: false, status: 404, headers: { get: () => "application/json" }, text: async () => '{"error":"not found"}' };
    }
    if (url.startsWith("/api/run?id=run_edu_v2")) {
      return {
        ok: true, status: 200, headers: { get: () => "application/json" },
        text: async () => JSON.stringify({
          id: "run_edu_v2",
          snapshot: { snapshot_id: "REQSET-1", version: 1, items: [{ id: "R1", type: "requirement" }] },
          spec: { spec_id: "SPEC-EDU", version: 2, status: "confirmed", hash: "sha256:edu" },
        }),
      };
    }
    return { ok: false, status: 404, text: async () => "{}" };
  };
  await loadJob(true);
  assert.ok(fetchCalls.some((u) => u.startsWith("/api/job?id=job_lost_after_restart")));
  assert.ok(fetchCalls.some((u) => u.startsWith("/api/run?id=run_edu_v2")));
  assert.equal(S.jobId, "");
  assert.equal(S.runDetail?.id, "run_edu_v2");
  assert.equal(S.errors.job, null);

  byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  for (const k of ["discussion", "snapshot", "draft", "review", "spec"]) {
    assert.equal(byKey[k].state, "done", `${k} should be done from persisted runDetail`);
  }

  // 3. 真正的入口 2（无 req_run_id/req_run_ids 或 import_provenance 明确直接导入）：仍正确标「入口 2 跳过」
  S.runDetail = null;
  S.projects = [{
    project_id: "prj_e2",
    name: "直接导入规格工程",
    req_run_id: "",
    req_run_ids: [],
    lifecycle: "running",
  }];
  S.activeProjectId = "prj_e2";
  byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  for (const k of ["discussion", "snapshot", "draft", "review"]) {
    assert.equal(byKey[k].state, "skipped");
    assert.equal(byKey[k].meta, "入口 2 跳过");
  }
  assert.match(byKey.spec.meta, /入口 2 已导入/);
  ctx = panContext();
  assert.equal(ctx.entry1Active, false);
  assert.equal(ctx.entry2Active, true);

  // 3b. import_provenance 明确标记 entry2_import 时，即使存在历史 req_run_id 也按入口 2 展示
  S.projects = [{
    project_id: "prj_e2_prov",
    name: "显式导入来源工程",
    req_run_id: "run_old",
    import_provenance: { source: "entry2_import" },
    lifecycle: "running",
  }];
  S.activeProjectId = "prj_e2_prov";
  byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  for (const k of ["discussion", "snapshot", "draft", "review"]) {
    assert.equal(byKey[k].state, "skipped");
    assert.equal(byKey[k].meta, "入口 2 跳过");
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证 T-ACC/final_review/FR-R* 阶段的交付验收状态")
    def test_delivery_stage_status_for_tacc_final_review_and_fr_gates(self):
        js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8").rsplit("init();", 1)[0]
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  body: { dataset: {} },
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", textContent: "", hidden: false,
    classList: { toggle() {}, add() {}, remove() {} }, addEventListener() {},
  },
  querySelectorAll: () => [],
};
const location = { href: "http://127.0.0.1:8765/", search: "", hash: "" };
const window = { location };
const localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const fetch = async () => ({ ok: true, status: 200, text: async () => "{}" });
""" + js + r"""
render = () => {};
renderAuto = () => {};
toast = () => {};

(() => {
  S.mode = "live";
  S.activeProjectId = "prj_a560df283330407da858d11b98d133ab";
  S.projects = [{
    project_id: "prj_a560df283330407da858d11b98d133ab",
    name: "教务系统-全链路实测v2.0",
    req_run_id: "run_edu_v2",
    lifecycle: "running",
  }];
  S.job = null;
  S.runDetail = null;

  const baseProgress = () => ({
    status: "waiting_human",
    phase: "execution",
    plan_id: "PLAN-EDU",
    plan_version: 1,
    total: 30,
    done: 30,
    spec: { spec_id: "SPEC-EDU", version: 2, status: "confirmed", hash: "sha256:edu" },
    tasks: [{ task_id: "T1", name: "核心实现", kind: "code", status: "done", depends_on: [] }],
    edges: [],
    layers: [["T1"]],
    delivery: null,
    delivery_gate: { can_confirm: false, evidence_ref: "ev_tacc_8_8" },
    waiting_on: { gate_type: "task_failed", object_id: "FR-R2", reason: "最终评审发现阻断项" },
  });

  // 1. 现场复现：30/30 完成、t_acc_passed + delivery_gate.evidence_ref + waiting_on FR-R2 -> delivery 为 waiting
  S.progress = baseProgress();
  S.events = [
    { seq: 1, ts: "2026-12-23T01:00:00Z", action: "t_acc_started", object_id: "T-ACC", detail: "start" },
    { seq: 2, ts: "2026-12-23T01:05:00Z", action: "t_acc_passed", object_id: "T-ACC", detail: "8/8 passed" },
    { seq: 3, ts: "2026-12-23T01:06:00Z", action: "final_review_started", object_id: "FR-R2", detail: "reviewing" },
  ];
  let byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  assert.equal(byKey.delivery.state, "waiting");
  assert.match(byKey.delivery.meta, /FR-R2/);

  let ctx = panContext();
  assert.equal(ctx.stages.delivery.state, "waiting");
  const compactWait = buildCompactOverview(ctx);
  assert.match(compactWait.svg, /data-state="waiting" data-node-id="stage-delivery"/);
  assert.match(compactWait.svg, /data-state="waiting" data-node-id="gate-delivery"/);
  assert.match(compactWait.svg, /FR-R2/);
  const dlvSubWait = buildSubgraph("delivery", ctx);
  assert.match(dlvSubWait.svg, /data-state="waiting" data-node-id="gate-delivery"/);

  // 2. T-ACC-R1 / t_acc_failed / delivery_confirm 人工门同样标为 waiting
  for (const wait of [
    { gate_type: "t_acc_failed", object_id: "T-ACC" },
    { gate_type: "task_failed", object_id: "T-ACC-R1" },
    { gate_type: "delivery_confirm", object_id: "DLV-1" },
  ]) {
    S.progress = { ...baseProgress(), waiting_on: wait, delivery_gate: null };
    S.events = [];
    byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
    assert.equal(byKey.delivery.state, "waiting", `waiting_on=${JSON.stringify(wait)} should be waiting`);
  }

  // 3. T-ACC 或 final_review 正在执行中（无人工门等待）-> running
  S.progress = { ...baseProgress(), status: "running", waiting_on: null };
  S.events = [{ seq: 1, ts: "2026-12-23T01:00:00Z", action: "final_review_started", object_id: "FR-R1" }];
  byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  assert.equal(byKey.delivery.state, "running");
  ctx = panContext();
  const compactRun = buildCompactOverview(ctx);
  assert.match(compactRun.svg, /data-state="running" data-node-id="stage-delivery"/);
  assert.match(compactRun.svg, /data-state="running" data-node-id="gate-delivery"/);

  // 4. 已确认交付（status === "completed"）-> done
  S.progress = { ...baseProgress(), status: "completed", waiting_on: null };
  byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  assert.equal(byKey.delivery.state, "done");
  ctx = panContext();
  const compactDone = buildCompactOverview(ctx);
  assert.match(compactDone.svg, /data-state="done" data-node-id="stage-delivery"/);
  assert.match(compactDone.svg, /data-state="done" data-node-id="gate-delivery"/);

  // 5. 真正未进入交付验收阶段（无 T-ACC/final_review 事件、无 evidence_ref、无交付人工门）-> pending
  S.progress = {
    ...baseProgress(),
    status: "running",
    phase: "execution",
    done: 10,
    tasks: [{ task_id: "T1", name: "核心实现", kind: "code", status: "running", depends_on: [] }],
    delivery: null,
    delivery_gate: null,
    waiting_on: null,
  };
  S.events = [{ seq: 1, ts: "2026-12-23T00:10:00Z", action: "task_dispatched", object_id: "T1" }];
  byKey = Object.fromEntries(displayStages().map((s) => [s.key, s]));
  assert.equal(byKey.delivery.state, "pending");
  ctx = panContext();
  const compactPending = buildCompactOverview(ctx);
  assert.match(compactPending.svg, /data-state="pending" data-node-id="stage-delivery"/);
  assert.match(compactPending.svg, /data-state="pending" data-node-id="gate-delivery"/);
})();
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_a1_feedback_drawer_anchors_and_api_wiring(self):
        """A1 局部返修反馈抽屉的页面锚点、状态对象与接口契约。"""
        web = ROOT / "modules" / "visualization" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        for anchor in ('id="feedbackModal"', 'id="fbTabNatural"', 'id="fbTabManual"',
                       'id="fbItemsList"', 'id="fbAddItem"', 'id="fbSubmitPlan"',
                       'id="fbActiveDetail"', 'id="fbManualTasks"', 'id="fbManualReason"'):
            self.assertIn(anchor, html, f"index.html 缺少反馈抽屉锚点 {anchor}")
        for token in (
            "feedbackForm:",
            "/api/feedback",
            "/api/feedback/plan",
            "/api/iterations/",
            "expected_feedback_revision",
            "expected_draft_hash",
            "expected_workspace_hash",
            "expected_delivery_id",
            "idempotency_key",
            "PREVIEW_STOP_FAILED",
            "一键回滚到迭代前快照",
            "提意见 / 迭代优化",
            "rollbackToCheckpoint",
            "feedback_checks",
        ):
            self.assertIn(token, js, f"app.js 缺少 A1 反馈抽屉关键实现 {token}")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证 R21 阶段条迭代隔离与 renderSignature")
    def test_r21_iteration_stage_isolation_and_render_signature(self):
        """R21：新迭代开始时 computeStages() 不混入上一轮验收事件；renderSignature() 响应反馈与迭代字段变化。"""
        js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8").rsplit("init();", 1)[0]
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const document = {
  body: { dataset: {} },
  querySelector: key => nodes[key] ||= {
    dataset: {}, options: [], innerHTML: "", textContent: "", hidden: false,
    classList: { toggle() {}, add() {}, remove() {} }, addEventListener() {},
  },
  querySelectorAll: () => [],
};
const location = { href: "http://127.0.0.1:8765/", search: "", hash: "" };
const window = { location };
const localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const fetch = async () => ({ ok: true, status: 200, text: async () => "{}" });
""" + js + r"""
render = () => {};
renderAuto = () => {};
toast = () => {};

(() => {
  S.mode = "live";
  S.activeProjectId = "prj_iter_r21";
  S.projects = [{
    project_id: "prj_iter_r21",
    name: "局部返修迭代隔离验证工程",
    req_run_id: "run_iter_1",
    lifecycle: "running",
  }];
  S.job = null;
  S.runDetail = null;

  const baseProgress = () => ({
    status: "running",
    phase: "execution",
    plan_id: "PLAN-R21",
    plan_version: 1,
    total: 4,
    done: 2,
    iteration_id: "IT-002",
    iteration_phase: "executing",
    iteration_start_seq: 16,
    feedback_revision: 3,
    active_feedback_id: "FB-001",
    feedback_status: "executing",
    spec: { spec_id: "SPEC-R21", version: 1, status: "confirmed", hash: "sha256:r21" },
    tasks: [
      { task_id: "T1", name: "任务1", kind: "code", status: "done", depends_on: [] },
      { task_id: "T2", name: "任务2", kind: "code", status: "running", depends_on: ["T1"] },
    ],
    edges: [],
    layers: [["T1"], ["T2"]],
    delivery: null,
    delivery_gate: { can_confirm: false, evidence_ref: null, evidence_hash: "ev_old" },
    waiting_on: null,
  });

  // 1. R21：上一轮交付/验收事件在 seq 10~15，新迭代 iteration_start_seq = 16 且 status = "running"
  //    computeStages() 绝不能把上一轮事件误判为本轮已进入或已完成交付阶段
  S.progress = baseProgress();
  S.events = [
    { seq: 1, ts: "2026-12-23T01:00:00Z", action: "plan_validated", object_id: "PLAN-R21" },
    { seq: 2, ts: "2026-12-23T01:01:00Z", action: "graph_built", object_id: "G-1" },
    { seq: 3, ts: "2026-12-23T01:02:00Z", action: "task_dispatched", object_id: "T1" },
    { seq: 10, ts: "2026-12-23T01:10:00Z", action: "t_acc_started", object_id: "T-ACC" },
    { seq: 11, ts: "2026-12-23T01:11:00Z", action: "t_acc_passed", object_id: "T-ACC" },
    { seq: 12, ts: "2026-12-23T01:12:00Z", action: "final_review_started", object_id: "FR-1" },
    { seq: 13, ts: "2026-12-23T01:13:00Z", action: "final_review_passed", object_id: "FR-1" },
    { seq: 15, ts: "2026-12-23T01:15:00Z", action: "delivery_created", object_id: "DLV-001" },
    { seq: 16, ts: "2026-12-23T01:20:00Z", action: "task_dispatched", object_id: "T2" },
  ];
  let byKey = Object.fromEntries(computeStages().map((s) => [s.key, s]));
  assert.equal(byKey.delivery.state, "pending", "新迭代刚启动时不应受上一轮 seq<16 验收/交付事件污染");
  assert.equal(byKey.delivery.meta, "未开始");
  assert.equal(byKey.delivery.at, null);

  // 2. 当本轮产生 seq >= 16 的 t_acc_started 时，delivery 阶段应正确进入 running
  S.events.push({ seq: 17, ts: "2026-12-23T01:25:00Z", action: "t_acc_started", object_id: "T-ACC" });
  byKey = Object.fromEntries(computeStages().map((s) => [s.key, s]));
  assert.equal(byKey.delivery.state, "running");
  assert.equal(byKey.delivery.meta, "T-ACC 验收中");
  assert.equal(byKey.delivery.at, "2026-12-23T01:25:00Z");

  // 3. renderSignature() 必须随 feedback_revision / active_feedback_id / feedback_status /
  //    iteration_id / iteration_phase / delivery.delivery_id / delivery_gate.evidence_hash 变化而变化
  S.progress = baseProgress();
  const sig0 = renderSignature();

  S.progress = { ...baseProgress(), feedback_revision: 4 };
  assert.notEqual(renderSignature(), sig0, "feedback_revision 变化应触发 renderSignature 变化");

  S.progress = { ...baseProgress(), active_feedback_id: "FB-002" };
  assert.notEqual(renderSignature(), sig0, "active_feedback_id 变化应触发 renderSignature 变化");

  S.progress = { ...baseProgress(), feedback_status: "verifying" };
  assert.notEqual(renderSignature(), sig0, "feedback_status 变化应触发 renderSignature 变化");

  S.progress = { ...baseProgress(), iteration_id: "IT-003" };
  assert.notEqual(renderSignature(), sig0, "iteration_id 变化应触发 renderSignature 变化");

  S.progress = { ...baseProgress(), iteration_phase: "verifying" };
  assert.notEqual(renderSignature(), sig0, "iteration_phase 变化应触发 renderSignature 变化");

  S.progress = { ...baseProgress(), delivery: { delivery_id: "DLV-002", status: "draft" } };
  const sigDlv1 = renderSignature();
  S.progress = { ...baseProgress(), delivery: { delivery_id: "DLV-003", status: "draft" } };
  assert.notEqual(renderSignature(), sigDlv1, "delivery_id 变化应触发 renderSignature 变化");

  S.progress = { ...baseProgress(), delivery_gate: { can_confirm: false, evidence_ref: null, evidence_hash: "ev_new" } };
  assert.notEqual(renderSignature(), sig0, "delivery_gate.evidence_hash 变化应触发 renderSignature 变化");
})();
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_a2_a3_new_feature_and_baseline_approval_wiring(self):
        """A2/A3：新增功能规格升版反馈项、spec_diff 渲染与测试基线升版审批接线。"""
        web = ROOT / "modules" / "visualization" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        self.assertIn(".baseline-approval-card", html)
        self.assertIn(".fb-feature-banner", html)
        for token in (
            '<option value="new_feature"',
            "新增功能（合规规格升版）",
            "新增功能 · 规格升版",
            "spec_review",
            "spec_diff",
            "added_modules",
            "added_acceptance_ids",
            "preserved_acceptance_ids",
            "added_task_ids",
            "renumbered",
            "确认规格升版（随后进入新计划审批）",
            'baseline_approval: "测试基线升版审批"',
            "baselineApprovalCard",
            "submitBaselineApproval",
            "/approve-baseline",
            "批准测试基线升版并重新验收",
            "human:成员6",
        ):
            self.assertIn(token, js, f"app.js 缺少 A2/A3 关键实现 {token}")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证 A2/A3 运行时渲染与审批接口")
    def test_a2_a3_new_feature_draft_and_baseline_approval_runtime(self):
        """A2/A3 运行时验证：new_feature 选项与 spec_diff 卡片渲染、baseline_approval 门禁与 approve-baseline 调用。"""
        js = (ROOT / "modules" / "visualization" / "web" / "app.js").read_text(encoding="utf-8").rsplit("init();", 1)[0]
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
const makeNode = () => ({
  dataset: {}, options: [], innerHTML: "", textContent: "", value: "", hidden: false, disabled: false, title: "",
  classList: { toggle() {}, add() {}, remove() {} },
  setAttribute() {},
  addEventListener() {},
});
const document = {
  body: { dataset: {} },
  querySelector: key => nodes[key] ||= makeNode(),
  querySelectorAll: () => [],
};
const location = { href: "http://127.0.0.1:8765/", search: "", hash: "" };
const window = { location };
const localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const requests = [];
const fetch = async (path, opts = {}) => {
  requests.push({ path, method: opts.method || "GET", headers: opts.headers || {}, body: opts.body || "" });
  if (path === "/api/feedback/plan") {
    return { ok: true, status: 200, text: async () => JSON.stringify({ feedback_id: "FB-FEAT-1" }) };
  }
  if (path.endsWith("/approve-baseline")) {
    return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true, iteration_id: "IT-009" }) };
  }
  return { ok: true, status: 200, text: async () => "{}" };
};
""" + js + r"""
render = () => {};
renderAuto = () => {};
toast = () => {};
pollProgress = async () => {};
refreshFeedbackDrawer = async () => {};

(async () => {
  S.mode = "live";
  S.activeProjectId = "prj_a23";
  S.activeEpoch = 7;

  // 1. new_feature 选项渲染与提交
  S.feedbackForm.items = [{
    kind: "new_feature",
    title: "新增导出报表功能",
    description: "支持按月导出 CSV 与 PDF 报表",
    page_or_route: "/reports",
    expected_behavior: "点击导出生成文件",
    error_log: "",
  }];
  renderFeedbackFormItems();
  const itemsHtml = $("#fbItemsList").innerHTML;
  assert.match(itemsHtml, /value="new_feature"[^>]*selected/);
  assert.match(itemsHtml, /新增功能（合规规格升版）/);

  await submitFeedbackPlan();
  const planReq = requests.find((r) => r.path === "/api/feedback/plan");
  assert.ok(planReq, "应调用 /api/feedback/plan");
  assert.equal(JSON.parse(planReq.body).items[0].kind, "new_feature");

  // 2. Step 2 mode === "feature" 变更计划卡片渲染
  S.feedbackForm.detailData = {
    feedback: { feedback_id: "FB-FEAT-1", status: "ready", revision: 2, items: [{ kind: "new_feature", title: "新增导出报表功能", description: "支持导出" }] },
    draft: {
      mode: "feature",
      change_id: "CHG-FEAT-1",
      draft_hash: "sha256:feat1",
      summary: "新增报表导出模块并扩展验收项",
      classification: {
        tier: "feature",
        reasons: ["涉及新增业务模块与验收标准"],
        required_approvals: ["spec_review", "plan_approval", "baseline_approval"],
      },
      spec_diff: {
        added_modules: ["MOD-REPORT"],
        modified_modules: ["MOD-UI"],
        added_acceptance_ids: ["ACC-201", "ACC-202"],
        preserved_acceptance_ids: ["ACC-001", "ACC-002", "ACC-003"],
      },
      impact: {
        retained_task_ids: ["T1", "T2"],
        reopened_task_ids: ["T3"],
        added_task_ids: ["T4", "T5"],
        renumbered: { "T4_old": "T4" },
      },
      allowed_write_paths: ["src/report.py"],
      protected_paths: ["tests/baseline.py"],
    },
  };
  renderFeedbackDetailAndHistory();
  const detailHtml = $("#fbActiveDetail").innerHTML;
  assert.match(detailHtml, /新增功能 · 规格升版/);
  assert.match(detailHtml, /spec_review → plan_approval → baseline_approval/);
  assert.match(detailHtml, /MOD-REPORT/);
  assert.match(detailHtml, /ACC-201/);
  assert.match(detailHtml, /3<\/strong> 项旧验收标准保持不变/);
  assert.match(detailHtml, /T4, T5/);
  assert.match(detailHtml, /T4_old → T4/);
  assert.match(detailHtml, /确认规格升版（随后进入新计划审批）/);

  // 3. baseline_approval 门禁标签、顶栏提示与审批表单/接口接线
  assert.equal(GATE_LABEL.baseline_approval, "测试基线升版审批");
  assert.equal(humanGateTitle("baseline_approval"), "测试基线升版审批");
  assert.equal(gateStage("baseline_approval"), "delivery");

  S.progress = {
    status: "waiting_human",
    phase: "delivery",
    iteration_id: "IT-009",
    total: 5,
    done: 5,
    tasks: [],
    waiting_on: {
      gate_type: "baseline_approval",
      object_id: "IT-009",
      reason: "新功能新增 tests/test_report.py，需人工确认测试基线升版",
    },
    baseline_approval: {
      required: true,
      changed_files: ["tests/test_report.py"],
      added_tests: ["test_export_csv"],
    },
  };
  renderTopbar();
  assert.equal($("#todoChip").hidden, false);
  assert.match($("#todoChip").textContent, /测试基线升版审批/);

  const cardHtml = baselineApprovalCard(S.progress);
  assert.match(cardHtml, /测试基线升版审批/);
  assert.match(cardHtml, /tests\/test_report\.py/);
  assert.match(cardHtml, /test_export_csv/);
  assert.match(cardHtml, /value="human:成员6"/);
  assert.match(cardHtml, /批准测试基线升版并重新验收/);

  // 理由为空时拦截，不发请求
  $("#baselineApprovedBy").value = "human:成员6";
  $("#baselineApprovalReason").value = "   ";
  const beforeCount = requests.length;
  await submitBaselineApproval();
  assert.equal(requests.length, beforeCount, "缺少理由时不应提交审批请求");
  assert.match(S.baselineApprovalForm.error, /必填/);

  // 填写理由后正常调用 POST /api/iterations/IT-009/approve-baseline
  $("#baselineApprovalReason").value = "已核对新增报表测试，批准基线升版";
  await submitBaselineApproval();
  const baReq = requests.find((r) => r.path === "/api/iterations/IT-009/approve-baseline");
  assert.ok(baReq, "应调用 /api/iterations/IT-009/approve-baseline");
  assert.equal(baReq.method, "POST");
  assert.equal(baReq.headers["X-IdeaFlow-Project"], "prj_a23");
  assert.equal(baReq.headers["X-IdeaFlow-Epoch"], "7");
  assert.deepEqual(JSON.parse(baReq.body), {
    approved_by: "human:成员6",
    reason: "已核对新增报表测试，批准基线升版",
  });
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

class EngineV2FrontendContractTest(unittest.TestCase):
    """v2.2.3 执行引擎升级（成员5前端与代理层）回归断言。"""

    def test_server_forwards_approver_token_and_v2_routes(self):
        import server as viz_server

        forwarded = viz_server._project_headers({
            "X-IdeaFlow-Project": "prj_v2",
            "X-IdeaFlow-Epoch": "3",
            "X-IdeaFlow-Approver-Token": "tok-member6-secret",
            "X-Arbitrary": "ignored",
        })
        self.assertEqual(forwarded, {
            "X-IdeaFlow-Project": "prj_v2",
            "X-IdeaFlow-Epoch": "3",
            "X-IdeaFlow-Approver-Token": "tok-member6-secret",
        })
        route_map = dict(viz_server.ROUTES)
        for prefix in ("/api/generations", "/api/recovery", "/api/baseline",
                       "/api/policy-migration", "/api/feature"):
            self.assertEqual(route_map.get(prefix), "orchestrator", f"缺少路由 {prefix}")
        src = (ROOT / "modules" / "visualization" / "server.py").read_text(encoding="utf-8")
        self.assertIn("X-IdeaFlow-Approver-Token", src)

    def test_html_css_js_v2_anchors(self):
        web = ROOT / "modules" / "visualization" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        css = (web / "app.css").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        for anchor in ('id="recoveryBanner"', 'data-recovery-banner', 'id="generationBar"', 'data-generation-bar'):
            self.assertIn(anchor, html)
        for style in (".recovery-banner", ".generation-bar", ".scope-chip", ".test-diff-pre"):
            self.assertIn(style, css)
        for token in (
            "isRecoveryBlocked",
            "renderGenerationAndRecoveryBars",
            "X-IdeaFlow-Approver-Token",
            "feature_change_manifest",
            "authorization_diff",
            "test_source_diff",
            "data-scope-kind",
            "data-historical-retained",
            "data-feature-task",
        ):
            self.assertIn(token, js, f"app.js 缺少 {token}")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行 v2.2.3 前端行为回归")
    def test_v2_recovery_dual_generation_and_approver_token_flow(self):
        js_path = ROOT / "modules" / "visualization" / "web" / "app.js"
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const js = fs.readFileSync(process.argv[2], "utf-8");
const nodes = new Map();
function makeEl(id) {
  const el = {
    id, hidden: true, innerHTML: "", textContent: "", value: "", dataset: {},
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  nodes.set("#" + id, el);
  return el;
}
for (const id of ["recoveryBanner", "generationBar", "baselineApprovedBy", "baselineApproverToken", "baselineApprovalReason"]) {
  makeEl(id);
}

const requests = [];
let nextResponse = { ok: true, status: 200, body: { ok: true } };
const ctx = vm.createContext({
  console,
  encodeURIComponent,
  JSON,
  Date,
  Map,
  Set,
  Math,
  Array,
  Object,
  String,
  Boolean,
  Number,
  Error,
  $: (sel) => nodes.get(sel) || null,
  esc: (s) => String(s == null ? "" : s),
  icon: (name) => `[${name}]`,
  setHTMLIfChanged: (el, html) => { el.innerHTML = html; return true; },
  toast: () => {},
  render: () => {},
  pollProgress: async () => {},
  refreshFeedbackDrawer: async () => {},
  errorMessage: (e) => (e && e.message) || String(e || ""),
  isBaselineApprovalPending: (s) => Boolean(s && s.waiting_on && s.waiting_on.gate_type === "baseline_approval"),
  S: {
    mode: "live",
    activeProjectId: "prj_v2",
    activeEpoch: 5,
    generationView: "active",
    feedbackForm: { open: false },
    baselineApprovalForm: { approvedBy: "human:成员6", approverToken: "", reason: "", submitting: false, error: "" },
    progress: {},
  },
  viewState: () => ctx.S.progress,
  api: async (path, opts) => {
    requests.push({ path, opts });
    if (!nextResponse.ok) {
      const err = new Error(nextResponse.body.message || "ERR");
      err.status = nextResponse.status;
      err.body = nextResponse.body;
      throw err;
    }
    return nextResponse.body;
  },
});

const sliceBetween = (startToken, endToken) => {
  const i = js.indexOf(startToken);
  const j = js.indexOf(endToken, i);
  assert.ok(i >= 0 && j > i, `找不到切片 ${startToken} .. ${endToken}`);
  return js.slice(i, j);
};

vm.runInContext(sliceBetween("function isRecoveryBlocked(", "function renderStageHead("), ctx);
vm.runInContext(sliceBetween("function baselineApprovalCard(", "function deliveryGateCard("), ctx);

(async () => {
  // 1. Dual-generation & repair_origin rendering
  ctx.S.progress = {
    last_delivered_generation: { generation_id: "gen-1", status: "delivered" },
    active_generation: { generation_id: "gen-1", status: "active" },
    pending_generation: { generation_id: "gen-2", status: "awaiting_baseline_approval" },
    repair_origin: "t_acc_failed",
    recovery_state: "normal",
  };
  ctx.renderGenerationAndRecoveryBars();
  assert.equal(nodes.get("#recoveryBanner").hidden, true);
  assert.equal(nodes.get("#generationBar").hidden, false);
  assert.match(nodes.get("#generationBar").innerHTML, /gen-1/);
  assert.match(nodes.get("#generationBar").innerHTML, /gen-2/);
  assert.match(nodes.get("#generationBar").innerHTML, /首次 T-ACC 失败/);

  // 2. Gate 2 card renders candidate_hash, policy_migration_hash, test_source_diff & token input
  ctx.S.progress = {
    iteration_id: "IT-012",
    waiting_on: { gate_type: "baseline_approval", object_id: "IT-012" },
    baseline_approval: {
      baseline_version: 2,
      candidate_hash: "abcdef0123456789abcdef0123456789",
      policy_migration_hash: "mig-999",
      added_tests: ["tests/test_auth_feature.py"],
      test_source_diff: "+ def test_login_ok(): pass",
    },
  };
  const card = ctx.baselineApprovalCard(ctx.S.progress);
  assert.match(card, /政策迁移 v2→v3/);
  assert.match(card, /abcdef0123456789/);
  assert.match(card, /data-test-source-diff/);
  assert.match(card, /data-baseline-approver-token/);

  // 3. Submit with X-IdeaFlow-Approver-Token & candidate_hash
  nodes.get("#baselineApprovedBy").value = "human:成员6";
  nodes.get("#baselineApproverToken").value = "secret-member6-token";
  nodes.get("#baselineApprovalReason").value = "核对新增认证测试无误";
  await ctx.submitBaselineApproval();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, "/api/iterations/IT-012/approve-baseline");
  assert.equal(requests[0].opts.headers["X-IdeaFlow-Approver-Token"], "secret-member6-token");
  assert.equal(JSON.parse(requests[0].opts.body).candidate_hash, "abcdef0123456789abcdef0123456789");

  // 4. 403 auth failure surfaces explicit 403 message
  nextResponse = { ok: false, status: 403, body: { message: "invalid approver token" } };
  nodes.get("#baselineApprovalReason").value = "重试审批";
  await ctx.submitBaselineApproval();
  assert.match(ctx.S.baselineApprovalForm.error, /403/);

  // 5. RECOVERY_REQUIRED / DB_RECOVERY_REQUIRED shows blocking banner & blocks approval
  ctx.S.progress = {
    recovery_state: "db_recovery_required",
    recovery_reason: "WAL checkpoint 未完成且已恢复写入",
    recovery_blocker: { backup_path: "control/db_backup.sqlite" },
    iteration_id: "IT-012",
    waiting_on: { gate_type: "baseline_approval", object_id: "IT-012" },
  };
  ctx.renderGenerationAndRecoveryBars();
  assert.equal(nodes.get("#recoveryBanner").hidden, false);
  assert.match(nodes.get("#recoveryBanner").innerHTML, /DB_RECOVERY_REQUIRED/);
  assert.match(nodes.get("#recoveryBanner").innerHTML, /control\/db_backup\.sqlite/);
  const reqCountBeforeBlocked = requests.length;
  await ctx.submitBaselineApproval();
  assert.equal(requests.length, reqCountBeforeBlocked, "恢复阻断时不得发送审批请求");
})().catch((err) => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-", str(js_path)], input=script.encode("utf-8"),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_p0_manual_required_guide_overlay_race_409_and_project_sel_sync(self):
        """P0-A/B/C/D 行为回归：manual_required 指引、review_defects_pending 解除遮挡、同代轮询竞态、409 精确范围、#projectSel 失败回正。"""
        js_path = ROOT / "modules" / "visualization" / "web" / "app.js"
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[2], "utf8");
const code = src.slice(0, src.lastIndexOf("init();")) + "\nthis.S = S;\n";

const nodes = new Map();
function makeNode(id) {
  const n = {
    id, hidden: false, textContent: "", innerHTML: "", value: "", title: "",
    dataset: {}, style: {}, className: "",
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, querySelector() { return makeNode(id + ":q"); },
    querySelectorAll() { return []; }, setAttribute() {}, removeAttribute() {},
    closest() { return null; },
  };
  nodes.set(id, n);
  return n;
}
[
  "#overlay", "#overlayTitle", "#overlayText", "#overlayRetry", "#overlayNewRun",
  "#projectSel", "#runSel", "#fileModal", "#view-graph", "#view-board", "#view-process",
  "#stageRail", "#inspector", "#topbar", "#toast", "#statusBar", "#recoveryBanner",
].forEach(makeNode);

let fetchImpl = async () => ({ ok: true, status: 200, text: async () => "{}" });
const timers = [];
const ctx = vm.createContext({
  console, setTimeout: (fn, ms) => { const id = timers.length + 1; timers.push({ id, fn, ms, cleared: false }); return id; },
  clearTimeout: (id) => { const t = timers.find((x) => x.id === id); if (t) t.cleared = true; },
  setInterval: () => 0, clearInterval: () => {},
  AbortController, URL, URLSearchParams, Date, Math, JSON, Object, Array, Set, Map, Promise, Error, RegExp, String, Number, Boolean,
  location: { href: "http://127.0.0.1:8780/", search: "", pathname: "/" },
  history: { replaceState() {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  document: {
    querySelector: (sel) => nodes.get(sel) || makeNode(sel),
    querySelectorAll: () => [],
    addEventListener() {},
    body: makeNode("body"),
  },
  window: { addEventListener() {} },
  fetch: (...args) => fetchImpl(...args),
});
vm.runInContext(code, ctx);
ctx.render = () => {};
ctx.renderAuto = () => {};
ctx.toast = () => {};
ctx.refreshProjects = async () => {};
ctx.refreshReqRuns = async () => {};
ctx.loadJob = async () => {};

(async () => {
  // P0-A: manual_required guidance card without unlocking can_confirm
  ctx.S.mode = "live";
  ctx.S.progress = {
    status: "delivery_pending",
    delivery_gate: { can_confirm: false, technical_verified: false, reasons: ["最终语义评审未通过（manual_required）"] },
    delivery_checks: {
      final_review: {
        status: "manual_required",
        verdict: "manual_required",
        summary: "最终语义评审超时",
        counts: { blocking: 0, total: 0 },
        errors: ["TimeoutError: cli timed out"],
      },
    },
    tasks: [{ task_id: "T-1", status: "done" }],
  };
  const gateHtml = ctx.deliveryGateCard();
  assert.match(gateHtml, /data-manual-review-guide="1"/);
  assert.match(gateHtml, /重新运行最终评审/);
  assert.match(gateHtml, /查看评审报告与证据/);
  assert.equal(ctx.S.progress.delivery_gate.can_confirm, false);

  // P0-B: review_defects_pending hides #overlay & renders non-blocking banner, while other error keeps #overlay visible
  ctx.S.job = { state: "error", error: { stop_reason: "review_defects_pending", message: "审查发现新缺陷", remaining_issues: [{ text: "缺少边界校验" }] } };
  ctx.renderOverlay();
  assert.equal(nodes.get("#overlay").hidden, true, "review_defects_pending 不应拉起全屏 #overlay");
  const banner = ctx.reviewDefectsBannerHtml(ctx.S.job);
  assert.match(banner, /data-review-defects-banner="1"/);

  ctx.S.job = { state: "error", error: { stop_reason: "fatal_crash", message: "致命错误" } };
  ctx.renderOverlay();
  assert.equal(nodes.get("#overlay").hidden, false, "其他 error 状态仍应显示 #overlay");

  // P0-D: failed switchProject snaps #projectSel.value back to S.activeProjectId even when projSig unchanged
  ctx.S.activeProjectId = "proj-A";
  ctx.S.activeEpoch = 1;
  ctx.S.projects = [
    { project_id: "proj-A", name: "工程A", lifecycle: "idle" },
    { project_id: "proj-B", name: "工程B", lifecycle: "idle" },
  ];
  ctx.renderTopbar();
  const sel = nodes.get("#projectSel");
  assert.equal(sel.value, "proj-A");
  sel.value = "proj-B"; // user selects proj-B in DOM
  fetchImpl = async () => ({ ok: false, status: 500, text: async () => JSON.stringify({ error: "SWITCH_FAILED", message: "boom" }) });
  await ctx.switchProject("proj-B");
  assert.equal(ctx.S.activeProjectId, "proj-A");
  assert.equal(sel.value, "proj-A", "切换失败后 #projectSel 必须回正为当前活动工程");

  // P0-C (R01): in-flight pollProgress returning old project A data is discarded after switchProject starts
  let resolveOldPoll;
  fetchImpl = (path) => {
    if (String(path).startsWith("/api/progress")) {
      return new Promise((resolve) => { resolveOldPoll = resolve; });
    }
    if (String(path).includes("/switch")) {
      return Promise.resolve({
        ok: true, status: 200,
        text: async () => JSON.stringify({
          project: { project_id: "proj-B", name: "工程B", lifecycle: "idle" },
          active_project_id: "proj-B", active_epoch: 2,
          progress: { project_id: "proj-B", active_epoch: 2, status: "created" },
        }),
      });
    }
    return Promise.resolve({ ok: true, status: 200, text: async () => "{}" });
  };
  const oldPollPromise = ctx.pollProgress();
  // Start switchProject while oldPoll is in flight
  const swPromise = ctx.switchProject("proj-B");
  // Resolve old poll with stale proj-A data
  resolveOldPoll({
    ok: true, status: 200,
    text: async () => JSON.stringify({ project_id: "proj-A", active_epoch: 1, status: "running" }),
  });
  await oldPollPromise;
  // Also ensure subsequent progress inside applyProjectSnapshot returns proj-B
  fetchImpl = async () => ({
    ok: true, status: 200,
    text: async () => JSON.stringify({ project_id: "proj-B", active_epoch: 2, status: "created" }),
  });
  await swPromise;
  assert.equal(ctx.S.activeProjectId, "proj-B");
  assert.equal(ctx.S.progress.project_id, "proj-B", "旧轮询不得覆盖新工程状态");

  // P0-C (R02): non-local sustained 409 CHANGE_WRITER_ACTIVE exhausts bounded retries and surfaces progress error
  ctx.S.errors.progress = null;
  let syncCalls = 0;
  ctx.syncProjectContext = async () => { syncCalls += 1; };
  fetchImpl = async () => ({
    ok: false, status: 409,
    text: async () => JSON.stringify({ error: "CHANGE_WRITER_ACTIVE", message: "工程写操作正在进行" }),
  });
  for (let i = 0; i < 4; i += 1) {
    await ctx.pollProgress();
  }
  assert.equal(syncCalls, 3, "非本地 409 应有界重试 3 次并触发上下文同步");
  assert.ok(ctx.S.errors.progress && ctx.S.errors.progress.code === "CHANGE_WRITER_ACTIVE",
    "重试耗尽后必须暴露 progress 错误，不得无限静默");
})().catch((err) => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-", str(js_path)], input=script.encode("utf-8"),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
