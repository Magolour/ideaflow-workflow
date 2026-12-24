"""Greenfield compilation, real worker overlap and merged-product barriers."""
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'modules/orchestrator/python'), str(ROOT / 'modules/requirements')]
import entry
import occ_concurrency as occ
import plan_adapter
import plan_review
import scaffold_contract
import testgen
import workbench_tacc
from ideaflow.spec import Spec


def task(path):
    return dict(task_id=path, owned_paths=[path])


def test_R13_transitive_reads_and_barrier(tmp_path):
    meet = Barrier(3)
    first = set('abc')
    for name in 'abc':
        (tmp_path / name).write_bytes(b'0')

    def worker(t, view):
        name = t['task_id']
        if name in first:
            first.remove(name)
            meet.wait(timeout=5)
        value = b'1' if name == 'a' else view.read({'b': 'a', 'c': 'b'}[name])
        return {name: value}, value

    def verify(stage):
        assert (tmp_path / 'a').read_bytes() == b'0'
        return all((stage / n).read_bytes() == b'1' for n in 'abc')

    results = occ.run_batch(tmp_path, list(map(task, 'cba')), worker, verify, max_parallel=3)
    assert results['c']['conflicts'] == [['b']]
    assert results['b']['conflicts'] == [['a']]
    assert (tmp_path / 'c').read_bytes() == b'1'


@pytest.mark.parametrize('operation', ['add', 'delete', 'type'])
def test_R14_directory_membership(tmp_path, operation):
    sub = tmp_path / 'lib'
    sub.mkdir()
    path = sub / 'module'
    if operation != 'add':
        path.write_bytes(b'')
    view = occ.View(occ._snapshot(tmp_path), task('summary'))
    view.listdir('lib')
    if operation == 'add':
        path.touch()
    else:
        path.unlink()
        if operation == 'type':
            path.mkdir()
    assert view.conflicts(occ._snapshot(tmp_path)) == {'lib'}


@pytest.mark.parametrize('delete', [False, True])
def test_R14_parallel_directory_recheck(tmp_path, delete):
    (tmp_path / 'lib').mkdir()
    if delete:
        (tmp_path / 'lib/item').touch()

    def worker(t, view):
        name = t['task_id']
        data = (str(len(view.listdir('lib'))).encode() if name == 'count'
                else None if delete else b'new')
        return {name: data}, None

    result = occ.run_batch(tmp_path, [task('lib/item'), task('count')], worker, lambda _: True)
    assert result['count']['conflicts'] == [['lib']]
    assert (tmp_path / 'count').read_bytes() == (b'0' if delete else b'1')


def test_no_publish_on_failed_verification_or_stale_base(tmp_path):
    target = tmp_path / 'p'
    target.write_bytes(b'old')

    def worker(t, view):
        return {'p': b'new'}, None

    with pytest.raises(ValueError, match='VERIFICATION_FAILED'):
        occ.run_batch(tmp_path, [task('p')], worker, lambda _: False)
    assert target.read_bytes() == b'old'

    def race(stage):
        target.write_bytes(b'external')
        return True

    with pytest.raises(ValueError, match='WORKSPACE_CHANGED'):
        occ.run_batch(tmp_path, [task('p')], worker, race)
    assert target.read_bytes() == b'external'
    with pytest.raises(ValueError, match='OVERLAP'):
        occ.run_batch(tmp_path, [task('p'), task('P')], worker, lambda _: True)


def greenfield():
    raw = json.loads((ROOT / 'cases/specs/wordcount.spec.json').read_bytes())
    raw.pop('hash')
    raw['layout_mode'] = 'package'
    raw['delivery_contract'] = dict(app_type='cli', delivery='multi_file', entry='main.py',
                                    offline=True, allows_backend=False, allows_network=False,
                                    interaction='cli', launch='command', required_artifacts=['main.py'],
                                    allows_external_dependencies=False, source='user_requirement', references={'requirements': ['R-01']})
    signatures = ['split_words(text: str | int) -> list[str]', 'summarize(text: str | None) -> dict',
                  'format_summary(summary: dict) -> str']
    for m, signature in zip(raw['modules'], signatures):
        m['interfaces'] = [dict(name=signature.split('(')[0], signature=signature,
                                input_contract=signature, output_contract=m['responsibility'],
                                errors=['ValueError' if 'summary:' in signature else 'TypeError'])]
        root = m['write_paths'][0].removesuffix('.py')
        paths = [root + '/__init__.py', root + '/core.py']
        m.update(scope_kind='package', package_root=root, owned_paths=paths, write_paths=paths)
    raw['modules'].reverse()
    return Spec.from_json(raw).to_json()


def test_greenfield_plan_to_parallel_codegen(tmp_path):
    spec = greenfield()
    assert Spec.from_json(spec).to_json() == spec
    scaffold_contract.require_valid(spec, 'spec.schema.json', 'spec')
    plan = plan_adapter.plan_from_spec_llm(spec, provider=lambda *_: pytest.fail('frozen layout'))
    scaffold_contract.require_valid(plan, 'plan.schema.json', 'plan')
    review = plan_review.review_plan(spec, plan)
    assert not review['counts']['blocking'], review
    tasks = [t for t in entry.normalize_tasks(plan)[0] if t['kind'] == 'code']
    assert len(tasks) == 3 and tasks[1]['depends_on'] == [tasks[2]['task_id']]
    assert all(t['write_paths'] == t['owned_paths'] and len(t['write_paths']) == 2
               and t['estimate_days'] == 0.5 for t in tasks)
    scaffold = scaffold_contract.build_scaffold_contract(spec)
    profile = json.loads((ROOT / 'cases/specs/wordcount.app.json').read_bytes())
    scaffold_contract.write_stage1(tmp_path, spec, profile=profile, created_at=scaffold['created_at'])
    tests = testgen.plan_unit_tests(spec, scaffold, profile)
    build = dict(scaffold=scaffold, profile=profile, plan=tests, done=[],
                 cases=testgen.build_case_mapping_document(testgen.case_mapping_entries(
                     spec, scaffold, tests, external_cases=profile['external_cases'])))
    meet = Barrier(2)

    def provider(system, user, request_id):
        module = json.loads(user)['module']
        if not module['allowed_imports']:
            meet.wait(timeout=5)
        name = Path(module['package_root']).name
        source = (ROOT / f'cases/specs/replies/wordcount/{name}.py').read_text(encoding='utf8')
        export = module['exports'][0]['name']
        source = '\n'.join('def ' + module['exports'][0]['signature'] + ':'
                           if line.startswith('def ' + export + '(') else line
                           for line in source.splitlines())
        return {'files': {module['file_path']: f'from .core import {export}\n',
                          module['package_root'] + '/core.py': source}}

    ready = [t for t in tasks if not t['depends_on']]
    import agent
    app = agent.RealtimeAgent(tmp_path, provider=provider, backend='api', upload_path=tmp_path / 'upload')
    app.spec, app.plan, app._build = spec, plan, build
    app.tasks = {t['task_id']: t for t in ready}
    for t in ready:
        t.update(status='running', attempts=0)
        app._begin_attempt(t)
        assert app._package_ready(t)
    with app.lock:
        app._run_packages()
    for t in ready:
        assert t['status'] == 'done', t['_latest_evidence']
        assert set(t['_latest_evidence']['occ']['write_set']) == set(t['owned_paths'])
    app.close()
    assert len(build['done']) == 2
    last = workbench_tacc.generate_packages(tmp_path, spec, build, [tasks[1]], provider, 2, lambda: None)
    assert set(last[tasks[1]['task_id']]['read_set']) == set(tasks[2]['owned_paths'])
    assert (tmp_path / 'app_manifest.json').is_file()
    result = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests'],
                            cwd=tmp_path, capture_output=True, timeout=20)
    assert result.returncode == 0 and b'Ran 0 tests' not in result.stderr, result.stderr
    assert all((tmp_path / p).is_file() for t in ready for p in t['owned_paths'])



def test_asset_bundle_and_negative_scope():
    spec = greenfield()
    spec['app_type'] = 'web'
    spec['delivery_contract'].update(app_type='web', interaction='web', launch='http',
                                     allows_backend=True, offline=False, delivery='service')
    module = spec['modules'][0]
    paths = ['static/ui/screen.css', 'static/ui/client.js']
    module.update(scope_kind='asset_bundle', package_root='static/ui', owned_paths=paths,
                  write_paths=paths, interfaces=[])
    plan = plan_adapter.plan_from_spec(spec)
    scaffold_contract.require_valid(plan, 'plan.schema.json', 'plan')
    assert plan['tasks'][0]['scope_kind'] == 'asset_bundle'
    assert set(plan['tasks'][0]['owned_paths']) == set(paths)
    module['owned_paths'] = ['static/outside.js']
    with pytest.raises(scaffold_contract.ScaffoldError, match='INVALID_SCOPE'):
        plan_adapter.plan_from_spec(spec)


def test_v2_pin_rejects_truncated_legacy_body(tmp_path):
    import execution_contract as execution
    import hashlib
    path = tmp_path / 'acceptance_report.json'
    path.write_text(json.dumps({'status': 'passed'}), encoding='utf8')
    pin = dict(report_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
               workspace_hash=execution.digest(execution.workspace_files(tmp_path)),
               verification_inputs={})
    gate = dict(t_acc=dict(status='passed', exit_code=0, report_path=str(path)))
    result = execution.gate_status(tmp_path, gate, pin)
    assert not result['can_confirm'] and 'REPORT_STATUS_CONFLICT' in result['reasons']


def test_cycle_never_publishes(tmp_path):
    def worker(t, view):
        name = t['task_id']
        other = view.read('a' if name == 'b' else 'b')
        return {name: b'1' if other != b'1' else b'0'}, None

    with pytest.raises(ValueError, match='UNSTABLE_READS'):
        occ.run_batch(tmp_path, [task('a'), task('b')], worker, lambda _: True)
    assert not list(tmp_path.iterdir())
