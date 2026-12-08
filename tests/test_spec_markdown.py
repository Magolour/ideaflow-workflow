"""Markdown 导入仍需经过正文、规格审查及计划生成校验。"""
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'modules/orchestrator/python'))
sys.path.insert(0, str(ROOT / 'modules/requirements'))
from entry import parse_start, validate_imported_spec
from ideaflow.spec_doc import portable_markdown
from ideaflow.render_html import render_markdown
from spec_gate import SpecGateError
from spec_markdown import spec_from_markdown
from test_api_gaps import running_server, post_json, get_json


class MarkdownSpecTest(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads((ROOT / 'contracts/examples/spec.normal.json').read_text(encoding='utf-8'))
        self.document = '# 已审定的项目规格\n\n原始需求与验收条款。\n'
        self.markdown = portable_markdown(self.document, self.spec)

    def test_roundtrip_preserves_spec_and_numbers(self):
        self.assertEqual(spec_from_markdown(self.markdown), self.spec)
        self.assertEqual(validate_imported_spec({'spec_markdown': self.markdown}), self.spec)
        self.assertEqual(spec_from_markdown('\ufeff' + self.markdown.replace('\n', '\r\n')), self.spec)
        self.assertNotIn('ideaflow-spec', render_markdown(self.markdown))

    def test_body_edits_and_missing_payload_are_rejected(self):
        for text in (self.document, self.markdown.replace('原始需求', '修改后的需求'),
                     self.markdown + self.markdown, self.markdown + '新增规则'):
            with self.subTest(text=text[:30]), self.assertRaises(ValueError):
                validate_imported_spec({'spec_markdown': text})

    def test_review_gate_cannot_be_bypassed_by_markdown(self):
        stale = deepcopy(self.spec)
        stale['modules'][0]['name'] = '未经审查的修改'
        with self.assertRaises(SpecGateError):
            validate_imported_spec({'spec_markdown': portable_markdown(self.document, stale)})
        draft = deepcopy(self.spec)
        draft.pop('review')
        with self.assertRaises(SpecGateError):
            validate_imported_spec({'spec_markdown': portable_markdown(self.document, draft)})

    def test_markdown_and_json_produce_same_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            direct = parse_start(self.spec, Path(folder), 'v1')
            imported = parse_start({'spec_markdown': self.markdown}, Path(folder), 'v1')
        self.assertEqual(direct.tasks, imported.tasks)
        self.assertEqual(imported.plan['spec_ref']['hash'], self.spec['hash'])

    def test_preflight_is_readonly_then_start_builds_plan(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            with running_server(Path(folder)) as (base, _):
                checked = post_json(base + '/api/validate-spec', {'spec_markdown': self.markdown})
                self.assertTrue(checked['valid'])
                self.assertEqual(get_json(base + '/api/progress')['status'], 'created')
                self.assertFalse((Path(folder) / 'plan.json').exists())
                result = post_json(base + '/api/start', {'spec_markdown': self.markdown})
                self.assertTrue(result['accepted'])
                plan = json.loads((Path(folder) / 'plan.json').read_text(encoding='utf-8'))
                self.assertTrue(plan['tasks'])
                self.assertEqual(plan['spec_ref']['hash'], self.spec['hash'])

    def test_failed_preflight_leaves_instance_untouched(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            with running_server(Path(folder)) as (base, _):
                with self.assertRaises(HTTPError) as error:
                    post_json(base + '/api/validate-spec', {'spec_markdown': self.document})
                self.assertEqual(error.exception.code, 400)
                self.assertEqual(get_json(base + '/api/progress')['status'], 'created')
