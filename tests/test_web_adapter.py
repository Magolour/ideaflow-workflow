"""Minimal Web fixture and runtime adapter checks."""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import project_adapters  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "web_notes_app"


class WebFixtureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.adapter = project_adapters.WebAdapter()
        self.workspace = self.adapter.prepare_workspace(FIXTURE, self.root / "attempt-01")

    def test_service_without_ready_banner_or_json_contract(self):
        (self.root / "server.py").write_text("""
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == '/api/health' else 404)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')
HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()
""")
        runtime = {"delivery": "web_service", "url": "http://127.0.0.1:{port}/",
                   "start_command": ["python", "server.py", "{port}"], "health_path": "/api/health"}
        session = self.adapter.start(self.root, contract=runtime, timeout=2)
        try:
            health = self.adapter.health_check(session)
            self.assertEqual(health["status"], "passed")
            self.assertEqual(health["payload"], {"status": "ok"})
            session.contract["health_expect"] = {"status": 200, "json": {"ok": True}}
            self.assertEqual(self.adapter.health_check(session)["status"], "failed")
        finally:
            self.adapter.stop(session)

    def test_start_health_api_page_and_cleanup(self):
        checks = [
            {"id": "page-home", "type": "page", "path": "/",
             "must_contain": ["id=\"note-form\"", "id=\"note-input\"", "id=\"note-list\""]},
            {"id": "create-note", "type": "http", "method": "POST", "path": "/api/notes",
             "json": {"content": "hello"}, "expect_status": 201,
             "expect_json_contains": {"content": "hello"}},
            {"id": "list-notes", "type": "http", "method": "GET", "path": "/api/notes",
             "expect_status": 200, "expect_list_contains": {"items": {"content": "hello"}}},
            {"id": "reject-empty", "type": "http", "method": "POST", "path": "/api/notes",
             "json": {"content": "   "}, "expect_status": 400,
             "expect_json_contains": {"error": "内容不能为空"}},
        ]
        session = self.adapter.start(self.workspace, timeout=10)
        try:
            self.assertTrue(self.adapter.wait_ready(session, 5))
            self.assertEqual(self.adapter.health_check(session)["status"], "passed")
            result = self.adapter.run_functional_checks(session, checks)
            self.assertEqual(result["status"], "passed", result)
            self.assertEqual(self.adapter.resolve_repair_targets(result["checks"]), [])
        finally:
            self.adapter.stop(session)
        self.assertTrue(session.stopped)
        self.assertIsNotNone(session.process.poll())
        with self.assertRaises(Exception):
            project_adapters.urllib.request.urlopen(session.url + "/health", timeout=1)

    def test_broken_api_check_fails_with_evidence(self):
        main = self.workspace / "main.py"
        main.write_text(main.read_text(encoding="utf-8").replace(
            'self._json(200, {"items": list(NOTES)})',
            'self._json(500, {"error": "broken"})'), encoding="utf-8")
        session = self.adapter.start(self.workspace, timeout=10)
        try:
            result = self.adapter.run_functional_checks(session, [{
                "id": "list-notes", "type": "http", "method": "GET",
                "path": "/api/notes", "expect_status": 200,
            }])
            self.assertEqual(result["status"], "failed")
            evidence = self.adapter.collect_evidence(session, result)
            self.assertEqual(evidence["checks"]["checks"][0]["status_code"], 500)
            self.assertEqual(self.adapter.resolve_repair_targets(result["checks"]),
                             ["web/backend"])
        finally:
            self.adapter.stop(session)

    def test_browser_check_is_blocked_without_driver(self):
        session = self.adapter.start(self.workspace, timeout=10)
        try:
            with patch.dict(os.environ, {"IDEAFLOW_BROWSER_DRIVER": ""}, clear=False):
                result = self.adapter.run_functional_checks(session, [{
                    "id": "form-submit", "type": "browser", "action": "submit",
                }])
            self.assertEqual(result["status"], "blocked")
            self.assertIn("浏览器驱动不可用", result["blocked_reason"])
            self.assertEqual(result["checks"][0]["status"], "blocked")
        finally:
            self.adapter.stop(session)

    def test_startup_failure_does_not_leave_process(self):
        (self.workspace / "main.py").write_text("raise SystemExit(3)\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Web 启动失败"):
            self.adapter.start(self.workspace, timeout=5)

    def test_port_conflict_is_reported_and_cleaned(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            with self.assertRaisesRegex(RuntimeError, "Web 启动失败"):
                self.adapter.start(self.workspace,
                                   command=[sys.executable, "main.py", "--port", str(port)],
                                   timeout=5)
        finally:
            sock.close()


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class WebRepairContextTest(unittest.TestCase):
    def test_asset_repair_prompt_includes_frozen_requirements_and_constraints(self):
        import web_project
        spec = {
            "spec_id": "SPEC-REPAIR-001", "version": 1, "status": "confirmed",
            "app_type": "web", "architecture": "Python HTTP 后端 + HTML 前端",
            "hash": "a" * 64,
            "requirements": [{"id": "R-01", "text": "页面提交笔记并展示列表"}],
            "decisions": [{"id": "DEC-01", "requirement_ids": ["R-01"],
                           "scope": "笔记提交", "choice": "表单提交后刷新列表"}],
            "acceptance": [{"id": "ACC-01", "requirement_id": "R-01",
                            "criterion": "提交后页面显示内容", "input": "你好",
                            "expected": "你好", "module_ids": ["M-02"]}],
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "service",
                "launch": "http", "entry": "main.py", "offline": False,
                "allows_backend": True, "allows_network": True,
                "allows_external_dependencies": False, "required_artifacts": [],
                "source": "user_requirement",
                "references": {"requirements": ["R-01"]},
            },
            "constraints": ["不引入第三方依赖"],
            "non_goals": [{"text": "多用户登录"}],
            "not_adopted": [{"choice": "使用 React"}],
            "modules": [{"id": "M-02", "name": "页面", "requirement_ids": ["R-01"]}],
        }
        module = {
            "module_id": "MOD-M-02", "task_id": "T2", "file_path": "static/index.html",
            "import_path": "", "test_file": "", "language": "html",
            "responsibility": "渲染笔记表单和列表", "requirement_ids": ["R-01"],
            "acceptance_ids": ["ACC-01"], "decision_ids": ["DEC-01"],
            "exports": [], "allowed_imports": [],
        }
        scaffold = {"modules": [module], "assembly": {"entry_file": "main.py"}}
        profile = {"app_type": "web", "web": {}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "static").mkdir()
            (root / "static" / "index.html").write_text("<html></html>", encoding="utf-8")
            captured = []

            def chat(system, user):
                captured.append(user)
                raise RuntimeError("capture-only")

            with self.assertRaises(RuntimeError):
                web_project.repair_target(root, spec, scaffold, profile, "MOD-M-02",
                                          {"summary": "列表没刷新"}, chat)
        self.assertTrue(captured)
        prompt = captured[0]
        for token in ("页面提交笔记并展示列表", "表单提交后刷新列表", "提交后页面显示内容",
                      "不引入第三方依赖", "多用户登录", "使用 React", "service"):
            self.assertIn(token, prompt)


class WebContractAndSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.adapter = project_adapters.WebAdapter()

    def _profile(self, **web_overrides):
        web = {
            "start_command": ["python", "main.py", "--port", "{port}"],
            "ready_pattern": r"READY (?P<url>http://\S+)",
            "health_path": "/statusz",
            "health_expect": {"status": 200, "json": {"status": "up"}},
            "checks": [
                {"id": "api", "type": "http", "method": "GET", "path": "/api/notes",
                 "expect_status": 200},
            ],
        }
        web.update(web_overrides)
        return {"app_type": "web", "web": web}

    def test_validate_contract_accepts_custom_health_and_rejects_bad_checks(self):
        self.adapter.validate_contract({}, self._profile(), None)
        bad_assertion = self._profile(checks=[
            {"id": "api", "type": "http", "method": "GET", "path": "/api/notes"}])
        with self.assertRaisesRegex(ValueError, "缺少可观察断言"):
            self.adapter.validate_contract({}, bad_assertion, None)
        bad_type = self._profile(checks=[{"id": "x", "type": "grpc"}])
        with self.assertRaisesRegex(ValueError, "不支持的检查类型"):
            self.adapter.validate_contract({}, bad_type, None)
        bad_pattern = self._profile(ready_pattern="(")
        with self.assertRaisesRegex(ValueError, "不是合法正则"):
            self.adapter.validate_contract({}, bad_pattern, None)

    def test_empty_and_assertionless_checks_never_pass(self):
        workspace = self.adapter.prepare_workspace(FIXTURE, self.root / "attempt-01")
        session = self.adapter.start(workspace, timeout=10)
        try:
            self.assertEqual(self.adapter.run_functional_checks(None, [])["status"], "not_run")
            self.assertEqual(self.adapter.run_functional_checks(session, [])["status"], "not_run")
            result = self.adapter.run_functional_checks(session, [
                {"id": "no-assert", "type": "http", "method": "GET", "path": "/api/notes"},
                {"id": "unknown", "type": "grpc"},
                {"id": "page-no-assert", "type": "page", "path": "/"},
            ])
            self.assertEqual(result["status"], "failed")
            statuses = {row["id"]: row["status"] for row in result["checks"]}
            self.assertEqual(set(statuses.values()), {"failed"}, result)
        finally:
            self.adapter.stop(session)

    def test_custom_health_path_and_ready_pattern(self):
        workspace = self.root / "custom-server"
        workspace.mkdir()
        (workspace / "server.py").write_text(
            "import argparse, json, threading\n"
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): return\n"
            "    def do_GET(self):\n"
            "        if self.path == '/statusz':\n"
            "            body = json.dumps({'status': 'up'}).encode()\n"
            "            self.send_response(200)\n"
            "        else:\n"
            "            body = b'{}'\n"
            "            self.send_response(404)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers(); self.wfile.write(body)\n"
            "p = argparse.ArgumentParser(); p.add_argument('--port', type=int, default=0)\n"
            "a = p.parse_args()\n"
            "s = ThreadingHTTPServer(('127.0.0.1', a.port), H)\n"
            "threading.Thread(target=s.serve_forever, daemon=True).start()\n"
            "print(f'LISTENING http://127.0.0.1:{s.server_address[1]}', flush=True)\n"
            "threading.Event().wait()\n", encoding="utf-8")
        contract = {
            "start_command": ["python", "server.py", "--port", "{port}"],
            "port": 0,
            "url": "http://127.0.0.1:{port}",
            "ready_pattern": r"LISTENING (?P<url>http://\S+)",
            "health_path": "/statusz",
            "health_expect": {"status": 200, "json": {"status": "up"}},
            "ready_timeout": 8,
        }
        session = self.adapter.start(workspace, contract=contract)
        try:
            self.assertEqual(self.adapter.health_check(session)["status"], "passed")
            session.health_path = "/health"
            self.assertEqual(self.adapter.health_check(session)["status"], "failed")
        finally:
            self.adapter.stop(session)

    def test_timeout_cleans_up_child_process(self):
        workspace = self.root / "hanging-server"
        workspace.mkdir()
        pid_file = workspace / "pid.txt"
        (workspace / "hang.py").write_text(
            "import os, time\n"
            "from pathlib import Path\n"
            "Path(os.environ['PID_FILE']).write_text(str(os.getpid()), encoding='utf-8')\n"
            "time.sleep(60)\n", encoding="utf-8")
        contract = {
            "start_command": ["python", "hang.py"],
            "env": {"PID_FILE": str(pid_file)},
            "ready_pattern": r"READY (?P<url>http://\S+)",
            "health_path": "/health",
            "ready_timeout": 1,
        }
        with self.assertRaisesRegex(RuntimeError, "Web 启动超时"):
            self.adapter.start(workspace, contract=contract)
        pid = int(pid_file.read_text(encoding="utf-8"))
        deadline = 3.0
        while deadline > 0 and _pid_alive(pid):
            deadline -= 0.1
            import time
            time.sleep(0.1)
        self.assertFalse(_pid_alive(pid), f"超时后子进程 {pid} 仍在运行")

    def _stub_driver(self, mode: str):
        stub = self.root / "stub_driver.py"
        stub.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "req = json.loads(sys.stdin.read())\n"
            "Path(os.environ['STUB_CAPTURE']).write_text("
            "json.dumps(req, ensure_ascii=False), encoding='utf-8')\n"
            "steps = [{'index': i, 'action': s.get('action'), 'status': 'passed'}"
            " for i, s in enumerate(req.get('steps') or [])]\n"
            "mode = os.environ.get('STUB_MODE', 'pass')\n"
            "if mode == 'fail':\n"
            "    payload = {'status': 'failed', 'reason': '页面文本未包含 hello',"
            " 'steps': steps, 'console_errors': ['boom'], 'screenshots': ['failure.png']}\n"
            "elif mode == 'blocked':\n"
            "    payload = {'status': 'blocked', 'reason': '浏览器驱动不可用：stub',"
            " 'steps': [], 'console_errors': [], 'screenshots': []}\n"
            "else:\n"
            "    payload = {'status': 'passed', 'reason': '', 'steps': steps,"
            " 'console_errors': [], 'screenshots': []}\n"
            "print(json.dumps(payload, ensure_ascii=False))\n", encoding="utf-8")
        return stub

    def test_browser_driver_runs_actions_and_reports_failure(self):
        capture = self.root / "capture.json"
        stub = self._stub_driver("pass")
        workspace = self.adapter.prepare_workspace(FIXTURE, self.root / "attempt-browser")
        session = self.adapter.start(workspace, timeout=10)
        try:
            check = {
                "id": "form-submit", "type": "browser", "path": "/",
                "fill": {"#note-input": "hello"}, "click": "#note-submit",
                "expect_text": "hello", "screenshot": "after-submit",
            }
            env = {"IDEAFLOW_BROWSER_DRIVER": str(stub), "STUB_CAPTURE": str(capture),
                   "STUB_MODE": "pass"}
            with patch.dict(os.environ, env, clear=False):
                result = self.adapter.run_functional_checks(session, [check])
            self.assertEqual(result["status"], "passed", result)
            sent = json.loads(capture.read_text(encoding="utf-8"))
            self.assertEqual([step["action"] for step in sent["steps"]],
                             ["goto", "fill", "click", "expect_text", "screenshot"])
            self.assertEqual(self.adapter.resolve_repair_targets(result["checks"]), [])

            capture.unlink()
            with patch.dict(os.environ, {**env, "STUB_MODE": "fail"}, clear=False):
                failed = self.adapter.run_functional_checks(session, [check])
            self.assertEqual(failed["status"], "failed")
            row = failed["checks"][0]
            self.assertEqual(row["target"], "web/frontend")
            self.assertIn("boom", row["evidence"]["console_errors"])
            self.assertEqual(self.adapter.resolve_repair_targets(failed["checks"]),
                             ["web/frontend"])

            with patch.dict(os.environ, {**env, "STUB_MODE": "blocked"}, clear=False):
                blocked = self.adapter.run_functional_checks(session, [check])
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("浏览器驱动不可用", blocked["blocked_reason"])

            with patch.dict(os.environ, env, clear=False):
                no_assert = self.adapter.run_functional_checks(session, [{
                    "id": "no-assert", "type": "browser", "path": "/"}])
            self.assertEqual(no_assert["status"], "failed")
            self.assertIn("缺少可观察断言", no_assert["checks"][0]["detail"])
        finally:
            self.adapter.stop(session)

    def test_repair_targets_use_structured_evidence_not_keywords(self):
        failures = [
            {"id": "ui", "type": "browser", "target": "web/frontend", "status": "failed",
             "detail": "HTTP 500 api route failed 页面"},
            {"id": "ok", "type": "http", "target": "web/backend", "status": "passed"},
        ]
        self.assertEqual(self.adapter.resolve_repair_targets(failures), ["web/frontend"])

    def test_validate_web_profile_batches_multiple_assertion_mismatches(self):
        import scaffold_contract as sc
        import web_project

        pipeline_fixture = ROOT / "tests" / "fixtures" / "web_notes_pipeline"
        spec = json.loads((pipeline_fixture / "spec.json").read_text(encoding="utf-8"))
        profile = json.loads((pipeline_fixture / "profile.json").read_text(encoding="utf-8"))
        scaffold = sc.build_scaffold_contract(spec)
        profile["web"]["checks"] = [
            {"id": "CHK-A", "type": "page", "path": "/", "category": "normal",
             "acceptance_ids": ["ACC-01"], "must_contain": ["不存在文本甲"]},
            {"id": "CHK-B", "type": "browser", "path": "/", "category": "error",
             "acceptance_ids": ["ACC-01"],
             "steps": [{"action": "expect_text", "text": "不存在文本乙"}]},
        ]
        with self.assertRaises(web_project.WebProjectError) as ctx:
            web_project.validate_web_profile(spec, profile, scaffold)
        self.assertEqual(ctx.exception.code, "WEB_ASSERTION_MISMATCH")
        msg = str(ctx.exception)
        self.assertIn("共 2 处业务断言不匹配", msg)
        self.assertIn("CHK-A", msg)
        self.assertIn("CHK-B", msg)

    def test_validate_web_profile_normalizes_mod_prefix_in_backend_module(self):
        import scaffold_contract as sc
        import web_project

        pipeline_fixture = ROOT / "tests" / "fixtures" / "web_notes_pipeline"
        spec = json.loads((pipeline_fixture / "spec.json").read_text(encoding="utf-8"))
        profile = json.loads((pipeline_fixture / "profile.json").read_text(encoding="utf-8"))
        scaffold = sc.build_scaffold_contract(spec)
        profile["web"]["backend"]["module"] = "MOD-M-01"
        web_project.validate_web_profile(spec, profile, scaffold)
        self.assertEqual(profile["web"]["backend"]["module"], "M-01")

    def test_fill_input_values_are_not_flagged_as_assertion_mismatch(self):
        import scaffold_contract as sc
        import web_project

        pipeline_fixture = ROOT / "tests" / "fixtures" / "web_notes_pipeline"
        spec = json.loads((pipeline_fixture / "spec.json").read_text(encoding="utf-8"))
        profile = json.loads((pipeline_fixture / "profile.json").read_text(encoding="utf-8"))
        scaffold = sc.build_scaffold_contract(spec)
        # Top-level fill and step fill values (e.g. grade '85' not spelled out in generic acceptance)
        # plus echoing the filled input back must not trigger WEB_ASSERTION_MISMATCH.
        browser_check = next(c for c in profile["web"]["checks"] if c.get("type") == "browser")
        browser_check["fill"] = {"#score": "85"}
        browser_check["steps"] = [
            {"action": "fill", "selector": "#score", "value": "85"},
            {"action": "click", "selector": "#save"},
            {"action": "expect_text", "text": "85"},
        ]
        self.assertNotIn("85", web_project._assertion_tokens(
            {"fill": {"#score": "85"}, "steps": [{"action": "fill", "selector": "#score", "value": "85"}]}))
        web_project.validate_web_profile(spec, profile, scaffold)

        # Fabricated assertion that was neither in frozen acceptance nor filled must still fail.
        browser_check["steps"].append({"action": "expect_text", "text": "篡改未填值999"})
        with self.assertRaises(web_project.WebProjectError) as ctx:
            web_project.validate_web_profile(spec, profile, scaffold)
        self.assertEqual(ctx.exception.code, "WEB_ASSERTION_MISMATCH")
        self.assertIn("篡改未填值999", str(ctx.exception))

    def test_semantic_web_assertions_allow_concrete_terms_and_errors_while_blocking_tampering(self):
        import scaffold_contract as sc
        import web_project

        spec = json.loads((ROOT / "cases" / "specs" / "jiaowu.spec.json").read_text(encoding="utf-8"))
        scaffold = sc.build_scaffold_contract(spec)
        profile = {
            "app_type": "web",
            "web": {
                "start_command": ["python", "main.py"],
                "health_path": "/api/health",
                "health_expect": {"status": 200},
                "backend": {"module": "M-06", "function": "handle_request"},
                "checks": [
                    {"id": "http-acc01-reset", "type": "http", "method": "POST",
                     "path": "/api/admin/reset", "expect_status": 200,
                     "expect_json_contains": {"current_term": "2025-2026-1", "status": "ok"},
                     "acceptance_ids": ["ACC-01"], "category": "normal"},
                    {"id": "browser-acc02-switch", "type": "browser", "path": "/",
                     "steps": [{"action": "expect_text", "text": "2025-2026-1"}],
                     "acceptance_ids": ["ACC-02"], "category": "normal"},
                    {"id": "http-acc02-forbidden", "type": "http", "method": "POST",
                     "path": "/api/admin/sections", "expect_status": 403,
                     "expect_json_contains": {"error": "无权操作"},
                     "acceptance_ids": ["ACC-02"], "category": "error"},
                    {"id": "http-acc03-create", "type": "http", "method": "POST",
                     "path": "/api/admin/courses",
                     "json": {"code": "CS201", "name": "算法设计", "credits": 3},
                     "expect_status": 201,
                     "expect_json_contains": {"code": "CS201", "name": "算法设计"},
                     "acceptance_ids": ["ACC-03"], "category": "normal"},
                    {"id": "http-acc03-conflict", "type": "http", "method": "POST",
                     "path": "/api/admin/sections", "expect_status": 409,
                     "expect_json_contains": {"error": "教师时间冲突"},
                     "acceptance_ids": ["ACC-03"], "category": "error"},
                    {"id": "http-acc04-ok", "type": "http", "method": "POST",
                     "path": "/api/admin/enrollment-window", "json": {"open": False},
                     "expect_status": 200, "expect_json_contains": {"status": "closed"},
                     "acceptance_ids": ["ACC-04"], "category": "normal"},
                    {"id": "http-acc04-closed", "type": "http", "method": "POST",
                     "path": "/api/student/enroll", "expect_status": 409,
                     "expect_json_contains": {"error": "选课窗口已关闭"},
                     "acceptance_ids": ["ACC-04"], "category": "error"},
                    {"id": "http-acc05-enroll", "type": "http", "method": "POST",
                     "path": "/api/student/enroll", "expect_status": 200,
                     "expect_json_contains": {"status": "enrolled"},
                     "acceptance_ids": ["ACC-05"], "category": "normal"},
                    {"id": "browser-acc06-full", "type": "browser", "path": "/",
                     "steps": [{"action": "expect_text", "text": "容量已满"}],
                     "acceptance_ids": ["ACC-06"], "category": "boundary"},
                    {"id": "http-acc06-conflict", "type": "http", "method": "POST",
                     "path": "/api/student/enroll", "expect_status": 409,
                     "expect_json_contains": {"error": "时间冲突"},
                     "acceptance_ids": ["ACC-06"], "category": "error"},
                    {"id": "http-acc07-history", "type": "http", "method": "GET",
                     "path": "/api/student/timetable?term=2024-2025-2", "expect_status": 200,
                     "expect_json_contains": {"term": "2024-2025-2"},
                     "acceptance_ids": ["ACC-07"], "category": "normal"},
                    {"id": "http-acc08-roster", "type": "http", "method": "GET",
                     "path": "/api/teacher/sections", "expect_status": 200,
                     "expect_json_contains": {"term": "2025-2026-1"},
                     "acceptance_ids": ["ACC-08"], "category": "normal"},
                    {"id": "http-acc08-forbidden", "type": "http", "method": "POST",
                     "path": "/api/teacher/grades", "expect_status": 403,
                     "expect_json_contains": {"error": "无权操作"},
                     "acceptance_ids": ["ACC-08"], "category": "error"},
                    {"id": "http-acc09-ok", "type": "http", "method": "POST",
                     "path": "/api/teacher/grades", "json": {"score": 92},
                     "expect_status": 200, "expect_json_contains": {"status": "ok"},
                     "acceptance_ids": ["ACC-09"], "category": "normal"},
                    {"id": "http-acc09-boundary", "type": "http", "method": "POST",
                     "path": "/api/teacher/grades", "json": {"score": 100},
                     "expect_status": 200, "expect_json_contains": {"status": "ok"},
                     "acceptance_ids": ["ACC-09"], "category": "boundary"},
                    {"id": "http-acc09-invalid", "type": "http", "method": "POST",
                     "path": "/api/teacher/grades", "json": {"score": 101},
                     "expect_status": 400,
                     "expect_json_contains": {"error": "成绩须为0至100的整数"},
                     "acceptance_ids": ["ACC-09"], "category": "error"},
                    {"id": "http-acc10-normal", "type": "http", "method": "GET",
                     "path": "/api/student/transcript", "expect_status": 200,
                     "expect_json_contains": {"status": "ok"},
                     "acceptance_ids": ["ACC-10"], "category": "normal"},
                    {"id": "http-acc10-boundary", "type": "http", "method": "GET",
                     "path": "/api/student/transcript", "expect_status": 200,
                     "expect_json_contains": {"term": "2024-2025-2"},
                     "acceptance_ids": ["ACC-10"], "category": "boundary"},
                ],
            },
        }
        web_project.validate_web_profile(spec, profile, scaffold)

        # Explicit literal error text in frozen acceptance must still reject tampering.
        notes_fixture = ROOT / "tests" / "fixtures" / "web_notes_pipeline"
        notes_spec = json.loads((notes_fixture / "spec.json").read_text(encoding="utf-8"))
        notes_profile = json.loads((notes_fixture / "profile.json").read_text(encoding="utf-8"))
        notes_scaffold = sc.build_scaffold_contract(notes_spec)
        err_check = next(c for c in notes_profile["web"]["checks"] if c["id"] == "api-reject-empty")
        err_check["expect_json_contains"] = {"error": "无权操作"}
        with self.assertRaises(web_project.WebProjectError) as ctx:
            web_project.validate_web_profile(notes_spec, notes_profile, notes_scaffold)
        self.assertEqual(ctx.exception.code, "WEB_ASSERTION_MISMATCH")
        self.assertIn("无权操作", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
