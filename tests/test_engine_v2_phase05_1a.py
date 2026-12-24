"""Wave 1 control plane regression tests."""
import hashlib
import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))
sys.path.insert(0, str(ROOT / "scripts"))

import assembly
import change_control
import entry
import execution_contract as execution
import feature_spec_reviser as reviser
import file_scope
import run_t_acc
import scaffold_contract as schema
import spec_gate
from tacc import baseline


def spec():
    return json.loads((ROOT / "cases/specs/wordcount.spec.json").read_bytes())


def test_R35_validator_is_required():
    with patch.dict(sys.modules, {"jsonschema": None}):
        with pytest.raises(schema.ScaffoldError, match="SCHEMA_VALIDATOR_MISSING"):
            schema.validate_contract({}, "spec.schema.json")
        with pytest.raises(run_t_acc.TaccInternalError, match="SCHEMA_VALIDATOR_MISSING"):
            run_t_acc._validate_schema({}, Path("unused"), "report")


def test_R05_exact_files():
    assert file_scope.allows("foo.py/a", ["foo.py"])
    assert not file_scope.allows("foo.py/a", ["foo.py"], strict=True)
    assert not file_scope.overlaps(["foo.py"], ["foo.py/a"], strict=True)
    assert file_scope.overlaps(["src/**/*.py"], ["SRC/a.py"], strict=True)


def test_R36a_schema_and_continuity():
    old = spec()
    new, delta = reviser.revise_and_review_spec(old, [{"title": "export", "description": "write CSV"}])
    schema.require_valid(new, "spec.schema.json", "A3")
    assert new["parent_snapshot_ref"] == old["snapshot_ref"]
    assert delta["production_eligible"] is False
    with pytest.raises(spec_gate.SpecGateError, match="离线"):
        entry.validate_imported_spec(new)
    for mid in ("M01", "M-01", "m_auth", "M-01|m_auth"):
        new["modules"][-1]["id"] = mid
        assert bool(schema.validate_contract(new, "spec.schema.json")) == ("|" in mid)


@pytest.mark.parametrize("checkpoint", [True, False])
def test_R03a_single_iteration_and_R26_checkpoint(tmp_path, checkpoint):
    from project_manager import ProjectManager
    from tests.test_a3_feature_upgrade_loop import _wait_until

    manager = ProjectManager(tmp_path / "projects", mock=True)
    try:
        manager.create("iteration")
        runtime = manager.agent
        runtime.start(spec(), json.dumps(spec()).encode())
        runtime.process({"type": "human_op", "action": "approve"})
        for _ in range(50):
            active = [k for k, t in runtime.tasks.items() if t["status"] == "running"]
            if not active:
                break
            for tid in active:
                runtime.process({"type": "ai_report", "task_id": tid, "result": "done"})
        assert runtime.status == "delivery_pending"
        fid = runtime.start_feedback_plan({"items": [
            dict(kind="new_feature", title="export", description="write CSV") ]})["feedback_id"]

        def detail():
            return runtime.get_feedback_detail(fid)

        assert _wait_until(lambda: detail()["feedback"]["status"] == "ready")
        draft = detail()["draft"]
        packet = dict(change_id=draft["change_id"], expected_feedback_revision=detail()["feedback"]["revision"],
                      expected_draft_hash=draft["draft_hash"], idempotency_key="once",
                      expected_workspace_hash=draft["base_revision"]["workspace_hash"],
                      expected_delivery_id=runtime.delivery["delivery_id"])
        original = runtime.iteration_id
        with patch.object(runtime, "begin_iteration", wraps=runtime.begin_iteration) as begin, patch.object(
                runtime, "_auto_checkpoint", wraps=runtime._auto_checkpoint if checkpoint else None) as cp:
            if not checkpoint:
                cp.return_value = None
            txn = runtime.confirm_feedback(fid, packet, manager=manager)
            expected = "execution_started" if checkpoint else "aborted"
            assert _wait_until(lambda: (detail()["transaction"] or {}).get("status") == expected)
            assert runtime.confirm_feedback(fid, packet, manager=manager)["txn_id"] == txn["txn_id"]
            if checkpoint:
                assert begin.call_count == 1
                iid = runtime._upgrade["iteration_id"]
                assert iid == runtime.iteration_id == detail()["transaction"]["iteration_id"]
                assert iid == detail()["feedback"]["iteration_id"] != original
                assert json.loads(runtime.iteration_store._path("iterations", iid).read_bytes())["iteration_id"] == iid
            else:
                assert not begin.called and runtime.iteration_id == original
                assert runtime.spec["version"] == 1 and runtime.delivery
    finally:
        manager.close()


def test_R09_production_review():
    old = spec()
    items = [dict(title="export", description="CSV output")]
    addition = reviser._build_heuristic_addition(old, items)
    calls = []
    response = dict(verdict="approved", blocking=0, removed_modules=[], production_eligible=True,
                    issues=[], checks=dict(existing_acceptance_preserved=True, snapshot_chain_continuous=True,
                                           independent_reviewer=True))

    def reviewer(_, prompt):
        calls.append(json.loads(prompt))
        return response

    def run(provider=reviewer):
        return reviser.revise_and_review_spec(old, items, production=True,
                                              reviser_provider=lambda *_: addition, reviewer_provider=provider)

    new, diff = run()
    assert len(calls) == 1 and calls[0]["candidate"]["modules"] == new["modules"]
    assert new["review"]["reviewer_role"] == "independent_spec_reviewer"
    assert diff["production_eligible"] is True and diff["removed_modules"] == []
    with pytest.raises(spec_gate.SpecGateError):
        run(None)
    for key, invalid in (("verdict", "rejected"), ("blocking", False), ("removed_modules", ["M01"]),
                         ("production_eligible", 1), ("checks", {}),
                         ("checks", dict(response["checks"], independent_reviewer="false"))):
        with patch.dict(response, {key: invalid}), pytest.raises(spec_gate.SpecGateError):
            run()
    addition["added_acceptance"][0]["source_req"] = "R-999"
    with pytest.raises(spec_gate.SpecGateError):
        run()


def test_R01_projection_and_R02_tamper():
    from plan_adapter import plan_from_spec

    body = spec()
    scaffold = schema.build_scaffold_contract(body)
    plan = plan_from_spec(body)
    plan["tasks"][0].update(scope_kind="file", owned_paths=["a.py"], historical_retained=False, feature_id="F1")
    published, auth = change_control.publish_feature_plan(body, scaffold, plan, feature_id="F1",
                                                          status="approved", created_at=plan["created_at"])
    assert change_control.plan_core(published) == change_control.plan_core(dict(published, status="draft"))
    pin = execution.execution_input_pin(body, published, scaffold, auth)
    assert pin["pin_version"] == 2
    execution.verify_execution_input_pin(pin, body, published, scaffold, auth)
    for target, key, bad in [(published, "status", "draft"), (published, "feature_auth_hash", "0"*64),
                             (published["tasks"][0], "owned_paths", ["b.py"]), (body, "version", 8),
                             (scaffold, "directories", ["extra"]), (auth, "feature_id", "F2")]:
        with patch.dict(target, {key: bad}), pytest.raises((ValueError, spec_gate.SpecGateError)):
            execution.verify_execution_input_pin(pin, body, published, scaffold, auth)
    for old_pin in [execution.inputs(body, plan, scaffold),
                    execution.execution_input_pin(body, plan, scaffold, pin_version=1)]:
        execution.verify_execution_input_pin(old_pin, body, plan, scaffold)


def test_R36b_plan_and_task_fields():
    from plan_adapter import plan_from_spec
    plan = plan_from_spec(spec())
    extra = dict(scope_kind="package", owned_paths=["src/a.py"], feature_id="F1",
                 historical_retained=True, allowed_extensions=[".py"], max_files=2, test_paths=["test_a.py"])
    plan["tasks"][0].update(extra)
    schema.require_valid(plan, "plan.schema.json", "plan")
    normalized = entry.normalize_tasks(plan)[0][0]
    assert all(normalized[k] == v for k, v in extra.items())
    for key in ["status", "created_at"]:
        assert schema.validate_contract({k:v for k,v in plan.items() if k != key}, "plan.schema.json")
    plan["tasks"][0]["status"] = "done"
    assert schema.validate_contract(plan, "plan.schema.json")


def test_R10_baseline_intent_and_R25_raw_archive(tmp_path):
    from tests.test_run_t_acc import build_sample_project, freeze

    workspace, spec_path = build_sample_project(tmp_path)
    parent = freeze(workspace, spec_path, tmp_path / "baseline-v1.json")
    cases = workspace / "tests/t_acc_cases.json"
    original = cases.read_bytes()
    assert (tmp_path / "cases-v1.json").read_bytes() == original
    cases.write_bytes(original + b"\r\n")
    candidate = baseline.baseline_candidate(workspace, parent, spec_path=spec_path)
    modified = dict(candidate, candidate_hash="ignored", approval={}, approved_by="other",
                    baseline_file_sha256="external")
    assert baseline.candidate_hash(modified) == candidate["candidate_hash"]
    assert baseline.candidate_hash(dict(candidate, version=9)) != candidate["candidate_hash"]
    payload, intent = baseline.prepare_baseline_intent(candidate, "reviewer", "approved", "2026-01-01T00:00:00Z")
    schema.require_valid(intent, "baseline-intent.schema.json", "intent")
    assert "baseline_file_sha256" not in payload
    baseline.upgrade_baseline(workspace, parent_baseline_path=parent, spec_path=spec_path,
                              approved_by="reviewer", reason="approved", expected_candidate=candidate)
    raw = (tmp_path / "baseline-v2.json").read_bytes()
    saved = json.loads((tmp_path / "baseline-v2.intent.json").read_bytes())
    assert saved["expected_baseline_file_sha256"] == hashlib.sha256(raw).hexdigest()
    assert (tmp_path / "cases-v1.json").read_bytes() == original
    assert (tmp_path / "cases-v2.json").read_bytes() == cases.read_bytes() != original


def test_R28_structural_conflicts(tmp_path):
    source = tmp_path / "a.py"
    source.write_bytes(b"x")
    for paths in (["a.py", "a.py/b"], ["A/s", "a/t"], ["x"*241]):
        with pytest.raises(ValueError):
            file_scope.check_fs_structural_conflict(tmp_path, paths)
    os.link(source, tmp_path / "alias")
    with pytest.raises(ValueError):
        file_scope.check_fs_structural_conflict(tmp_path, ["a.py"])


def delivery(tmp_path):
    root = tmp_path / "product"
    root.mkdir()
    app = dict(stage="draft", entrypoint=dict(path="main.py"))
    schema.write_json(root / "app_manifest.json", app)
    (root / "main.py").write_bytes(b"pass")
    schema.write_json(root / "project_files.json", dict(files=["main.py", "app_manifest.json"]))
    assembly.write_g1_manifest(root, app)
    return root


def test_R29_external_inventory(tmp_path):
    import delivery_files as files
    root = delivery(tmp_path)
    first = files.seal_inventory(root, tmp_path / "control")
    old = first.read_bytes()
    (root / "main.py").write_bytes(b"changed")
    second = files.seal_inventory(root, tmp_path / "control")
    assert first.name == "inventory-r1.json" and second.name == "inventory-r2.json"
    assert first.read_bytes() == old != second.read_bytes()
    with pytest.raises(ValueError):
        files.seal_inventory(root, root)
    (root / "project_files.json").write_text('{"files":[{}]}')
    with pytest.raises(ValueError):
        assembly.write_g1_manifest(root, {})


@pytest.mark.parametrize("mask", range(4))
def test_R34_transition_recovery(tmp_path, mask):
    import delivery_files as files
    root = delivery(tmp_path)
    pin = files.prepare_verification_transition(root, tmp_path / "control", verified_at="2026-01-01T00:00:00Z")
    intent = json.loads(next(Path(n) for n in pin if "intent" in n).read_bytes())
    for idx, (name, value) in enumerate(intent["targets"].items()):
        if mask & (1 << idx):
            schema.write_json(root / name, value)
    original = (root / "manifest.json").read_bytes()
    (root / "manifest.json").write_bytes(original + b" ")
    with pytest.raises(ValueError, match="UNEXPECTED_METADATA"):
        files.recover_verification_transition(root, pin)
    (root / "manifest.json").write_bytes(original)
    for _ in range(2):
        assert files.recover_verification_transition(root, pin) == intent
        assert not assembly.verify_g1_manifest(root)
    (root / "main.py").write_bytes(b"tamper")
    with pytest.raises(ValueError, match="SEALED_INVENTORY_MISMATCH"):
        files.recover_verification_transition(root, pin)


def test_R02_runtime_verifies_published_plan_before_approval(tmp_path):
    import agent
    old = json.loads((ROOT / "cases/specs/jiaowu.spec.json").read_bytes())
    items = [dict(title="export", description="export CSV")]
    response = dict(verdict="approved", blocking=0, removed_modules=[], production_eligible=True,
                    issues=[], checks=dict(existing_acceptance_preserved=True, snapshot_chain_continuous=True,
                                           independent_reviewer=True))
    updated, _ = reviser.revise_and_review_spec(
        old, items, production=True, reviser_provider=lambda *_: reviser._build_heuristic_addition(old, items),
        reviewer_provider=lambda *_: response)
    runtime = agent.RealtimeAgent(tmp_path, mock=True, upload_path=tmp_path / "upload.json")
    try:
        runtime.auto_deps = False
        runtime.start(old, b"{}")
        runtime.process({"type": "human_op", "action": "approve"})
        for task in runtime.tasks.values():
            task["status"] = "done"
        runtime.mock = False
        preview = runtime.preview_change({"spec": updated})
        runtime.confirm_change(dict(change_id=preview["change_id"], expected_baseline=preview["baseline_hash"]))
        plan = json.loads((tmp_path / "plan.json").read_bytes())
        assert plan["feature_auth_hash"] == preview["feature_authorization"]["feature_auth_hash"]
        runtime._return_plan({"return_to": "plan", "reason": "review dependencies"}, "reviewer")
        revised = json.loads((tmp_path / "plan.json").read_bytes())
        assert revised["feature_auth_hash"] != plan["feature_auth_hash"]
        plan = revised
        tampered = deepcopy(plan)
        tampered["tasks"][0]["owned_paths"].append("unexpected.py")
        schema.write_json(tmp_path / "plan.json", tampered)
        with pytest.raises(ValueError, match="INPUT_VERSION_STALE"):
            runtime._plan_op({"action": "approve"})
        schema.write_json(tmp_path / "plan.json", plan)
        schema.write_json(tmp_path / "scaffold_contract.json", schema.build_scaffold_contract(updated))
        runtime.codegen = False
        runtime._plan_op({"action": "approve"})
        assert runtime._input_pin["pin_version"] == 2
        runtime._check_inputs()
        schema.write_json(tmp_path / "plan.json", tampered)
        with pytest.raises(ValueError, match="INPUT_VERSION_STALE"):
            runtime._check_inputs()
    finally:
        runtime.close()


def test_R35_runner_exit_code(tmp_path):
    with patch.dict(sys.modules, {"jsonschema": None}):
        code = run_t_acc.main(["--workspace", str(tmp_path), "--spec", str(tmp_path / "missing.json"),
                               "--out", str(tmp_path / "attempt" / "report.json")])
        assert code == 3


def test_R28_parent_link(tmp_path):
    import subprocess
    folder = tmp_path / "folder"
    folder.mkdir()
    alias = tmp_path / "alias"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(folder)],
                       check=True, capture_output=True)
    else:
        alias.symlink_to(folder, target_is_directory=True)
    with pytest.raises(ValueError, match="LINKED_PATH"):
        file_scope.check_fs_structural_conflict(tmp_path, ["alias/new.py"])
