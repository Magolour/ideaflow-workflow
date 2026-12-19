import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import build_project  # noqa: E402

SPECS = ROOT / "cases" / "specs"
POLICY_DOC = json.loads((ROOT / "docs" / "testing_policy.json").read_text(encoding="utf-8"))

BUGGY_OPS = '''"""求值模块（故意写错，用于返修演练）。"""

from calccore.parser import tokenize


def evaluate(expression: str) -> float:
    tokens = tokenize(expression)
    if len(tokens) != 3:
        raise ValueError("invalid expression")
    left, operator, right = float(tokens[0]), tokens[1], float(tokens[2])
    if operator == "+":
        return left - right
    if operator == "-":
        return left + right
    if operator == "*":
        return left * right
    if right == 0:
        raise ZeroDivisionError("division by zero")
    return left / right
'''


def transcript(name: str = "calculator") -> dict:
    data = json.loads((SPECS / f"{name}.transcript.json").read_text(encoding="utf-8"))
    replies = {}
    for key, reply in data.items():
        reply = dict(reply)
        if reply.get("code_file"):
            reply["code"] = (SPECS / reply.pop("code_file")).read_text(encoding="utf-8")
        replies[key] = reply
    return replies


def write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def run_build(tmp: str, name: str = "calculator", replies: dict | None = None,
              profile_path: str | None = None, **kwargs):
    base = Path(tmp)
    replies = replies if replies is not None else transcript(name)
    transcript_path = write_json(base / "transcript.json", replies)
    profile = Path(profile_path) if profile_path else SPECS / f"{name}.app.json"
    return build_project.build(
        spec_path=SPECS / f"{name}.spec.json",
        profile_path=profile,
        out_dir=base / "out",
        provider=build_project.TranscriptProvider(transcript_path),
        transcript_path=transcript_path,
        **kwargs)


def product_texts(product: Path) -> str:
    chunks = []
    for path in sorted(product.rglob("*")):
        if path.is_file() and path.suffix in {".py", ".md", ".json", ".txt", ".lock"}:
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


class CalculatorPipelineTest(unittest.TestCase):
    def test_full_pipeline_produces_verified_independent_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_build(tmp, created_at="2026-12-11T12:00:00Z")
            project = Path(result["project"])
            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["manifest"]["stage"], "verified")
            for relative in ("main.py", "README.md", "scaffold_contract.json",
                             "app_manifest.json", "manifest.json", "requirements.txt",
                             "requirements.lock", "src/calccore/parser.py",
                             "src/calccore/ops.py", "src/calccore/formatting.py",
                             "tests/test_parser.py", "tests/test_ops.py",
                             "tests/test_formatting.py", "tests/test_integration.py",
                             "tests/t_acc_cases.json"):
                self.assertTrue((project / relative).is_file(), relative)
            manifest = json.loads((project / "app_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["verification"]["verified_at"], "2026-12-11T12:00:00Z")
            self.assertIn("T-ACC", manifest["verification"]["notes"])
            stages = [entry["stage"] for entry in result["stages"]]
            for expected in ("stage1_scaffold", "stage2_encode", "stage3_assemble",
                             "self_check", "finalize_manifest"):
                self.assertIn(expected, stages)
            self.assertEqual(result["repairs"], [])
            evidence = Path(result["evidence"])
            for relative in ("stage_log.json", "unit_tests.txt", "integration_tests.txt",
                             "build_summary.json", "checks.json", "repair_log.json",
                             "source/spec.json", "source/profile.json"):
                self.assertTrue((evidence / relative).is_file(), relative)
            self.assertEqual(
                len(json.loads((evidence / "build_summary.json").read_text(
                    encoding="utf-8"))["modules"]),
                3)
            summary = json.loads((evidence / "build_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["policy_ref"]["version"], POLICY_DOC["version"])
            self.assertEqual(summary["policy_ref"]["policy_id"], "POLICY-IDEAFLOW-TACC")
            self.assertEqual(len(summary["policy_ref"]["sha256"]), 64)
            calls_file = evidence / "model_calls.jsonl"
            self.assertTrue(calls_file.is_file())
            calls = [json.loads(line) for line in calls_file.read_text(
                encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(calls)
            for call in calls:
                for key in ("call_id", "request_id", "stage", "role", "provider",
                            "input_sha256", "output_sha256", "status", "duration_ms"):
                    self.assertIn(key, call)
            self.assertTrue(any(call["stage"] == "codegen" for call in calls))
            for relative, digest in summary["final_files"].items():
                self.assertEqual(
                    digest, hashlib.sha256((project / relative).read_bytes()).hexdigest(),
                    relative)

    def test_generated_entry_has_no_manual_business_logic(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_build(tmp)
            entry = (Path(result["project"]) / "main.py").read_text(encoding="utf-8")
            self.assertIn("from calccore.parser import tokenize", entry)
            self.assertIn("print(format_result(result))", entry)
            self.assertNotIn("if operator ==", entry)

    def test_wordcount_product_has_no_calculator_hardcoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_build(tmp, "wordcount")
            self.assertEqual(result["status"], "passed")
            product = Path(result["project"])
            text = product_texts(product).lower()
            self.assertNotIn("calccore", text)
            self.assertNotIn("calculator", text)
            self.assertNotIn("format_result", text)
            self.assertIn("textstats", text)
            manifest = json.loads((product / "app_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["app_name"], "IdeaFlow WordCount")
            self.assertEqual(manifest["stage"], "verified")


class RepairLoopTest(unittest.TestCase):
    def test_unit_repair_loop_fixes_wrong_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            replies = transcript()
            replies["codegen:MOD-M-02"] = {"code": BUGGY_OPS,
                                           "notes": "故意写错，等待返修"}
            result = run_build(tmp, replies=replies)
            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["manifest"]["stage"], "verified")
            self.assertTrue(any(item["level"] == "unit" for item in result["repairs"]))
            repaired = [item for item in result["repairs"] if item["level"] == "unit"]
            self.assertEqual(repaired[0]["module_id"], "MOD-M-02")
            self.assertTrue(repaired[0]["changed"])
            ops = Path(result["project"]) / "src/calccore/ops.py"
            self.assertEqual(ops.read_text(encoding="utf-8"),
                             replies["repair:MOD-M-02:1"]["code"])
            self.assertIn("def _parse_expression", ops.read_text(encoding="utf-8"))
            summary = json.loads((Path(result["evidence"]) / "build_summary.json")
                                 .read_text(encoding="utf-8"))
            self.assertEqual(
                summary["final_files"]["src/calccore/ops.py"],
                hashlib.sha256(ops.read_bytes()).hexdigest())
            self.assertTrue(any(row.get("module_id") == "MOD-M-02"
                                for row in summary.get("repairs") or []))
            provider_calls = [call["request_id"]
                              for call in json.loads(
                                  (Path(result["evidence"]) / "build_summary.json")
                                  .read_text(encoding="utf-8"))["provider_calls"]]
            self.assertIn("repair:MOD-M-02:1", provider_calls)

    def test_failed_verification_does_not_fake_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = json.loads((SPECS / "calculator.app.json").read_text(encoding="utf-8"))
            profile["usage_examples"][0]["stdout"] = "999"
            profile_path = Path(tmp) / "bad.app.json"
            write_json(profile_path, profile)
            with self.assertRaisesRegex(build_project.BuildError, "ASSEMBLY_NOT_VERIFIED"):
                run_build(tmp, profile_path=str(profile_path), max_unit_rounds=0,
                          max_integration_rounds=0)
            product = Path(tmp) / "out" / "project"
            manifest = json.loads((product / "app_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["stage"], "draft")
            self.assertNotIn("verification", manifest)

    def test_missing_replay_reply_is_reported_with_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            replies = transcript()
            del replies["codegen:MOD-M-03"]
            with self.assertRaisesRegex(build_project.BuildError, "NO_REPLY"):
                run_build(tmp, replies=replies)
            stage_log = Path(tmp) / "out" / "evidence" / "stage_log.json"
            stages = json.loads(stage_log.read_text(encoding="utf-8"))["stages"]
            self.assertEqual(stages[-1]["status"], "failed")
            self.assertIn("NO_REPLY", stages[-1]["detail"])


if __name__ == "__main__":
    unittest.main()
