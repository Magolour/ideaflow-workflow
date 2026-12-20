"""前端失败恢复展示：明确恢复任务、预算耗尽不显示普通重试。"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "modules" / "visualization" / "web" / "app.js"


@unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证失败恢复界面")
class RetryUiTest(unittest.TestCase):
    def test_recovery_task_and_budget_block_are_rendered(self):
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
const fetch = async url => {
  if (String(url).includes("/api/job/retry")) return { ok: true, status: 200, json: async () => ({ ok: true }) };
  return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };
};
""" + js + r"""
render = () => {};
const toasts = [];
toast = (msg, tone) => toasts.push({ msg, tone });
pollProgress = async () => {};
loadHealth = async () => {};
loadJob = async () => {};

(async () => {
  S.mode = "live";
  S.view = "process";
  S.stage = "discussion";
  S.progress = {};
  S.job = {
    id: "job-e", state: "error", state_version: 2,
    error: {
      code: "REQUIREMENT_GATE_FAILED", message: "需求基线未通过发布门禁",
      failure_class: "repair_required", recoverable: true, retry_allowed: true,
      stop_reason: "protocol_recovery_failed", current_action: "协议恢复失败，保留阻塞",
      recovery_task: "protocol_repair", recovery_reason: "上次停在输出协议恢复失败",
      recovery_blocked_reason: "", budget_exhausted: false,
      remaining_issues: [], conflicts: [], total_calls: 22, attempt: 2,
      elapsed_ms: 1000,
    },
  };
  const info = jobFailureInfo(S.job);
  assert.equal(info.retryAllowed, true);
  assert.equal(info.recoveryTask, "protocol_repair");
  assert.equal(info.stopReason, "protocol_recovery_failed");
  assert.match(info.title, /协议恢复失败/);
  const detail = jobFailureDetailsHtml(info);
  assert.match(detail, /恢复任务/);
  assert.match(detail, /协议修复/);
  const errorHtml = stageJobError("需求分析失败", S.job);
  assert.match(errorHtml, /data-retry-job/);
  assert.match(errorHtml, /协议修复/);

  await retryFailedJob();
  assert.ok(toasts.some(row => /正在执行恢复任务：协议修复/.test(row.msg)), JSON.stringify(toasts));

  // 预算耗尽：不显示普通重试按钮，明确说明需追加预算。
  const exhausted = {
    ...S.job,
    error: {
      ...S.job.error,
      failure_class: "budget_exhausted", stop_reason: "budget_exhausted",
      retry_allowed: false, budget_exhausted: true,
      recovery_task: "budget_exhausted", recovery_reason: "累计调用或时间预算已耗尽",
      recovery_blocked_reason: "累计调用或时间预算已耗尽，未发起新的模型请求",
      current_action: "预算已耗尽",
    },
  };
  const info2 = jobFailureInfo(exhausted);
  assert.equal(info2.retryAllowed, false);
  assert.equal(info2.budgetExhausted, true);
  const html2 = stageJobError("需求分析失败", exhausted);
  assert.doesNotMatch(html2, /data-retry-job/);
  assert.match(html2, /预算不允许继续/);
  assert.match(html2, /显式追加预算/);

  const emptyTask = {...S.job, error: {...S.job.error, recovery_task: "", stop_reason: "no_progress"}};
  const html3 = stageJobError("需求分析失败", emptyTask);
  assert.match(html3, /data-retry-job/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=script.encode("utf-8"),
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
