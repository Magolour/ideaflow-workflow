"""G1/G2 判定的回归断言（成员 6）。

覆盖四类坏包与两类正例：
  - 故意篡改包内文件但不动 manifest → 哈希校验拒绝；
  - 包内写入明文 sk- 密钥 → 安全扫描拒绝；
  - 缺少 README → 四件套校验拒绝；
  - 启动即退出 → G1 探活拒绝；
  - 健康项目 → 启动、探活、重启、跨模块 import 全通过；
  - 干净 ZIP → 准入通过，Docker 记 not_verified 并带原因。

运行：python -m unittest tests.test_release_gate -v
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import release_gate as gate  # noqa: E402

SERVER_SOURCE = '''"""最小可启动服务：只用标准库，探活路径 /health。"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/health", "/"):
            body = json.dumps({"ok": True, "pid": os.getpid()}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def serve(port):
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''

MAIN_SOURCE = '''import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.server import serve


def main():
    port = int(os.environ.get("PORT") or os.environ.get("IDEAFLOW_PORT") or 8000)
    serve(port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

FAIL_SOURCE = '''import sys

print("boom: 缺少依赖，启动失败", file=sys.stderr)
sys.exit(3)
'''

README_TEXT = """# demo-app

## 启动

```bash
python src/app/main.py
```

启动后访问 http://127.0.0.1:8000/health 应返回 200。
"""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def current_python() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def project_files(fail_start: bool = False) -> dict[str, bytes]:
    nl = bytes([10])
    crlf = bytes([13, 10])
    return {
        "README.md": README_TEXT.encode("utf-8"),
        "requirements.txt": "# 仅标准库".encode("utf-8") + nl,
        "requirements.lock": b"# pinned" + nl,
        "src/app/__init__.py": b'"""demo app"""' + nl,
        "src/app/server.py": SERVER_SOURCE.encode("utf-8"),
        "src/app/main.py": (FAIL_SOURCE if fail_start else MAIN_SOURCE).encode("utf-8"),
        "project.bundle": b"# git bundle placeholder" + nl,
        "run.bat": b"python src/app/main.py" + crlf,
        "run.sh": b"#!/bin/sh" + nl + b"python src/app/main.py" + nl,
    }


def build_manifest(files: dict[str, bytes], git_commit: str = "0" * 40) -> dict:
    return {
        "bundle_version": "1.0.0",
        "git_commit": git_commit,
        "python_version": current_python(),
        "entry": "src/app/main.py",
        "run_cmd": "{python} src/app/main.py",
        "health_path": "/health",
        "lock_sha256": sha256(files["requirements.lock"]),
        "created_at": "2026-12-03T10:00:00+08:00",
        "files": [
            {"path": path, "sha256": sha256(data), "size": len(data)}
            for path, data in sorted(files.items())
        ],
    }


def git(project: Path, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=project, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} exited {result.returncode}: {result.stderr}")
    return result


def create_bundle(project: Path) -> str:
    """在项目内临时建 Git 历史并导出 project.bundle，返回提交号。"""
    git(project, "init", "-q")
    git(project, "config", "user.email", "qa@example.test")
    git(project, "config", "user.name", "QA")
    git(project, "config", "core.autocrlf", "false")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "demo")
    commit = git(project, "rev-parse", "HEAD").stdout.strip()
    git(project, "bundle", "create", "project.bundle", "--all")
    try:
        shutil.rmtree(project / ".git")
    except OSError:
        pass  # Windows 下 git object 只读，删不掉也不影响判定（打包时跳过 .git）
    return commit


def write_project(root: Path, fail_start: bool = False,
                  with_bundle: bool = False) -> Path:
    project = root / "demo-app"
    files = project_files(fail_start=fail_start)
    for rel, data in files.items():
        target = project / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    commit = "0" * 40
    if with_bundle:
        if not shutil.which("git"):
            raise unittest.SkipTest("需要 git 生成 bundle")
        commit = create_bundle(project)
        files = {rel: (project / rel).read_bytes() for rel in files}
    manifest = build_manifest(files, commit)
    (project / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return project


def build_zip(project: Path, archive: Path, overrides: dict[str, bytes] | None = None,
              skip: set[str] | None = None) -> Path:
    overrides = overrides or {}
    skip = skip or set()
    written: set[str] = set()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for file in sorted(project.rglob("*")):
            if not file.is_file():
                continue
            rel = file.relative_to(project).as_posix()
            if rel in skip or ".git" in Path(rel).parts:
                continue
            written.add(rel)
            zf.writestr(rel, overrides.get(rel, file.read_bytes()))
        for rel, data in sorted(overrides.items()):
            if rel not in written and rel not in skip:
                zf.writestr(rel, data)
    return archive


def inline_refs(schema: dict, contracts: dict[str, dict]) -> dict:
    if isinstance(schema, dict):
        if "$ref" in schema:
            file_name, _, fragment = schema["$ref"].partition("#")
            target = contracts[file_name]
            for part in [p for p in fragment.split("/") if p]:
                target = target[part]
            return inline_refs(target, contracts)
        return {key: inline_refs(value, contracts) for key, value in schema.items()}
    if isinstance(schema, list):
        return [inline_refs(item, contracts) for item in schema]
    return schema


class GateBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.evidence = self.tmp / "artifacts"

    def tearDown(self):
        self._tmp.cleanup()

    def run_g1(self, project: Path, attempt: str = "A1", timeout: float = 20.0) -> dict:
        return gate.run_g1(project, run_id="RUN-TEST", attempt_id=attempt,
                           evidence_root=self.evidence, timeout=timeout,
                           operator="human:qa-test")

    def run_g2(self, archive: Path, attempt: str = "A2", expected: str | None = None) -> dict:
        return gate.run_g2(archive, run_id="RUN-TEST", attempt_id=attempt,
                           evidence_root=self.evidence, expected_sha256=expected,
                           operator="human:qa-test")


class G1Test(GateBase):
    def test_static_version_uses_only_reported_runtime_components(self):
        for declared, actual, expected in (
            ("3.11", "3.11", "passed"),
            ("3.11", "3.11.18", "passed"),
            ("3.11.18", "3.11.18", "passed"),
            ("3.12", "3.11.18", "failed"),
            ("3.11.17", "3.11.18", "failed"),
            ("3.11", "3.110.1", "failed"),
            (f"3.11.{sys.version_info.micro}", "3.11", "failed"),
        ):
            with self.subTest(declared=declared, actual=actual):
                checks = gate._static_checks(self.tmp, {"python_version": declared}, actual)
                version = next(item for item in checks if item["id"] == "python_version")
                self.assertEqual(expected, version["status"])

    def test_minor_declaration_accepts_patch_but_respects_pins(self):
        self.assertTrue(gate._python_satisfies("3.11", "3.11.18"))
        for version in ("3.10", "3.11.0", "==3.11.0", ">=3.12"):
            self.assertFalse(gate._python_satisfies(version, "3.11.18"))

    def test_healthy_project_passes_start_probe_restart_and_import(self):
        project = write_project(self.tmp)
        report = self.run_g1(project)

        self.assertEqual("passed", report["status"], report)
        checks = {item["id"]: item for item in report["checks"]}
        for check_id in ("manifest", "python_version", "layout", "cross_import",
                         "start", "probe", "restart", "port"):
            self.assertEqual("passed", checks[check_id]["status"], check_id)
        self.assertEqual("not_verified", checks["docker"]["status"])
        self.assertTrue(checks["docker"]["detail"])

        evidence = Path(self.evidence / "A1")
        for name in ("gate_report.json", "g1-start.txt", "g1-restart.txt",
                     "g1-probe.json", "g1-probe-restart.json", "g1-import.txt"):
            self.assertTrue((evidence / name).is_file(), f"缺少证据 {name}")
        probe = json.loads((evidence / "g1-probe.json").read_text(encoding="utf-8"))
        self.assertEqual(200, probe["status"])
        self.assertTrue(probe["url"].startswith("http://127.0.0.1:"))
        self.assertIn("import-ok", (evidence / "g1-import.txt").read_text(encoding="utf-8"))

    def test_relative_project_path_still_imports_and_probes(self):
        import os

        project = write_project(self.tmp)
        previous = os.getcwd()
        try:
            os.chdir(self.tmp)
            report = gate.run_g1("demo-app", run_id="RUN-TEST", attempt_id="A1",
                                 evidence_root=self.evidence, timeout=20.0,
                                 operator="human:qa-test")
        finally:
            os.chdir(previous)

        checks = {item["id"]: item["status"] for item in report["checks"]}
        self.assertEqual("passed", report["status"], report)
        self.assertEqual("passed", checks["cross_import"])

    def test_broken_submodule_import_is_rejected(self):
        project = write_project(self.tmp)
        (project / "src/app/broken.py").write_text(
            "import module_that_does_not_exist_xyz" + chr(10), encoding="utf-8")
        manifest_path = project / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        blob = (project / "src/app/broken.py").read_bytes()
        manifest["files"].append({"path": "src/app/broken.py",
                                  "sha256": sha256(blob), "size": len(blob)})
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        report = self.run_g1(project)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["cross_import"]["status"])
        self.assertIn("broken", checks["cross_import"]["detail"])

    def test_unlisted_source_file_is_rejected(self):
        project = write_project(self.tmp)
        (project / "src/app/extra.py").write_text("value = 1" + chr(10), encoding="utf-8")
        report = self.run_g1(project)

        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", report["status"])
        self.assertEqual("failed", checks["manifest_hashes"]["status"])
        self.assertIn("extra.py", checks["manifest_hashes"]["detail"])
        self.assertEqual("failed", checks["execution"]["status"])

    def test_python_version_mismatch_is_rejected(self):
        project = write_project(self.tmp)
        manifest_path = project / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["python_version"] = "0.0"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        report = self.run_g1(project)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["python_version"]["status"])
        self.assertIn("不一致", checks["python_version"]["detail"])

    def test_startup_failure_is_rejected_with_log_tail(self):
        project = write_project(self.tmp, fail_start=True)
        report = self.run_g1(project)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["probe"]["status"])
        self.assertIn("进程提前退出", checks["probe"]["detail"])
        log = (self.evidence / "A1" / "g1-start.txt").read_text(encoding="utf-8")
        self.assertIn("boom", log)

    def test_smoke_requires_stdout_not_arguments_or_stderr(self):
        project = self.tmp / "echo"
        project.mkdir()
        (project / "echo.py").write_text(
            "import sys\nif __name__ == '__main__': print(sys.argv[1], file=sys.stderr)\n",
            encoding="utf-8")
        manifest = {"smoke_cmd": "{python} echo.py marker",
                    "smoke_expect_stdout": "marker\r\n"}
        checks = gate._runtime_body(project, manifest, self.tmp, 20, None, None,
                                    False, sys.executable, None)
        self.assertEqual(["passed", "failed", "failed"], [c["status"] for c in checks])
        self.assertIn("exit=0", (self.tmp / "cli_smoke.txt").read_text(encoding="utf-8"))

    def test_cli_project_passes_with_smoke_command(self):
        project = self.tmp / "cli-calc"
        project.mkdir()
        (project / "arith.py").write_bytes((ROOT / "eval" / "arith_ref.py").read_bytes())
        (project / "README.md").write_text(
            "python arith.py \"3 + 4\"" + chr(10), encoding="utf-8")
        (project / "requirements.txt").write_text("", encoding="utf-8")
        (project / "requirements.lock").write_text("", encoding="utf-8")
        files = {}
        for name in ("arith.py", "README.md", "requirements.txt", "requirements.lock"):
            blob = (project / name).read_bytes()
            files[name] = {"path": name, "sha256": sha256(blob), "size": len(blob)}
        manifest = {
            "artifact_type": "cli",
            "bundle_version": "0.1.0",
            "git_commit": "0" * 40,
            "python_version": current_python(),
            "entry": "arith.py",
            "run_cmd": "{python} arith.py",
            "smoke_cmd": "{python} arith.py \"3 + 4\"",
            "smoke_expect_stdout": "7",
            "lock_sha256": sha256((project / "requirements.lock").read_bytes()),
            "created_at": "2026-12-04T10:00:00+08:00",
            "files": list(files.values()),
        }
        (project / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
        report = self.run_g1(project, attempt="CLI1")
        self.assertEqual("passed", report["status"], report)
        manifest["smoke_expect_stdout"] += "\r\n"
        (project / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        report = self.run_g1(project, attempt="CLI2")
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("passed", report["status"], report)
        self.assertEqual("passed", checks["cli_smoke"]["status"])
        self.assertEqual("passed", checks["cli_repeat"]["status"])

    def test_missing_entry_is_rejected_without_launching(self):
        project = write_project(self.tmp)
        (project / "src/app/main.py").unlink()
        report = self.run_g1(project)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["layout"]["status"])
        self.assertIn("entry", checks["layout"]["detail"])


    def test_tampered_project_file_is_rejected(self):
        project = write_project(self.tmp)
        (project / "src/app/server.py").write_text("# tampered" + chr(10), encoding="utf-8")
        report = self.run_g1(project)

        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", report["status"])
        self.assertEqual("failed", checks["manifest_hashes"]["status"])
        self.assertIn("server.py", checks["manifest_hashes"]["detail"])

class G2Test(GateBase):
    def setUp(self):
        super().setUp()
        self.project = write_project(self.tmp, with_bundle=True)

    def test_clean_zip_passes_and_records_landed_hash(self):
        archive = build_zip(self.project, self.tmp / "release.zip")
        report = self.run_g2(archive)

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(gate.sha256_file(archive), report["target"]["sha256"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("passed", checks["manifest_hashes"]["status"])
        self.assertEqual("passed", checks["readme_run"]["status"])
        self.assertEqual("passed", checks["git_bundle"]["status"])
        self.assertEqual("passed", checks["lock_hash"]["status"])
        self.assertEqual("not_verified", checks["expected_hash"]["status"])
        self.assertTrue(checks["expected_hash"]["detail"])
        self.assertEqual("not_verified", checks["docker"]["status"])

    def test_tampered_file_is_rejected(self):
        archive = build_zip(self.project, self.tmp / "release.zip",
                            overrides={"src/app/server.py": b"# tampered\n"})
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["manifest_hashes"]["status"])
        self.assertIn("哈希不一致", checks["manifest_hashes"]["detail"])

    def test_plaintext_key_is_rejected(self):
        archive = build_zip(
            self.project, self.tmp / "release.zip",
            overrides={"src/app/config.py": b'AI_API_KEY = "sk-abcdefghijklmnopqrstuvwx1234"\n'})
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["zip_safety"]["status"])
        self.assertIn("明文密钥", checks["zip_safety"]["detail"])

    def test_missing_manifest_is_a_named_failure(self):
        archive = self.tmp / "no-manifest.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("README.md", "python src/app/main.py")
            zf.writestr("requirements.txt", "")
        report = self.run_g2(archive)

        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", report["status"])
        self.assertEqual("failed", checks["required_files"]["status"])
        self.assertIn("manifest", checks["required_files"]["detail"])

    def test_cli_zip_passes_without_server_or_bundle(self):
        project = self.tmp / "cli-zip"
        project.mkdir()
        (project / "arith.py").write_bytes((ROOT / "eval" / "arith_ref.py").read_bytes())
        (project / "README.md").write_text(
            "python arith.py \"3 + 4\"" + chr(10), encoding="utf-8")
        (project / "requirements.txt").write_text("", encoding="utf-8")
        (project / "requirements.lock").write_text("", encoding="utf-8")
        files = []
        for name in ("arith.py", "README.md", "requirements.txt", "requirements.lock"):
            blob = (project / name).read_bytes()
            files.append({"path": name, "sha256": sha256(blob), "size": len(blob)})
        manifest = {
            "artifact_type": "cli", "bundle_version": "0.1.0",
            "git_commit": "0" * 40, "python_version": current_python(),
            "entry": "arith.py", "run_cmd": "{python} arith.py",
            "smoke_cmd": "{python} arith.py \"3 + 4\"",
            "smoke_expect_stdout": "7",
            "lock_sha256": sha256((project / "requirements.lock").read_bytes()),
            "created_at": "2026-12-04T10:00:00+08:00", "files": files,
        }
        (project / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
        report = self.run_g2(build_zip(project, self.tmp / "cli.zip"), attempt="CLIZ")
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("passed", report["status"], report)
        self.assertEqual("passed", checks["cli_smoke"]["status"])
        self.assertEqual("passed", checks["clean_start"]["status"])
        self.assertNotIn("git_bundle", checks)

    def test_bundle_commit_mismatch_is_rejected(self):
        manifest_path = self.project / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["git_commit"] = "f" * 40
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        archive = build_zip(self.project, self.tmp / "release.zip")
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["git_bundle"]["status"])
        self.assertIn("不一致", checks["git_bundle"]["detail"])

    def test_lock_hash_mismatch_is_rejected(self):
        manifest_path = self.project / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["lock_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        archive = build_zip(self.project, self.tmp / "release.zip")
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["lock_hash"]["status"])

    def test_duplicate_zip_entry_is_rejected(self):
        archive = build_zip(self.project, self.tmp / "release.zip")
        with zipfile.ZipFile(archive, "a") as zf:
            zf.writestr("README.md", b"duplicate entry")
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["zip_safety"]["status"])
        self.assertIn("重复条目", checks["zip_safety"]["detail"])

    def test_symlink_entry_is_rejected(self):
        archive = build_zip(self.project, self.tmp / "release.zip")
        info = zipfile.ZipInfo("src/link.py")
        info.external_attr = (0o120777 << 16)
        with zipfile.ZipFile(archive, "a") as zf:
            zf.writestr(info, "/etc/passwd")
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["zip_safety"]["status"])
        self.assertIn("符号链接", checks["zip_safety"]["detail"])

    def test_missing_readme_is_rejected(self):
        archive = build_zip(self.project, self.tmp / "release.zip", skip={"README.md"})
        report = self.run_g2(archive)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["required_files"]["status"])
        self.assertIn("README.md", checks["required_files"]["detail"])

    def test_download_hash_mismatch_is_rejected(self):
        archive = build_zip(self.project, self.tmp / "release.zip")
        report = self.run_g2(archive, expected="0" * 64)

        self.assertEqual("failed", report["status"])
        checks = {item["id"]: item for item in report["checks"]}
        self.assertEqual("failed", checks["expected_hash"]["status"])
        self.assertEqual(gate.sha256_file(archive), report["target"]["sha256"])

    def test_retry_in_same_run_keeps_separate_evidence(self):
        archive = build_zip(self.project, self.tmp / "release.zip")
        first = self.run_g2(archive, attempt="A2")
        second = self.run_g2(archive, attempt="A3")

        self.assertEqual(first["target"]["sha256"], second["target"]["sha256"])
        for attempt in ("A2", "A3"):
            directory = self.evidence / attempt
            self.assertTrue((directory / "gate_report.json").is_file())
            self.assertTrue((directory / "g2-entries.txt").is_file())


class ContractTest(unittest.TestCase):
    def test_examples_match_gate_report_schema(self):
        from jsonschema import Draft202012Validator

        contracts = {
            "enums.schema.json": json.loads(
                (ROOT / "contracts/v2/enums.schema.json").read_text(encoding="utf-8"))
        }
        schema = inline_refs(
            json.loads((ROOT / "contracts/v2/gate_report.schema.json").read_text(encoding="utf-8")),
            contracts)
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)

        examples = ROOT / "contracts/examples"
        for name in ("gate_report.g1.normal.json", "gate_report.g2.normal.json"):
            data = json.loads((examples / name).read_text(encoding="utf-8"))
            self.assertEqual([], sorted(validator.iter_errors(data), key=str), name)

        invalid = json.loads((examples / "gate_report.invalid.json").read_text(encoding="utf-8"))
        messages = [error.message for error in validator.iter_errors(invalid)]
        self.assertTrue(messages, "not_verified 不带原因必须被拒绝")
        self.assertTrue(any("detail" in message for message in messages), messages)

    def test_not_verified_without_reason_is_invalid(self):
        from jsonschema import Draft202012Validator

        contracts = {
            "enums.schema.json": json.loads(
                (ROOT / "contracts/v2/enums.schema.json").read_text(encoding="utf-8"))
        }
        schema = inline_refs(
            json.loads((ROOT / "contracts/v2/gate_report.schema.json").read_text(encoding="utf-8")),
            contracts)
        report = json.loads(
            (ROOT / "contracts/examples/gate_report.g1.normal.json").read_text(encoding="utf-8"))
        report["checks"] = [{"id": "docker", "name": "容器", "status": "not_verified"}]
        messages = [error.message for error in Draft202012Validator(schema).iter_errors(report)]
        self.assertTrue(any("detail" in message for message in messages), messages)


    def test_failed_g2_without_hash_is_schema_valid(self):
        import tempfile
        from jsonschema import Draft202012Validator

        contracts = {
            "enums.schema.json": json.loads(
                (ROOT / "contracts/v2/enums.schema.json").read_text(encoding="utf-8"))
        }
        schema = inline_refs(
            json.loads((ROOT / "contracts/v2/gate_report.schema.json").read_text(encoding="utf-8")),
            contracts)
        validator = Draft202012Validator(schema)
        with tempfile.TemporaryDirectory() as tmp:
            evidence = gate._evidence_dir(tmp, "A1")
            report = gate._build_report(
                "G2", run_id="R", attempt_id="A1",
                target={"kind": "zip", "path": "missing.zip"},
                checks=[gate._check("zip_file", "ZIP 可读", "failed", "文件不存在")],
                evidence_dir=evidence, started_at=gate._now(), operator="test")
        self.assertEqual([], list(validator.iter_errors(report)))
        passed = dict(report)
        passed["status"] = "passed"
        self.assertTrue(list(validator.iter_errors(passed)))

    def test_frozen_contract_hashes_match(self):
        freeze = (ROOT / "docs/GATE_CONTRACT_FREEZE.md").read_text(encoding="utf-8")
        pairs = []
        for line in freeze.splitlines():
            parts = [part.strip().strip("`") for part in line.split("|")]
            if len(parts) >= 4:
                digest = parts[2]
                if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
                    pairs.append((parts[1], digest))
        self.assertGreaterEqual(len(pairs), 4, "冻结记录里应包含契约文件哈希")
        for path, digest in pairs:
            raw = (ROOT / path).read_bytes().replace(bytes([13, 10]), bytes([10]))
            actual = hashlib.sha256(raw).hexdigest()
            self.assertEqual(digest, actual, f"{path} 已变更，需更新冻结记录或升版本")


class IndependenceTest(unittest.TestCase):
    def test_gate_does_not_import_assembler_or_packager(self):
        source = (ROOT / "modules/orchestrator/python/release_gate.py").read_text(encoding="utf-8")
        for forbidden in ("import assembler", "import packager", "import codegen",
                          "from assembler", "from packager", "from codegen"):
            self.assertNotIn(forbidden, source)



class HardenedGateTest(GateBase):
    def test_attempt_cannot_escape_or_overwrite(self):
        for attempt in ("../escape", "C:/escape", "CON", "a/b"):
            with self.subTest(attempt=attempt), self.assertRaises(ValueError):
                gate.run_g1(self.tmp, run_id="R", attempt_id=attempt, evidence_root=self.evidence)
        self.run_g1(self.tmp)
        original = (self.evidence / "A1/gate_report.json").read_bytes()
        with self.assertRaises(FileExistsError):
            self.run_g1(self.tmp)
        self.assertEqual(original, (self.evidence / "A1/gate_report.json").read_bytes())

    def test_malformed_manifest_returns_failure_evidence(self):
        for index, value in enumerate(([], None, 42, {"entry": []})):
            project = self.tmp / f"project{index}"
            project.mkdir()
            (project / "manifest.json").write_text(json.dumps(value), encoding="utf-8")
            report = self.run_g1(project, attempt=f"A{index}")
            self.assertEqual("failed", report["status"])
            self.assertTrue((self.evidence / f"A{index}/gate_report.json").exists())

    def test_unsafe_zip_prefixes_directories_and_windows_aliases(self):
        for index, name in enumerate(("../manifest.json", "/root/manifest.json", "../", "CON.txt", "a:stream", "x./file", ".ENV", "x\\file")):
            with self.subTest(name=name):
                archive = self.tmp / f"bad{index}.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    info = zipfile.ZipInfo("placeholder")
                    info.filename = name
                    zf.writestr(info, b"{}")
                report = self.run_g2(archive, attempt=f"Z{index}")
                self.assertEqual("failed", report["status"])
                self.assertEqual("failed", next(c for c in report["checks"] if c["id"] == "zip_safety")["status"])

    def test_binary_and_large_file_secrets_are_scanned(self):
        key = b"sk-" + b"a" * 24
        for name, data in (("image.bin", b"\xff" + key), ("large.txt", b"x" * 2000001 + key), ("utf16.dat", key.decode().encode("utf-16"))):
            self.assertIsNotNone(gate._scan_secret(name, data))

    def test_size_limit_is_checked_before_reading_members(self):
        from unittest.mock import patch
        archive = self.tmp / "big.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("file", b"12345")
        with patch.object(gate, "MAX_UNCOMPRESSED_BYTES", 4), patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("must not read")):
            report = self.run_g2(archive)
        self.assertEqual("failed", report["status"])
        self.assertIn("超过上限", str(report))

    def test_missing_zip_is_a_recorded_failure(self):
        report = self.run_g2(self.tmp / "missing.zip")
        self.assertEqual("failed", report["status"])
        self.assertTrue((self.evidence / "A2/gate_report.json").exists())

    def test_mandatory_not_verified_cannot_pass(self):
        evidence = gate._evidence_dir(self.evidence, "NV")
        report = gate._build_report("G2", run_id="R", attempt_id="NV", target={"kind": "zip", "path": "x"}, checks=[gate._check("git_bundle", "git", "not_verified", "missing git")], evidence_dir=evidence, started_at=gate._now(), operator="test")
        self.assertEqual("failed", report["status"])

    def test_zip_that_cannot_start_is_rejected_after_static_checks(self):
        project = write_project(self.tmp, fail_start=True, with_bundle=True)
        archive = build_zip(project, self.tmp / "release.zip")
        report = self.run_g2(archive)
        checks = {c["id"]: c for c in report["checks"]}
        self.assertEqual("passed", checks["manifest_hashes"]["status"])
        self.assertEqual("passed", checks["git_bundle"]["status"])
        self.assertEqual("failed", checks["clean_start"]["status"])

    def test_truncated_bundle_header_is_not_git_history(self):
        project = write_project(self.tmp, with_bundle=True)
        files = {p: (project / p).read_bytes() for p in project_files()}
        old = json.loads((project / "manifest.json").read_text(encoding="utf-8"))
        files["project.bundle"] = files["project.bundle"].split(b"PACK", 1)[0]
        (project / "project.bundle").write_bytes(files["project.bundle"])
        (project / "manifest.json").write_text(json.dumps(build_manifest(files, old["git_commit"])), encoding="utf-8")
        report = self.run_g2(build_zip(project, self.tmp / "release.zip"))
        self.assertEqual("failed", next(c for c in report["checks"] if c["id"] == "git_bundle")["status"])

    def test_manifest_sizes_and_duplicates_are_required(self):
        project = write_project(self.tmp)
        manifest = json.loads((project / "manifest.json").read_text(encoding="utf-8"))
        manifest["files"][0].pop("size")
        manifest["files"].append(manifest["files"][1])
        (project / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        report = self.run_g2(build_zip(project, self.tmp / "release.zip"))
        self.assertEqual("failed", next(c for c in report["checks"] if c["id"] == "manifest_hashes")["status"])
if __name__ == "__main__":
    unittest.main()
