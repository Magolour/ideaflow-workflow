"""前端：计划失败状态、恢复入口与请求绑定（真实 app.js 在 Node 中执行）。"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "modules" / "visualization" / "web" / "app.js"


@unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证计划失败状态")
class PlanFailureUiTest(unittest.TestCase):
    def test_plan_failure_keeps_spec_confirmed_and_exposes_recovery_with_binding(self):
        js = APP.read_text(encoding="utf-8").rsplit("init();", 1)[0]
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
let lastFetch = null;
const fetch = async (url, options) => {
  lastFetch = { url, options };
  return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };
};
""" + js + r"""
render = () => {};
toast = () => {};
selectStage = () => {};
pollProgress = async () => {};

(async () => {
  S.mode = "live";
  S.stage = "plan";
  S.view = "process";
  S.activeProjectId = "P-1";
  S.activeEpoch = 4;
  S.job = { id: "job-f", state: "done", live: true };
  const spec = {
    spec_id: "SPEC-F", version: 2, status: "confirmed", hash: "h-f",
    modules: [{ id: "M-01", name: "核心", estimate_days: 1, acceptance_items: ["ACC-1"] }],
  };
  S.jobResult = {
    run_id: "run-f", spec,
    audits: [{ spec_version: 2, passed: true, counts: { blocking: 0, major: 0, minor: 0 }, issues: [] }],
  };
  S.runDetail = { id: "run-f", ...S.jobResult };
  S.events = [];
  S.progress = {
    status: "created",
    spec: { spec_id: "SPEC-F", version: 2, status: "confirmed", hash: "h-f" },
    plan_generation: {
      status: "failed",
      error: "T2 依赖了不存在的任务 T0",
      request_meta: {
        project_id: "P-1", run_id: "run-f", spec_id: "SPEC-F",
        spec_version: "2", spec_hash: "h-f", attempt: "PA-1",
      },
      attempts: [{ status: "invalid", errors: ["T2 依赖了不存在的任务 T0"] }],
    },
    total: 0, tasks: [], layers: [], edges: [], waiting_on: null, plan_review: null,
  };

  const failure = planFailureInfo();
  assert.equal(failure.failed, true);
  assert.match(failure.error, /T0/);

  const gate = specHumanGate();
  assert.equal(gate.state, "done");
  assert.equal(gate.planFailed, true);
  assert.equal(gate.canSubmit, false);
  assert.match(gate.text, /计划生成失败/);

  const steps = handoffSteps();
  assert.deepEqual(steps.map(s => s.label), ["需求已发布", "规格已确认", "计划生成", "依赖分析", "等待审批"]);
  assert.equal(steps.find(s => s.key === "spec").done, true);
  assert.equal(steps.find(s => s.key === "plan").failed, true);

  const strip = handoffStrip();
  assert.match(strip, /失败原因/);
  assert.match(strip, /T0/);
  assert.match(strip, /data-recover-plan="1"/);
  assert.match(strip, /从计划生成恢复/);
  assert.doesNotMatch(strip, /等待上游完成/);

  assert.match(stageActions("plan"), /data-recover-plan="1"/);
  assert.match(stageActions("spec"), /data-recover-plan="1"/);

  const focus = planFocusCard();
  assert.match(focus, /计划生成失败/);
  assert.match(focus, /T0/);
  assert.match(focus, /从计划生成恢复/);
  assert.doesNotMatch(focus, /0\/0 个任务完成/);

  const exec = executionFocusCard([], { done: 0 }, 0);
  assert.match(exec, /尚无有效任务计划/);
  assert.match(exec, /T0/);
  assert.doesNotMatch(exec, /0\/0/);

  const stages = computeStages();
  const byKey = Object.fromEntries(stages.map(s => [s.key, s]));
  assert.equal(byKey.spec.state, "done");
  assert.equal(byKey.plan.state, "failed");
  assert.match(byKey.plan.meta, /计划生成失败/);
  assert.equal(byKey.graph.state, "blocked");
  assert.doesNotMatch(byKey.graph.meta, /未开始|等待上游完成/);
  assert.equal(byKey.execution.state, "blocked");
  assert.doesNotMatch(byKey.execution.meta, /未开始|等待上游完成/);

  const binding = {
    projectId: "P-1", projectEpoch: 4, runId: "run-f", specId: "SPEC-F",
    specVersion: 2, specHash: "h-f", attempt: "PA-2",
  };
  await requestPlanStart(binding, "run-f", false);
  assert.equal(lastFetch.url, "/api/start-from-run?run_id=run-f&codegen=off");
  const headers = lastFetch.options.headers;
  assert.equal(headers["X-IdeaFlow-Project"], "P-1");
  assert.equal(headers["X-IdeaFlow-Epoch"], "4");
  assert.equal(headers["X-IdeaFlow-Run-Id"], "run-f");
  assert.equal(headers["X-IdeaFlow-Spec-Id"], "SPEC-F");
  assert.equal(headers["X-IdeaFlow-Spec-Version"], "2");
  assert.equal(headers["X-IdeaFlow-Spec-Hash"], "h-f");
  assert.equal(headers["X-IdeaFlow-Plan-Attempt"], "PA-2");

  // 切换工程后旧请求/旧失败记录不能显示到新工程页面
  S.activeProjectId = "P-2";
  assert.equal(planFailureInfo().failed, false);
  assert.equal(handoffStrip(), "");
  const oldTrack = {
    stage: "start", projectId: "P-1", projectEpoch: 4,
    generation: workspaceGeneration, runId: "run-f",
  };
  S.activeProjectId = "P-1";
  assert.equal(handoffTrackCurrent(oldTrack), true);
  S.activeProjectId = "P-2";
  assert.equal(handoffTrackCurrent(oldTrack), false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
