"""Connect approved workbench runs to the project builder and immutable gate attempts."""
import json
from pathlib import Path
import re
import shutil
import tempfile

import assembly
import codegen
import repair as module_repair
import scaffold_contract
import tacc_repair
import testgen
from model_failure import permanent
from build_project import ROOT, POLICY_PATH
from t_acc_pipeline import control_root


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


_PROFILE_RULES = testgen.CONTRACT_RULE + (
    '有状态用例可提供 setup_calls（本模块导出调用的字符串数组，按顺序执行且必须成功），'
    '例如先用 setup_calls=["handle04(\'2+3\')"] 再断言 handle04(\'ans*2\')，新会话则不写前置。'
    'cli.steps、cli.render 与 cli.exceptions 合计须直接调用全部模块的每个导出。'
    'cli.exceptions 数组项用 {exception,module,function} 调用错误处理导出，传入异常对象，'
    '返回 (stderr,退出码) 或字符串（exit_code 默认 1）；静态映射用 {exception,stderr,exit_code}。'
    'health_check.expected_stdout_contains 必须为字符串（string），不能是数组，'
    'health_check.expected_exit_codes 必须为整数数组。'
    'execution.command 每项必须是非空字符串，测空白或空输入用 "   " 或省略参数，禁止传 ""。'
    'oracle_ref 必须是引用对应 ACC-xx 的非空字符串，如 spec.json#ACC-01。'
    '每个 (export, category) 至少一条独立 unit_test，模块内 name 唯一，'
    '不得跨类别复用名称或用同一测试覆盖同一 ACC 的多个场景。'
)

_PROFILE_SYSTEM_PROMPT = (
    "为已确认规格生成纯标准库 Python CLI 产品画像，仅输出单个合法 JSON 对象。"
    "cli.arguments 为 [{name,count:1}]，missing_args 含 stderr/exit_code，"
    "cli.steps 为 [{module:模块ID,function,args:[参数名],var:结果变量名}]，"
    "cli.render 含 module,function,arg,to:stdout，"
    "顶层含 app_name,app_type:cli,summary,health_check(mode:cli_smoke,command 数组"
    "必须严格以 [\"python\", \"main.py\"] 开头且不加 -B 等解释器选项,"
    "expected_exit_codes,expected_stdout_contains,timeout_seconds),"
    "usage_examples:[{argv,stdout,exit_code}],user_journeys:[{journey_id:UJ-01,title,steps,"
    "expected_outcome}]。modules 按规格模块ID索引，每项含 unit_tests 数组，每个导出均需"
    "normal/boundary/error，字段 category,name,export,call(Python 调用表达式),"
    "expect 或 raises,acc(验收ID数组)。external_cases 数组含 acc(单个ID),category,"
    "test_ref(cli:唯一名),execution.command(必须严格以 [\"python\", \"main.py\"] 开头，"
    "不得加 -B 且不得调用 eval/ 等外部脚本),expected(stdout 或 stderr 含换行、exit_code),"
    "oracle_ref。所有验收ID均覆盖 normal/boundary/error 三类场景，预期以规格为准。"
    + _PROFILE_RULES
)


def _paired_profile(spec):
    # Only reuse a paired profile for an exact spec match (IDs alone are not unique).
    for path in (ROOT / "cases/specs").glob("*.spec.json"):
        paired = path.with_name(path.name.removesuffix(".spec.json") + ".app.json")
        if paired.is_file() and read(path) == spec:
            return read(paired)
    return None


def _normalize_entry_command(command, entry_file):
    """把常见解释器等价写法（python -B / python3 / py -3 / ./main.py）规范成 [python, entry_file, ...]。"""
    if not isinstance(command, list) or len(command) < 2:
        return command
    head = str(command[0]).strip().lower()
    if head not in {"python", "python3", "py"}:
        return command
    idx = 1
    while idx < len(command) and str(command[idx]).strip() in {"-B", "-u", "-3"}:
        idx += 1
    if idx >= len(command):
        return command
    script = str(command[idx]).replace("\\", "/").strip()
    while script.startswith("./"):
        script = script[2:]
    if script != entry_file:
        return command
    return ["python", entry_file, *command[idx + 1:]]


def _normalize_profile_commands(profile, entry_file):
    if not isinstance(profile, dict):
        return profile
    hc = profile.get("health_check")
    if isinstance(hc, dict):
        if isinstance(hc.get("command"), list):
            hc["command"] = _normalize_entry_command(hc["command"], entry_file)
        contains = hc.get("expected_stdout_contains")
        if isinstance(contains, list) and len(contains) == 1 and isinstance(contains[0], str):
            hc["expected_stdout_contains"] = contains[0]
    for case in profile.get("external_cases") or []:
        execution = case.get("execution") if isinstance(case, dict) else None
        if isinstance(execution, dict) and isinstance(execution.get("command"), list):
            execution["command"] = _normalize_entry_command(execution["command"], entry_file)
    return profile


def _compact_profile_spec(spec):
    """Keep only fields needed to derive the product profile and test plan."""
    keep = ("spec_id", "version", "architecture", "modules", "acceptance",
            "non_goals", "open_items", "constraints")
    compact = {key: spec[key] for key in keep if key in spec}
    return compact or dict(spec)


def product_profile(spec, provider, *, use_paired=True):
    if use_paired:
        paired = _paired_profile(spec)
        if paired is not None:
            return paired
    return provider(
        _PROFILE_SYSTEM_PROMPT,
        json.dumps({**_compact_profile_spec(spec),
                    "scaffold_modules": scaffold_contract.build_scaffold_contract(spec)["modules"]},
                   ensure_ascii=False), request_id="profile")


def _validate_profile_and_plan(spec, profile, policy):
    scaffold = scaffold_contract.build_scaffold_contract(spec, package=profile.get("package"))
    entry_file = scaffold["assembly"]["entry_file"]
    _normalize_profile_commands(profile, entry_file)
    # Run the same manifest validation as write_stage1 before leaving the retry boundary.
    scaffold_contract.build_manifest_draft(spec, scaffold, profile=profile, created_at=scaffold["created_at"])
    entry = ["python", entry_file]
    checks = [profile.get("health_check", {})] + [
        case.get("execution", {}) for case in profile.get("external_cases", [])]
    if any(check.get("command", [])[:2] != entry for check in checks):
        raise ValueError("CLI 探活和外部测试必须直接运行工程入口")
    entry_source = assembly.generate_entry_source(scaffold, profile)
    problems = assembly.check_entry_calls(entry_source, scaffold)
    if problems:
        raise assembly.AssemblyError("SHELL_ENTRY", "；".join(problems))
    plan = testgen.plan_unit_tests(spec, scaffold, profile, policy=policy)
    for module in scaffold["modules"]:
        module_plan = plan[module["module_id"]]
        source = testgen.build_unit_test_source(module, module_plan)
        testgen.require_unit_test_quality(source, module, module_plan)
    cases = testgen.build_case_mapping_document(testgen.case_mapping_entries(
        spec, scaffold, plan, external_cases=profile.get("external_cases"), policy=policy))
    scaffold_contract.require_valid(cases, "test-case.schema.json", "验收用例")
    return scaffold, plan, cases


def prepare(root, spec, provider, *, use_paired=True):
    paired = _paired_profile(spec) if use_paired else None
    profile = paired if paired is not None else product_profile(spec, provider, use_paired=False)
    policy = read(POLICY_PATH)
    try:
        scaffold, plan, cases = _validate_profile_and_plan(spec, profile, policy)
    except Exception as exc:
        if permanent(exc):
            raise
        if paired is not None:
            raise
        repair_user = json.dumps({
            "spec": _compact_profile_spec(spec),
            "scaffold_modules": scaffold_contract.build_scaffold_contract(spec)["modules"],
            "previous_profile": profile,
            "validation_error": f"{type(exc).__name__}: {exc}",
            "requirement": (
                "修正产品画像使其通过全部校验：health_check.command 和所有 external_cases[*].execution.command "
                "必须以 [\"python\", \"main.py\"] 开头（不调用外部脚本）；"
                "所有验收 ID 覆盖 normal/boundary/error 三类场景且 test_ref 唯一。"
                + _PROFILE_RULES
            ),
        }, ensure_ascii=False)
        profile = provider(_PROFILE_SYSTEM_PROMPT, repair_user, request_id="profile:retry")
        scaffold, plan, cases = _validate_profile_and_plan(spec, profile, policy)
    scaffold_contract.write_stage1(root, spec, profile=profile, package=profile.get("package"),
                                   created_at=scaffold["created_at"])
    return {"profile": profile, "plan": plan, "cases": cases, "scaffold": scaffold, "done": []}


def generate(root, spec, build, task, provider):
    scaffold = build["scaffold"]
    module = codegen.match_module(scaffold, task)
    if not module:
        raise ValueError("编码任务与骨架模块不匹配")
    key = module["module_id"]
    result = codegen.generate_scaffolded(
        task, root, lambda system, user: provider(system, user, request_id=f"codegen:{key}"),
        module={**module, "approved_cases": build["plan"][key]["cases"]},
        scaffold=scaffold, require_test=False, write_test=False)
    # Publish only tests whose imports are available. Tests can precede later code in the DAG.
    if key not in build["done"]:
        plan = build["plan"][key]
        source = testgen.build_unit_test_source(module, plan)
        testgen.require_unit_test_quality(source, module, plan)
        path = root / module["test_file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
        if len(build["done"]) + 1 == len(scaffold["modules"]):
            assembled = assembly.assemble(root, spec, scaffold, build["profile"],
                                          case_mapping=build["cases"])
            scaffold_contract.require_valid(assembled["manifest"], "app-manifest.schema.json",
                                             "成品清单")
        build["done"].append(key)
    return result


def refresh_delivery_manifest(root):
    """Bind the final source bytes after module repairs and before snapshotting."""
    assembly.write_g1_manifest(root, read(root / "app_manifest.json"))


def mark_manifest_verified(root):
    """Update only the live delivery files. The gate report stays in its immutable attempt."""
    path = root / "app_manifest.json"
    manifest = assembly._manifest_document(
        read(path), verified=True, acceptance_report_path=None, verified_at=None)
    manifest["verification"]["notes"] = "T-ACC 验收通过，报告保存在本次验收的控制区。"
    scaffold_contract.write_json(path, manifest)
    assembly.write_g1_manifest(root, manifest)


def repair_module(root, build, task, provider, evidence, *, failure=None):
    scaffold = build["scaffold"]
    module = codegen.match_module(scaffold, task)
    if not module:
        raise ValueError("失败测试未绑定骨架模块")
    round_no = task["repair_round"]
    approval = task.pop("_approved_retry", None)
    plan = build["plan"][module["module_id"]]
    path = root / module["test_file"]
    source = path.read_text(encoding="utf-8")
    problems = testgen.validate_unit_test_source(source, module, plan)
    if problems:
        restored = testgen.build_unit_test_source(module, plan)
        testgen.require_unit_test_quality(restored, module, plan)
        path.write_text(restored, encoding="utf-8", newline="\n")
        module_repair.purge_bytecode(root)
        return {"changed": False, "test_restored": True, "round": round_no}
    rid = (f"repair:{module['module_id']}:approved-{approval['decision_id']}" if approval
           else f"repair:{module['module_id']}:{round_no}")
    failure_data = (failure if failure is not None
                    else module_repair.parse_failure(str((evidence or {}).get("stdout_tail") or "")))
    result = module_repair.apply_module_repair(
        root, module, scaffold, failure_data,
        lambda system, user: provider(system, user, request_id=rid), round_no=round_no,
        approved_retry=approval)
    if result.get("proposal") is not None:
        if approval:
            raise ValueError("重新对齐失败：未返回实现，请人工核对规格与骨架差异")
        task["_repair_proposal"] = {"proposal": result["proposal"], "failure": evidence.get("stdout_tail", "")}
        raise ValueError(f"需人工批准重新对齐骨架契约：{result['proposal'].get('reason', '')}")
    return result


def attempt_dir(root, meta):
    name = Path(meta.get("attempt_dir") or "").name
    if not re.fullmatch(r"attempt-\d+(?:-\d+)?", name):
        return None
    folder = control_root(root) / "attempts" / name
    if folder.resolve() != folder or not folder.is_dir():
        return None
    return folder


def latest(root, meta):
    empty = {"report": None, "pipeline": None}
    folder = attempt_dir(root, meta)
    if not folder:
        return empty
    try:
        pipeline = folder / "pipeline.json"
        report = folder / "acceptance_report.json"
        if pipeline.resolve() != pipeline or report.resolve() != report:
            return empty
        info = read(pipeline)
        return {"pipeline": info, "report": read(report) if report.is_file() else None}
    except (OSError, ValueError):
        return empty


def repair(root, meta, profile, provider):
    folder = attempt_dir(root, meta)
    if not folder:
        return {"status": "blocked", "detail": "缺少验收 attempt"}
    original = folder / "app"
    scaffold = read(original / "scaffold_contract.json")
    paths = [scaffold["assembly"]["entry_file"]] + [m["file_path"] for m in scaffold["modules"]]
    # The report binds the exact sandbox digest, excluding orchestrator logs.
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp) / "app"
        shutil.copytree(original, work)
        outcome = tacc_repair.repair_from_report(
            workspace=work, spec_path=root / "spec.json", report_path=folder / "acceptance_report.json",
            scaffold=scaffold, profile=profile, provider=provider, max_rounds=1,
            evidence_dir=folder.parent.parent / "repairs" / folder.name, rerun_tacc_gate=False)
        if outcome["status"] == "repaired":
            for rel in paths:
                if (not (original / rel).resolve().is_relative_to(original.resolve())
                        or not (root / rel).resolve().is_relative_to(root.resolve())
                        or not (work / rel).resolve().is_relative_to(work.resolve())
                        or (root / rel).read_bytes() != (original / rel).read_bytes()):
                    return {"status": "blocked", "detail": "返修目标越界或工程已变化"}
            for rel in paths:
                if (work / rel).read_bytes() != (original / rel).read_bytes():
                    shutil.copyfile(work / rel, root / rel)
            refresh_delivery_manifest(root)
        return outcome
