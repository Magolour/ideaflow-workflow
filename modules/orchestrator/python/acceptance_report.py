"""Terminal report invariants shared by runner, recovery and delivery."""
import hashlib
import json
from pathlib import Path

REQUIRED_CHECK_IDS = ('functional_check', 'g1_engineering', 'coverage', 'anti_shell',
                      'baseline', 'entry_behavior', 'integrity', 'case_execution')


def validate_acceptance_report(report, *, strict=True, policy_version=None, capability=None,
                               report_path=None):
    profile = report.get("checks_profile")
    required = policy_version == "v2" and capability == "web_service"
    if required and profile != "v2:web_service" and report.get("status") == "passed":
        raise ValueError("WEB_POLICY_DOWNGRADE")
    status, code = report.get('status'), report.get('exit_code')
    if type(code) is not int or (status, code) not in {
            ('passed', 0), ('failed', 1), ('error', 2), ('error', 3)}:
        raise ValueError('REPORT_STATUS_CONFLICT')
    if status == 'failed' and not report.get('failures'):
        raise ValueError('REPORT_FAILURE_MISSING')
    if status != 'passed':
        return
    checks = report.get('checks') or []
    ids = [row.get('id') for row in checks]
    if len(ids) != len(set(ids)) or set(REQUIRED_CHECK_IDS) - set(ids):
        raise ValueError('REPORT_CHECKS_INCOMPLETE')
    if required or profile == "v2:web_service" or "web_quality" in ids:
        if "web_quality" not in ids:
            raise ValueError("WEB_QUALITY_MISSING")
        refs = [e for e in report.get("evidence", []) if e.get("kind") == "web_quality"]
        if len(refs) != 1:
            raise ValueError("WEB_QUALITY_EVIDENCE_MISSING")
        path = Path(refs[0]["path"])
        if (path.name != "web_quality.json" or path.is_symlink()
                or (report_path and path.resolve() != Path(report_path).resolve().with_name(path.name))):
            raise ValueError("WEB_QUALITY_PATH")
        try:
            raw = path.read_bytes()
            quality = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise ValueError("WEB_QUALITY_UNREADABLE") from exc
        if (hashlib.sha256(raw).hexdigest() != refs[0].get("sha256")
                or not isinstance(quality, dict)
                or not quality.get("browser", {}).get("checks")
                or any(c.get("driver_kind") != "real_browser" or c.get("status") != "passed"
                       for c in quality["browser"]["checks"])
                or quality.get("status") != "passed"
                or quality.get("policy_version") != "v2"
                or quality.get("capability") != "web_service"
                or quality.get("attempt_id") != report.get("attempt_id")
                or quality.get("baseline_hash") != (report.get("baseline_ref") or {}).get("hash")
                or quality.get("concurrency", {}).get("concurrency") != "passed"
                or any(quality.get(k, {}).get("status") != "passed"
                       for k in ("ast", "browser", "query"))):
            raise ValueError("WEB_QUALITY_INVALID")
    for row in checks:
        if row.get('status') != 'passed' and not (
                not strict and row['id'] == 'scaffold_check' and row.get('status') == 'skipped'):
            raise ValueError('REPORT_CHECK_FAILED')
    scaffold = report.get('scaffold_check', 'passed')
    if isinstance(scaffold, dict):
        scaffold = scaffold.get('status')
    if strict and scaffold != 'passed':
        raise ValueError('SCAFFOLD_NOT_VERIFIED')
    coverage = report.get('coverage') or {}
    required = coverage.get('required_acceptance_ids')
    if (not required or set(required) != set(coverage.get('covered_acceptance_ids') or [])
            or coverage.get('missing_scenarios') or coverage.get('missing_acceptance_ids')
            or not coverage.get('required_cases')
            or coverage['required_cases'] != coverage.get('executed_cases')
            or report.get('failures') or not report.get('evidence')
            or not report.get('spec_ref') or not report.get('policy_ref')
            or (report.get('baseline_ref') or {}).get('status') != 'frozen'):
        raise ValueError('REPORT_EVIDENCE_INCOMPLETE')
