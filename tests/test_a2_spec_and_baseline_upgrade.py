import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'modules/orchestrator/python'))

import agent
import agentic_executor
import change_control
import spec_gate
from project_manager import ProjectManager
from tests.test_run_t_acc import build_sample_project, freeze


def reviewed(spec):
    spec['hash'] = spec_gate.spec_body_hash(spec)
    ref = {key: spec[key] for key in ('spec_id', 'version', 'hash')}
    audit = spec['review']['audit']
    audit.update(spec_ref=ref, snapshot_ref=spec['snapshot_ref'])
    audit['hash'] = spec_gate._digest({key: audit[key] for key in ('spec_ref', 'issues', 'checks')})
    spec['review'].update(spec_ref=ref, snapshot_ref=spec['snapshot_ref'])
    spec_gate.validate_spec_review(spec)
    return spec


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.old = json.loads((ROOT / 'cases/specs/wordcount.spec.json').read_bytes())
        self.new = copy.deepcopy(self.old)
        self.new['version'] += 1

    def rejected(self, spec):
        reviewed(spec)
        with self.assertRaises(spec_gate.SpecGateError) as caught:
            spec_gate.validate_spec_upgrade_continuity(self.old, spec)
        self.assertEqual((caught.exception.code, caught.exception.status), ('SPEC_APPROVAL_REQUIRED', 422))

    def test_r08_same_id(self):
        self.old['acceptance'][0]['expected'] = 42
        self.new['acceptance'][0]['expected'] = 0
        self.rejected(self.new)
        self.new.update(amended_acceptance_ids=[self.new['acceptance'][0]['id']],
                        amendment_approval={'approved_by': 'upstream', 'approved': True})
        self.rejected(self.new)
        diff = spec_gate.validate_spec_upgrade_continuity(self.old, self.new, allow_approved_amendment=True)
        self.assertEqual(diff['amended_acceptance_ids'], self.new['amended_acceptance_ids'])

    def test_r09_source_and_snapshot(self):
        for section, field in [('modules', 'requirement_ids'), ('acceptance', 'source_req')]:
            candidate = copy.deepcopy(self.new)
            candidate[section][0][field] = ['R-999']
            self.rejected(candidate)
        self.new['snapshot_ref']['hash'] = 'a' * 64
        self.rejected(self.new)

    def test_r10_real_edges(self):
        tasks = [dict(task_id=key, module_id=key, name=key) for key in 'ABC']
        diff = change_control.diff_task_graphs(tasks, [{'from': 'A', 'to': 'B'}], tasks,
                                               [{'from': 'B', 'to': 'C'}], changed_modules=['A'])
        self.assertEqual(diff['reopened'], list('ABC'))

    def test_r10_insert_module(self):
        runtime = agent.RealtimeAgent(self.root, mock=True, upload_path=self.root / 'upload.json')
        self.addCleanup(runtime.close)
        runtime.auto_deps = False
        runtime.start(self.old, b'{}')
        runtime.process({'type': 'human_op', 'action': 'approve'})
        for task in runtime.tasks.values():
            task['status'] = 'done'
        extra = dict(self.old['modules'][0], id='M-99', name='extra', deliverable='extra.py',
                     write_paths=['extra.py'], interfaces=['extra()'])
        self.new['modules'].insert(0, extra)
        preview = runtime.preview_change({'spec': reviewed(self.new)})
        self.assertEqual(preview['renumbered']['T2'], 'T3')
        self.assertIn('T3', preview['retained'])
        runtime.confirm_change(dict(change_id=preview['change_id'], expected_baseline=preview['baseline_hash']))
        self.assertEqual(runtime.tasks['T3']['status'], 'done')
        self.assertEqual(runtime.tasks['T1']['status'], 'pending')
        self.assertEqual(runtime.waiting_on['gate_type'], 'plan_approval')
        self.assertEqual(runtime.plan_review, json.loads((self.root / 'plan_review.json').read_bytes()))
        runtime.process({'type': 'human_op', 'action': 'approve'})
        self.assertEqual(runtime.plan['status'], 'approved')
        self.assertEqual(runtime.tasks['T3']['status'], 'done')

    def test_r11_health_is_not_wiring(self):
        from tests.test_agentic_executor import SERVER

        entry = self.root / 'main.py'
        entry.write_text(SERVER, encoding='utf-8')
        (self.root / 'extra.py').write_text("route = '/api/extra'", encoding='utf-8')
        spec = {'modules': [{'id': 'M-99', 'interfaces': ['GET /api/extra']}]}
        build = {'scaffold': {'assembly': {'entry_file': 'main.py'},
                              'modules': [{'module_id': 'MOD-M-99', 'file_path': 'extra.py'}]},
                 'profile': {'capability': 'web_service', 'web': {'health_path': '/api/health'}},
                 'upgrade_from': {'modules': []}}
        verify = agentic_executor.verify_agentic_delivery
        self.assertEqual(agentic_executor._probe(self.root, 'main.py', 5)['responses']['/api/health'], 200)
        self.assertEqual(verify(self.root, spec, build)['status'], 'failed')
        entry.write_text('import extra\n' + SERVER, encoding='utf-8')
        self.assertEqual(verify(self.root, spec, build)['status'], 'failed')
        entry.write_text('import extra\n' + SERVER.replace("'/',", "extra.route, '/',"), encoding='utf-8')
        result = verify(self.root, spec, build)
        self.assertEqual(result['status'], 'passed', result)
        self.assertEqual(result['checks'][-1]['responses']['/api/extra'], 200)

    def test_r12_cli_upgrade(self):
        workspace, spec = build_sample_project(self.root)
        parent = freeze(workspace, spec, self.root / 'baseline-v1.json')
        original = parent.read_bytes()
        target = self.root / 'baseline-v2.json'
        source = workspace / 'tests/test_calc.py'
        source.write_bytes(source.read_bytes().replace(b'add(2, 3)', b'add(3, 2)'))
        command = [sys.executable, str(ROOT / 'scripts/freeze_baseline.py'), '--workspace', str(workspace),
                   '--spec', str(spec), '--parent-baseline', str(parent), '--approved-by', 'reviewer']
        rejected = subprocess.run(command, capture_output=True)
        self.assertIn(b'BASELINE_APPROVAL_REQUIRED', rejected.stderr + rejected.stdout)
        self.assertFalse(target.exists())
        command.extend(['--reason', 'commutativity'])
        subprocess.run(command, capture_output=True, check=True)
        frozen = target.read_bytes()
        self.assertEqual(json.loads(frozen)['diff_summary']['modified'], ['tests/test_calc.py'])
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertEqual(target.read_bytes(), frozen)
        self.assertEqual(parent.read_bytes(), original)

    def test_r12_approval_http_and_verification(self):
        import shutil

        manager = ProjectManager(self.root / 'projects', mock=True)
        self.addCleanup(manager.close)
        manager.create('A2')
        runtime = manager.agent
        runtime.start({'tasks': [{'task_id': 'T1', 'name': 'calc', 'write_paths': ['calc.py']}]}, b'{}')
        runtime.process({'type': 'human_op', 'action': 'approve'})
        workspace, spec = build_sample_project(self.root)
        parent = freeze(workspace, spec, self.root / 'baseline-v1.json')
        shutil.copytree(workspace, runtime.out_dir, dirs_exist_ok=True)
        current = json.loads(spec.read_bytes())
        runtime._upgrade = dict(parent=str(parent), parent_hash=hashlib.sha256(parent.read_bytes()).hexdigest(),
                                old_spec=current)
        runtime.spec = dict(current, version=2)
        (runtime.out_dir / 'spec.json').write_text(json.dumps(runtime.spec), encoding='utf-8')
        runtime._freeze_inputs()
        runtime.tasks['T1']['status'] = 'done'
        extra = runtime.out_dir / 'tests/test_extra.py'
        extra.write_text('import unittest\nfrom calc.core import add\nclass Extra(unittest.TestCase):\n'
                         '    def test_negative(self):\n        self.assertEqual(add(-4, 2), -2)\n', encoding='utf-8')
        runtime._maybe_complete()
        pending = runtime.snapshot()['baseline_approval']
        self.assertEqual(pending['http_status'], 422)
        self.assertEqual(pending['diff_summary']['added'], ['tests/test_extra.py'])
        server = agent.AgentServer(('127.0.0.1', 0), agent.AgentHandler)
        server.manager = manager
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        headers = {'X-IdeaFlow-Project': manager.active_project_id,
                   'X-IdeaFlow-Epoch': str(manager.active_epoch)}

        def post(data, context, path=None):
            client = HTTPConnection(*server.server_address, timeout=60)
            try:
                client.request('POST', path or f'/api/iterations/{runtime.iteration_id}/approve-baseline',
                               json.dumps(data), {'Content-Type': 'application/json', **context})
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        from unittest.mock import patch
        import os
        token = os.urandom(24).hex()
        self.enterContext(patch.dict(os.environ, IDEAFLOW_APPROVER_TOKEN=token))
        approved = dict(approved_by='human:成员6', reason='增加覆盖', candidate_hash=pending['candidate_hash'])
        status, body = post({}, headers, '/api/delivery/check')
        self.assertEqual((status, body['error']), (422, 'BASELINE_APPROVAL_REQUIRED'))
        self.assertEqual(post(approved, {})[0], 409)
        self.assertEqual(post(approved, headers)[0], 403)
        headers['X-IdeaFlow-Approver-Token'] = token
        self.assertEqual(post(dict(approved, approved_by='human:成员5'), headers)[0], 403)
        status, body = post(dict(approved, reason=' '), headers)
        self.assertEqual((status, body['error']), (422, 'BASELINE_APPROVAL_REQUIRED'))
        target = self.root / 'baseline-v2.json'
        original = extra.read_bytes()
        extra.write_bytes(original + b'\n')
        self.assertEqual(post(approved, headers)[0], 422)
        extra.write_bytes(original)
        self.assertFalse(target.exists())
        status, body = post(approved, headers)
        self.assertEqual(status, 200, body)
        frozen = target.read_bytes()
        self.assertEqual(post(approved, headers)[0], 200)
        self.assertEqual(target.read_bytes(), frozen)
        child = json.loads(target.read_bytes())
        self.assertEqual(child['version'], 2)
        self.assertEqual(child['parent_hash'], hashlib.sha256(parent.read_bytes()).hexdigest())
        self.assertEqual(child['approval_reason'], approved['reason'])
        self.assertEqual(runtime.delivery_checks['t_acc']['baseline']['version'], 2)
        self.assertEqual(runtime.delivery_checks['t_acc']['status'], 'passed')
