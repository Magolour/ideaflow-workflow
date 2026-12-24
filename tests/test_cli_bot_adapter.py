import json
import os
import shutil
import stat
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator

from modules import cli_bot_adapter as adapter, cli_bridge, llm_profiles
from modules.cli_bot_adapter import CLIBotError, CLIBotTimeoutError, DualModeDispatcher, run_cli_role


ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "tests/fixtures/mock_cli_bot.py"
SCHEMA = {"type": "object", "required": ["title"],
          "properties": {"title": {"type": "string", "minLength": 1}},
          "additionalProperties": False}


def role(scenario, **overrides):
    return {"mode": "cli", "cli_config": {
        "command": [sys.executable, str(BOT), scenario], "max_retries": 0, **overrides}}


def validate(payload):
    return {"title": payload["title"].strip(), "validated": True}


class CLIBotAdapterTest(unittest.TestCase):
    def test_stage_runtime_without_host_path(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / "runtime"
            bins = base / "Library" / "bin"
            bins.mkdir(parents=True)
            tools = Path(temp) / "tools"
            tools.mkdir()
            names = ("python311.dll", "vcruntime140.dll", "msvcp140_1.dll", "concrt140.dll",
                     "ucrtbase.dll", "zlib.dll", "libcrypto-3.dll", "libssl-3.dll")
            for i, name in enumerate(names):
                ((base if i % 2 == 0 else bins) / name).write_bytes(b"runtime")
            (bins / names[0]).write_bytes(b"duplicate")
            (bins / "other.dll").touch()
            adapter._stage_windows_dlls(base, tools)
            with patch.object(sys, "base_prefix", str(base)):
                env = adapter._environment(["PATH"], Path(temp), tools, tools / "python.exe")
                self.assertNotIn(sys.base_prefix.casefold(), env["FLOW_ENV_PATH"].casefold())
            for name in names:
                self.assertEqual((tools / name).read_bytes(), b"runtime")
            self.assertFalse((tools / "other.dll").exists())

    def test_cleanup_readonly(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "tools"
            root.mkdir()
            (root / "readonly").touch()
            (root / "readonly").chmod(stat.S_IREAD)
            adapter._cleanup_tree(root)
            self.assertFalse(root.exists())

    def test_cleanup_retries_permission_errors(self):
        with (patch.object(shutil, "rmtree", side_effect=[PermissionError(), None]) as remove,
              patch.object(adapter.time, "sleep") as sleep):
            adapter._cleanup_tree(Path("tools"))
            self.assertEqual(remove.call_count, 2)
            sleep.assert_called_once()

    def test_cleanup_preserves_primary_error(self):
        with (patch.object(shutil, "rmtree", side_effect=PermissionError()) as remove,
              patch.object(adapter.time, "sleep"),
              self.assertRaisesRegex(RuntimeError, "primary")):
            try:
                raise RuntimeError("primary")
            finally:
                adapter._cleanup_tree(Path("tools"))
        self.assertEqual(remove.call_count, 4)
        remove.assert_called_with(Path("tools"), ignore_errors=True)

    def dispatch(self, scenario, **kwargs):
        return run_cli_role(role(scenario), prompt="Return a short title",
                            context={"title": "归档记录"}, schema=SCHEMA,
                            validator=validate, **kwargs)

    def test_bridge_uses_bound_workspace_without_resolving_private_ancestors(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "role"
            workspace.mkdir()
            cli_bridge.atomic_json(workspace / "status.json", {"status": "pending", "retry_count": 0})
            cli_bridge.atomic_json(workspace / "schema.json", SCHEMA)
            cli_bridge.atomic_json(workspace / "draft.json", {"title": "inside"})
            cli_bridge.atomic_json(Path(temp) / "draft.json", {"title": "outside"})
            with (patch.dict(os.environ, {"FLOW_WORKSPACE": str(workspace)}),
                  patch.object(Path, "resolve", side_effect=PermissionError("private ancestor")),
                  patch("sys.stdout"), patch("sys.stderr")):
                status = ["status", "--workspace", str(workspace)]
                submit = ["submit", "--workspace", str(workspace), "--file"]
                self.assertEqual(cli_bridge.main(status), 0)
                self.assertEqual(cli_bridge.main(submit + ["../draft.json"]), 2)
                self.assertFalse((workspace / "submission.json").exists())
                self.assertEqual(cli_bridge.main(submit + ["draft.json"]), 0)
                self.assertEqual(json.loads((workspace / "submission.json").read_text()),
                                 {"title": "inside"})

    def test_cli_submission_matches_api_result(self):
        dispatcher = DualModeDispatcher({}, api_call=lambda **params: {"title": params["context"]["title"]})
        api = dispatcher.run("any_role", prompt="Return a title", context={"title": "归档记录"},
                             schema=SCHEMA, validator=validate)
        self.assertEqual(self.dispatch("file"), api)

    def test_bot_repairs_missing_field_with_bridge_diagnostic(self):
        diagnostics = []
        self.assertEqual(self.dispatch("repair", on_attempt=diagnostics.append),
                         {"title": "归档记录", "validated": True})
        self.assertIn("repaired field /title", diagnostics[0]["stdout"])
        self.assertFalse(Path(diagnostics[0]["workspace"]).exists())
        self.assertEqual(diagnostics[0]["retry_count"], 0)

    def test_isolation_blocks_host_file_and_filters_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            sibling = Path(temp) / "sibling-draft.txt"
            sibling.write_text("private other role draft", encoding="utf-8")
            with patch.dict(os.environ, {"UNRELATED_PARENT_VALUE": "not forwarded"}):
                self.assertEqual(run_cli_role(
                    role("isolation"), prompt="Return title",
                    context={"title": "归档记录", "probe": str(sibling)}, schema=SCHEMA,
                    validator=validate), {"title": "归档记录", "validated": True})
            self.assertEqual(sibling.read_text(encoding="utf-8"), "private other role draft")

    def test_timeout_kills_worker_without_retry(self):
        diagnostics = []
        def capture(attempt):
            diagnostics.append(attempt)
            self.addCleanup(adapter._cleanup_tree, Path(attempt["workspace"]).parent)

        with self.assertRaises(CLIBotTimeoutError):
            run_cli_role(role("sleep", timeout_seconds=8, max_retries=2),
                         prompt="Wait", context={}, schema=SCHEMA, validator=validate,
                         keep_workspace=True, on_attempt=capture)
        self.assertEqual(len(diagnostics), 1)
        self.assertTrue(diagnostics[0]["timed_out"])
        workspace = Path(diagnostics[0]["workspace"])
        pid = int((workspace / "started.pid").read_text(encoding="ascii"))
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if handle:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 1000), 0)
                finally:
                    kernel.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)  # PID no longer exists.
        else:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertEqual(json.loads((workspace / "status.json").read_text())["status"], "failed")

    def test_dispatcher_mixes_modes_and_retries_cli_failures(self):
        calls, attempts = [], []
        def backend(**params):
            calls.append(params["role"])
            return {"title": params["context"]["title"]}

        dispatcher = DualModeDispatcher(
            {"left": {"mode": "api"}, "right": role("process-retry", max_retries=1)},
            api_call=backend)
        common = dict(prompt="Return title", schema=SCHEMA, validator=validate)
        self.assertEqual(dispatcher.run("left", context={"title": "A"}, **common)["title"], "A")
        self.assertEqual(dispatcher.run("right", context={"title": "B"}, on_attempt=attempts.append,
                                        **common)["title"], "B")
        self.assertEqual(calls, ["left"])
        self.assertEqual([row["retry_count"] for row in attempts], [0, 1])
        self.assertIn("planned first-attempt failure", attempts[0]["stderr"])

    def test_profiles_legacy_api_and_cli_binding_round_trip(self):
        schema = json.loads((ROOT / "contracts/v2/role-runtime.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(role("file"))
        api = {"id": "api-1", "name": "API", "base_url": "https://example.test/v1/",
               "api_key": "fixture", "model": "demo"}
        cli = {"id": "cli-1", "name": "CLI", **role("file")}
        data = llm_profiles.normalize({"profiles": [api, cli],
                                       "bindings": {"requirements": {"default": "api-1", "ba": "cli-1"}}}, [])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "profiles.json"
            llm_profiles.persist(path, data)
            self.assertEqual(llm_profiles.load(path, Path(temp) / "seed"), data)
        config = llm_profiles.resolve(data, "requirements")
        self.assertEqual(config["default"], llm_profiles.connection(api))
        self.assertEqual(config["roles"]["ba"]["mode"], "cli")
        self.assertFalse(llm_profiles.public(data)["profiles"][1]["has_key"])
        with self.assertRaises(ValueError):
            llm_profiles.role_runtime({"mode": "cli", "cli_config": {"command": [" "]}})

    def test_business_validator_is_used_and_failure_is_diagnostic(self):
        def reject(payload):
            raise ValueError("title fails business validation")

        with self.assertRaisesRegex(CLIBotError, "title fails business validation"):
            run_cli_role(role("file"), prompt="Title", context={"title": "example"},
                         schema=SCHEMA, validator=reject)
