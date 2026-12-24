"""Terminal report invariants shared by runner, recovery and delivery."""
REQUIRED_CHECK_IDS = ('functional_check', 'g1_engineering', 'coverage', 'anti_shell',
                      'baseline', 'entry_behavior', 'integrity', 'case_execution')


def validate_acceptance_report(report, *, strict=True):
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
