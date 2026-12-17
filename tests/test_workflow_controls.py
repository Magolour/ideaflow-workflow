"""Execution identity, ownership and version gates through the existing runtime."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'modules/orchestrator/python'))
import agent
import execution_contract as execution
import file_scope
import spec_gate
from change_control import classify
from jsonschema import Draft202012Validator
from tests.test_api_gaps import get_json, post_json, running_server, approve_plan, wait_for_progress


def task(tid, paths, deps=()):
    return {'task_id': tid, 'name': tid, 'kind': 'code', 'write_paths': paths,
            'suggested_role': 'ai', 'priority': 'medium', 'deliverable': paths[0],
            'depends_on': list(deps), 'requirement_refs': ['R-' + tid], 'acceptance_items': []}


class WorkflowControlsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'app'
        self.root.mkdir()
        self.a = agent.RealtimeAgent(self.root, mock=True, upload_path=self.root / 'uploaded.json')
        self.a.auto_deps = False

    def start(self, tasks):
        self.a.start({'tasks': tasks}, b'{}')
        self.a.process({'type': 'human_op', 'action': 'approve'})

    def test_scope_ownership_is_enforced_by_dispatch_and_released_on_completion(self):
        self.start([task('T1', ['src/**']), task('T2', ['src/parser.py']), task('T3', ['tests/**'])])
        self.assertEqual([self.a.tasks[t]['status'] for t in ('T1', 'T2', 'T3')],
                         ['running', 'pending', 'running'])
        self.a.process({'type': 'ai_report', 'task_id': 'T1', 'result': 'done'})
        self.assertEqual(self.a.tasks['T2']['status'], 'running')
        self.assertFalse(file_scope.allows('src', ['src/parser.py']))
        self.assertFalse(file_scope.allows('../outside', ['**']))
        for path in ('src/CON.txt', 'src/abc. ', '.git/config', 'src/../outside'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                file_scope.normalize(path)

    def test_retry_rejects_old_receipt_and_does_not_repeat_settlement(self):
        self.start([task('T1', ['src/a.py'])])
        first = self.a.tasks['T1']['execution']['dispatch_id']
        self.a.process({'type': 'ai_report', 'task_id': 'T1', 'result': 'failed', 'dispatch_id': first})
        current = self.a.tasks['T1']['execution']['dispatch_id']
        self.assertNotEqual(first, current)
        with self.assertRaisesRegex(ValueError, 'STALE_DISPATCH'):
            self.a.process({'type': 'ai_report', 'task_id': 'T1', 'result': 'done', 'dispatch_id': first})
        self.a.process({'type': 'ai_report', 'task_id': 'T1', 'result': 'done', 'dispatch_id': current})
        seq = self.a.seq
        self.a.process({'type': 'ai_report', 'task_id': 'T1', 'result': 'done', 'dispatch_id': current})
        self.assertEqual(self.a.seq, seq)
        rows = [json.loads(p.read_text(encoding='utf-8')) for p in (self.root / 'attempts').glob('*.json')]
        self.assertEqual({r['dispatch_id'] for r in rows}, {first, current})
        schema = json.loads((ROOT / 'contracts/v2/execution.schema.json').read_text(encoding='utf-8'))
        validator = Draft202012Validator({'$ref': '#/$defs/attempt', '$defs': schema['$defs']})
        for row in rows:
            validator.validate(row)
        self.a.mock = False
        self.a.spec = {'status': 'confirmed'}
        with self.assertRaisesRegex(ValueError, 'DISPATCH_REQUIRED'):
            self.a.enqueue({'type': 'ai_report', 'task_id': 'T1', 'result': 'done'})

    def terminal(self):
        self.a.started = True
        self.a.tasks = {t['task_id']: {**t, 'status': 'done', 'attempts': 0}
                        for t in (task('T1', ['src/a.py']), task('T2', ['src/b.py'], ['T1']),
                                  task('T3', ['src/c.py']))}
        self.a.order = ['T1', 'T2', 'T3']
        self.a.edges = agent.planned_edges(list(self.a.tasks.values()))
        self.a.status = 'completed'
        (self.root / 'main.py').write_text("print('first')\n", encoding='utf-8')

    def test_preview_is_read_only_and_confirmation_rejects_changed_baseline(self):
        self.terminal()
        before = execution.workspace_files(self.root)
        preview = self.a.preview_change({'task_ids': ['T1'], 'summary': '修复边界'})
        self.assertEqual(preview['impacted_task_ids'], ['T1', 'T2'])
        self.assertEqual(preview['retained_task_ids'], ['T3'])
        self.assertEqual(execution.workspace_files(self.root), before)
        (self.root / 'main.py').write_text("print('new')\n", encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'CHANGE_VERSION_STALE'):
            self.a.confirm_change({'change_id': preview['change_id'], 'expected_baseline': preview['baseline_hash']})
        self.assertTrue(all(t['status'] == 'done' for t in self.a.tasks.values()))
        fresh = self.a.preview_change({'task_ids': ['T1'], 'signals': {'local_fix': True}})
        self.a.confirm_change({'change_id': fresh['change_id'], 'expected_baseline': fresh['baseline_hash']})
        self.assertEqual(self.a.tasks['T1']['status'], 'running')
        self.assertEqual(self.a.tasks['T2']['status'], 'pending')
        self.assertEqual(self.a.tasks['T3']['status'], 'done')
        self.assertFalse(self.a.tasks['T1']['evidence_current'])

    def prepare_gate(self):
        self.terminal()
        self.a.mock = False
        self.a.spec = {'status': 'confirmed', 'version': 1}
        report = Path(self.temp.name) / 'acceptance_report.json'
        report.write_text(json.dumps({'status': 'passed'}), encoding='utf-8')
        self.a.delivery_checks = {'t_acc': {'status': 'passed', 'exit_code': 0, 'report_path': str(report)}}
        self.a._verification_pin = {'workspace_hash': execution.digest(execution.workspace_files(self.root)),
                                    'report_hash': hashlib.sha256(report.read_bytes()).hexdigest()}
        self.a.delivery = {'delivery_id': 'DLV-0001', 'status': 'draft', 'items': []}
        return report

    def test_current_evidence_is_required_for_server_side_signoff(self):
        report = self.prepare_gate()
        pin = self.a._verification_pin['report_hash']
        self.assertTrue(self.a.delivery_gate()['can_confirm'])
        with self.assertRaisesRegex(ValueError, 'DELIVERY_VERSION_STALE'):
            self.a._decide_delivery('approve', '', 'tester', expected_evidence='0' * 64)
        (self.root / 'main.py').write_text("print('changed after gate')", encoding='utf-8')
        self.assertFalse(self.a.delivery_gate()['can_confirm'])
        with self.assertRaisesRegex(ValueError, 'DELIVERY_BLOCKED'):
            self.a._decide_delivery('approve', '', 'tester', expected_evidence=pin)
        self.assertEqual(self.a.delivery['status'], 'draft')
        self.assertEqual(json.loads(report.read_text())['status'], 'passed')

    def test_report_tampering_and_frozen_input_changes_are_detected(self):
        report = self.prepare_gate()
        report.write_text(json.dumps({'status': 'failed'}), encoding='utf-8')
        self.assertFalse(self.a.delivery_gate()['can_confirm'])
        self.a.spec = None
        self.a.plan = {'tasks': [task('T1', ['src/a.py'])]}
        self.a._freeze_inputs()
        self.a.plan['tasks'][0]['acceptance_items'] = ['a changed requirement']
        with self.assertRaisesRegex(ValueError, 'INPUT_VERSION_STALE'):
            self.a._check_inputs()

    def test_export_contains_derived_documents_without_changing_source_or_exporting_secrets(self):
        self.terminal()
        (self.root / '.env.production').write_text('SECRET=hidden')
        before = execution.workspace_files(self.root)
        _, data = self.a.export_workspace_zip()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            self.assertEqual(len(names), len(set(names)))
            self.assertNotIn('.env.production', names)
            self.assertTrue(any(name.endswith('/evidence.md') for name in names))
            self.assertIn('main.py', names)
        self.assertEqual(before, execution.workspace_files(self.root))

    def test_change_tiers_do_not_skip_confirmation_and_verification(self):
        self.assertEqual(classify({'local_fix': True})['tier'], 'T0')
        changed = classify({'local_fix': True, 'public_api': True})
        self.assertEqual(changed['tier'], 'T2')
        self.assertIn('confirm', changed['stages'])
        self.assertIn('verify', changed['stages'])

    def test_spec_revision_preview_keeps_files_and_confirm_publishes_next_plan(self):
        spec = json.loads((ROOT / 'cases/specs/wordcount.spec.json').read_text(encoding='utf-8'))
        self.a.start(spec, b'{}')
        self.a.process({'type': 'human_op', 'action': 'approve', 'operator': 'tester'})
        for task in self.a.tasks.values():
            task['status'] = 'done'
            task['attempts'] = 0
        revised = json.loads(json.dumps(spec))
        revised['version'] = spec['version'] + 1
        revised['modules'][0]['name'] = revised['modules'][0]['name'] + '（修订）'
        revised['hash'] = spec_gate.spec_body_hash(revised)
        ref = {k: revised[k] for k in ('spec_id', 'version', 'hash')}
        snapshot = revised['snapshot_ref']
        audit = dict(revised['review']['audit'])
        audit.update(spec_ref=ref, snapshot_ref=snapshot)
        audit['hash'] = spec_gate._digest({'spec_ref': ref, 'issues': audit['issues'],
                                           'checks': audit['checks']})
        revised['review'] = {**revised['review'], 'spec_ref': ref,
                             'snapshot_ref': snapshot, 'audit': audit}
        preview = self.a.preview_change({'summary': '调整分词模块说明', 'spec': revised})
        self.assertEqual(preview['added_modules'], [])
        self.assertIn('proposed_spec', preview)
        self.assertEqual(json.loads((self.root / 'spec.json').read_text(encoding='utf-8'))['version'],
                         spec['version'])
        self.a.confirm_change({'change_id': preview['change_id'],
                               'expected_baseline': preview['baseline_hash']})
        self.assertEqual(self.a.spec['version'], revised['version'])
        self.assertEqual(self.a.waiting_on['gate_type'], 'plan_approval')
        self.assertEqual(self.a.plan['version'], 2)
        self.assertTrue((self.root / 'spec.v2.json').is_file())

    def test_http_preview_confirm_and_manual_acknowledgement_use_real_handlers(self):
        with running_server(self.root) as (url, runtime):
            runtime.auto_deps = False
            entry = task('T1', ['result.txt'])
            entry['acceptance_items'] = ['cmd: python -c "print(42)"']
            post_json(url + '/api/start', {'tasks': [entry]})
            approve_plan(url)
            first = wait_for_progress(url, lambda p: p['status'] == 'delivery_pending')
            preview = post_json(url + '/api/change/preview', {'task_ids': ['T1'], 'summary': '重新检查'})
            response = post_json(url + '/api/change/confirm', {
                'change_id': preview['change_id'], 'expected_baseline': preview['baseline_hash']})
            current = response['progress']
            self.assertNotEqual(first['tasks'][0]['execution']['dispatch_id'],
                                current['tasks'][0]['execution']['dispatch_id'])
            self.assertFalse(current['delivery_gate']['technical_verified'])
            signed = post_json(url + '/api/delivery/confirm', {
                'delivery_id': current['delivery']['delivery_id'], 'action': 'approve'})
            self.assertEqual(signed['progress']['status'], 'completed')
            self.assertIn('baseline_hash', get_json(url + '/api/project'))


if __name__ == '__main__':
    unittest.main()
