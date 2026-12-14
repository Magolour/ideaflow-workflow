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
                      "artifact=spec-md", "artifact=spec-input", "confirmed_by: confirmedBy"):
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

        for path in ("/api/job", "/api/job/answer", "/api/job/pause", "/api/job/resume"):
            self.assertEqual(resolve(path), "requirements", f"{path} 没落到需求模块")

    def test_requirement_pending_shows_in_rail_and_todo_chip(self):
        """需求侧 awaiting_human 时：左栏讨论显示待答/阻断，顶栏芯片给出需求待答并点击跳到讨论。"""
        for token in ("reqPending", "reqBlocking", "awaitingAnswer",
                      "待答 ${reqPending.length} 项（阻断 ${reqBlocking} 项）",
                      "待处理：需求待答", "等待人工处理：${reqPending.length} 项待答"):
            self.assertIn(token, self.js, f"需求待答提示缺少 {token}")
        self.assertIn('if (reqPendingNow.length) { selectStage("discussion"); return; }', self.js)

    def test_spec_import_run_preserves_stage_progress_and_scaffold_gate_actions(self):
        """入口 2 直接导入规格启动编排后，左栏与阶段标题不得被洗白成未开始；scaffold_failed 需提供重试入口。"""
        self.assertIn(
            "if (!fullReplay() && !viewJob() && !viewRunDetail() && !(viewState() && (viewState().total || viewState().plan_id)))",
            self.js,
        )
        self.assertIn('scaffold_failed: "execution"', self.js)
        self.assertIn('waitStage !== S.stage', self.js)
        self.assertIn('重试检查', self.js)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 做语法检查")
    def test_app_js_parses(self):
        result = subprocess.run(["node", "--check", str(self.web / "app.js")],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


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


if __name__ == "__main__":
    unittest.main()
