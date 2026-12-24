"""Wave 2 regression tests using the real compiler, runner and disk journal."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'modules/orchestrator/python'), str(ROOT / 'scripts')]
import scaffold_contract as compiler
from tacc import baseline


def package_spec():
    spec = json.loads((ROOT / 'cases/specs/wordcount.spec.json').read_bytes())
    spec['modules'][0].update(scope_kind='package', package_root='src/textstats/tokens',
                              write_paths=['src/textstats/tokens/__init__.py', 'src/textstats/tokens/core.py'],
                              shared_layer='storage')
    return spec


def test_R07_R08_compile_and_cycle():
    spec = package_spec()
    first = compiler.build_scaffold_contract(spec)
    spec['modules'].reverse()
    assert compiler.build_scaffold_contract(spec)['contract_hash'] == first['contract_hash']
    owner = first['modules'][0]
    assert owner['import_path'] == 'textstats.tokens' and owner['shared_tier'] == 1
    assert all(owner['module_id'] in m['allowed_imports'] for m in first['modules'][1:])
    spec['modules'][-1]['depends_on'] = [spec['modules'][0]['id']]
    with pytest.raises(compiler.ScaffoldError, match='IMPORT_CYCLE'):
        compiler.build_scaffold_contract(spec)


@pytest.mark.parametrize('bad', ['def split_words(text): pass', 'if False:\n def split_words(text): return text',
                                 'from . import split_words', 'from ...evil import split_words',
                                 'def split_words(text): return text\nsplit_words = None'])
def test_R11_R12_resolve(tmp_path, bad):
    from symbol_resolver import resolve_export
    module = compiler.build_scaffold_contract(package_spec())['modules'][0]
    facade = tmp_path / module['file_path']
    facade.parent.mkdir(parents=True)
    facade.write_text('from .core import split_words')
    core = facade.with_name('core.py')
    core.write_text('def split_words(text): return text.split()')
    assert resolve_export(tmp_path, module, 'split_words').lineno == 1
    core.write_text(bad)
    with pytest.raises(ValueError):
        resolve_export(tmp_path, module, 'split_words')


def test_R21_R22_R23_immutable_and_merge(tmp_path):
    from tests.test_run_t_acc import build_sample_project, freeze
    root, spec = build_sample_project(tmp_path)
    config = root / 'pytest.ini'
    config.write_text('[pytest]\n')
    parent = freeze(root, spec, tmp_path / 'baseline-v1.json')
    for path in [config, root / 'tests/test_calc.py']:
        raw = path.read_bytes()
        path.write_bytes(raw + b'\n')
        with pytest.raises(ValueError, match='IMMUTABLE'):
            baseline.baseline_candidate(root, parent, spec_path=spec)
        path.write_bytes(raw)
    cases = [dict(case_id='x', acceptance_ids=['a'], category='normal', expected=1)]
    old = [dict(id='a', expected=1), dict(id='b', expected=1)]
    new = [dict(id='a', expected=2), old[1]]
    replacement = dict(cases[0], expected=2)
    assert baseline.merge_cases(cases, [replacement], old, new, ['a']) == [replacement]
    for ids in [['b'], ['a','b']]:
        with pytest.raises(ValueError, match='DRIFT'):
            baseline.merge_cases([dict(cases[0], acceptance_ids=ids)],
                [dict(replacement, acceptance_ids=ids)], old, new, ['a','b'])
    with pytest.raises(ValueError):
        baseline.merge_cases(cases, [dict(replacement, category='error')], old, new, ['a'])
    assert baseline.merge_cases(cases, [dict(replacement, case_id='y')], old, new)[0] == cases[0]


@pytest.mark.parametrize('framework', ['unittest', 'pytest'])
def test_R31_source_proof(tmp_path, framework):
    from tacc.runner import run_case
    from tacc.coverage import evaluate
    (tmp_path / 'test_calc.py').write_text('import unittest\nclass Calc(unittest.TestCase):\n'
        ' def test_sum(self): self.assertEqual(2+3,5)\n')
    ref = 'test_calc.Calc.test_sum' if framework == 'unittest' else 'test_calc.py::Calc::test_sum'
    case = dict(case_id='CASE-sum', test_ref=ref, framework=framework, level='unit',
                timeout_seconds=15, acceptance_ids=['a'], category='normal')
    result = run_case(case, tmp_path)
    assert result['status'] == 'passed', result
    coverage = evaluate([case], [result], required=['a'], core=[],
                        required_sources=['test_calc.py', 'test_other.py'])
    assert coverage['missing_scenarios'] == ['source:test_other.py']


def test_R39_R40_migration(tmp_path):
    from tests.test_run_t_acc import build_sample_project, freeze
    root, spec = build_sample_project(tmp_path)
    parent = freeze(root, spec, tmp_path / 'baseline-v1.json')
    ref = json.loads(parent.read_bytes())['policy_ref']
    assert baseline.resolve_policy(ref).name == 'testing_policy.v2.json'
    candidate = baseline.baseline_candidate(root, parent, spec_path=spec)
    assert candidate['policy_ref'] == ref
    assert baseline.candidate_hash(dict(candidate, policy_migration_hash='a'*64)) != candidate['candidate_hash']
    with pytest.raises(ValueError, match='UNAUTHORIZED'):
        baseline.baseline_candidate(root, parent, spec_path=spec, policy_migration_authorization={})


def test_R41_browser_only():
    from tacc.coverage import evaluate
    case = dict(case_id='case', test_ref='x', executor='page', category='normal', acceptance_ids=['A'])
    result = dict(case_id='case', status='passed', exec_complete=True)
    def missing():
        return evaluate([case], [result], required=['A'], core=[], asset_bundles=[{}],
                        asset_bundle_rules={'require_browser_check': True})['missing_scenarios']
    assert missing() == ['A:browser']
    case['executor'] = 'browser'
    assert not missing()


def passed():
    from acceptance_report import REQUIRED_CHECK_IDS
    return dict(attempt_id='attempt-01', status='passed', exit_code=0,
        checks=[dict(id=i, status='passed') for i in REQUIRED_CHECK_IDS], evidence=['e'],
        spec_ref={'version':1}, policy_ref={'version':2}, baseline_ref=dict(status='frozen'),
        coverage=dict(required_acceptance_ids=['A'], covered_acceptance_ids=['A'],
                      required_cases=1, executed_cases=1))


def test_R44_all_checks():
    from acceptance_report import validate_acceptance_report
    validate_acceptance_report(passed())
    for i in range(8):
        body = passed()
        body['checks'].pop(i)
        with pytest.raises(ValueError):
            validate_acceptance_report(body)
    with pytest.raises(ValueError):
        validate_acceptance_report(dict(passed(), scaffold_check='skipped'))


def test_R03b_R04_R06_feature_views():
    from plan_adapter import plan_feature_upgrade
    from plan_review import review_plan
    spec = package_spec()
    for m in spec['modules']:
        m['estimate_days'] = 2
    plan = plan_feature_upgrade(spec, feature_id='F1', module_ids=[m['id'] for m in spec['modules']])
    code, = [t for t in plan['tasks'] if t['kind'] == 'code']
    assert not code['depends_on'] and len(code['write_paths']) > 2
    assert not review_plan(spec, plan)['counts']['blocking']
    code['estimate_days'] = 10.5
    assert review_plan(spec, plan)['counts']['blocking']
    code['historical_retained'] = True
    assert review_plan(spec, plan)['historical_task_ids'] == [code['task_id']]


def test_R15_R16_R17_ddl(tmp_path):
    from data_layer import ddl_violations, guarded_database
    assert ddl_violations('db.execute("CREATE TABLE records(id)")')
    file = tmp_path / 'data.sqlite'
    with guarded_database(file, owner=True) as db:
        db.execute('create table records(id)')
    with guarded_database(file) as db:
        with pytest.raises(sqlite3.DatabaseError):
            db.set_authorizer(None)
        with pytest.raises(sqlite3.DatabaseError):
            db.execute('drop table records')
        db.execute('insert into records values (2)')
    with pytest.raises(sqlite3.DatabaseError, match='SCHEMA_DRIFT'):
        with guarded_database(file) as db:
            sqlite3.Connection.set_authorizer(db, None)
            db.execute('create table unexpected(id)')


@pytest.mark.parametrize('code,phase', [(None,'T_ACC_RETRY'), (0,'T_ACC_PASSED'), (1,'T_ACC_FAILED'),
    (2,'T_ACC_INPUT_ERROR'), (3,'T_ACC_INTERNAL_ERROR'), (4,'RECOVERY_REQUIRED')])
def test_R18_R19_R20_R45_R46_recovery(tmp_path, code, phase):
    import coordinator as c
    path = tmp_path / 'report.json'
    with c.transaction(tmp_path) as state:
        state.update(attempt_id='attempt-01', report_path=str(path), recovery_state='T_ACC_RUNNING')
    if code is not None:
        data = passed() if not code else dict(attempt_id='attempt-01', exit_code=code,
            status='failed' if code == 1 else 'error', failures=[{'code':'x'}])
        path.write_text(json.dumps(data))
    result = c.recover_project_state(tmp_path)
    assert result['recovery_state'] == phase
    assert result['protocol_version'] == 2 and result['recovery_owner'] == 'v2_coordinator'
    if code == 1:
        with c.transaction(tmp_path) as state:
            state['recovery_state'] = 'T_ACC_RUNNING'
        assert c.recover_project_state(tmp_path)['repair_rounds'] == 1
    with c.writer_lock(tmp_path), pytest.raises(RuntimeError, match='WRITER_BUSY'):
        c.recover_project_state(tmp_path)


@pytest.mark.parametrize('origin', ['t_acc_failed','final_review_issues'])
@pytest.mark.parametrize('mask', range(4))
def test_R24_R27_R30_R32_R33_repair(tmp_path, monkeypatch, origin, mask):
    import coordinator as c
    import delivery_files as files
    import repair_commit as repair
    from tests.test_engine_v2_phase05_1a import delivery
    root = delivery(tmp_path)
    control = tmp_path / 'control'
    if origin == 'final_review_issues':
        pin = files.prepare_verification_transition(root, control, verified_at='now')
        files.recover_verification_transition(root, pin)
    work = repair.begin_repair(root, control, origin, exit_code=int(origin == 't_acc_failed'),
                               allowed=['main.py'], inventory_dir=control)
    (work / 'main.py').write_text('print(42)')
    assert (root / 'main.py').read_bytes() == b'pass'
    with monkeypatch.context() as patch:
        def crash(*args):
            raise InterruptedError()
        patch.setattr(repair, 'finish_repair', crash)
        with pytest.raises(InterruptedError):
            repair.commit_repair(root, control, work)
    prepared = json.loads(Path(c.load_state(control)['repair_path']).read_bytes())
    for i, name in enumerate(files._METADATA):
        if mask & (1 << i):
            (root / name).write_bytes(files._encoded(prepared['target_metadata_payloads'][name]))
    result = c.recover_project_state(control, root)
    assert result['recovery_state'] == 'RETEST_REQUIRED', result
    assert (root / 'main.py').read_text() == 'print(42)'
    assert json.loads((root/'app_manifest.json').read_bytes())['stage'] == 'draft'
    assert c.sha(result['inventory_path']) == result['inventory_hash']


def test_R37_R38_activation_and_restore(tmp_path):
    import coordinator as c
    db = tmp_path / 'live.db'
    control = tmp_path / 'control'
    report = tmp_path / 'report.json'
    report.write_text(json.dumps(passed()))
    with sqlite3.connect(db) as conn:
        conn.execute('pragma journal_mode=wal')
        conn.execute('create table keep(id)')
    conn.close()
    with c.transaction(control) as state:
        state.update(pending_generation='new', active_generation='old', last_delivered_generation='old',
                     report_path=str(report), recovery_state='T_ACC_PASSED')
    events = []
    def migrate(connection):
        events.append('migrate')
        connection.execute('create table added(id)')
    def resume():
        assert c.activated(c.load_state(control))
        events.append('resume')
    hooks = dict(database=db, migrate=migrate, verify=lambda con: True, resume=resume,
                 quiesce=lambda: dict(write_resumed=False))
    gate = dict(can_confirm=True, technical_verified=True, evidence_hash=c.sha(report))
    with pytest.raises(ValueError):
        c.activate(control, dict(gate, can_confirm=False), **hooks)
    assert not events
    c.activate(control, gate, **hooks)
    assert events == ['migrate','resume']
    state = c.load_state(control)
    assert c.activated(state)
    record = state['db']
    with pytest.raises(ValueError):
        c.restore_database(record)
    record['quiesce_proof']['write_resumed'] = False
    with pytest.raises(ValueError):
        c.restore_database(dict(record, backup_sha256='0'*64))
    c.restore_database(record)
    with sqlite3.connect(db) as conn:
        assert conn.execute("select name from sqlite_master where type='table'").fetchall() == [('keep',)]
    conn.close()


def test_R42_R43_process_and_replace(tmp_path, monkeypatch):
    import subprocess
    import win_process as win
    import time
    script = "import time,pathlib; time.sleep(1); pathlib.Path('orphan').touch()"
    parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{script!r}]); time.sleep(20)"
    with pytest.raises(subprocess.TimeoutExpired):
        win.run_managed_tree([sys.executable, '-c', parent], cwd=tmp_path, timeout=.5)
    time.sleep(1.2)
    assert not (tmp_path/'orphan').exists()
    calls = []
    def replace(a,b):
        calls.append((a,b))
        if len(calls) < 5:
            raise PermissionError()
    monkeypatch.setattr(win.os, 'replace', replace)
    win.replace_with_retry('a','b')
    assert len(calls) == 5


def test_policy_migration_approved(tmp_path):
    from tests.test_run_t_acc import build_sample_project, freeze
    root, spec = build_sample_project(tmp_path)
    parent = freeze(root, spec, tmp_path / 'baseline-v1.json')
    source = json.loads(parent.read_bytes())['policy_ref']
    policy = ROOT / 'docs/policies/testing_policy.v3.json'
    compiler.require_valid(json.loads(policy.read_bytes()), 'testing-policy.schema.json', 'v3')
    auth = dict(approved_by='human:成员6', reason='browser coverage', parent_hash=baseline.sha256_file(parent),
                from_hash=source['hash'], to_hash=baseline.sha256_file(policy))
    options = dict(spec_path=spec, policy_path=policy, policy_migration_authorization=auth)
    candidate = baseline.baseline_candidate(root, parent, **options)
    child = baseline.upgrade_baseline(root, parent_baseline_path=parent, expected_candidate=candidate,
        approved_by=auth['approved_by'], reason=auth['reason'], **options)
    assert child['policy_migration_hash'] == candidate['policy_migration_hash']
    assert child['policy_ref']['version'] == 3
