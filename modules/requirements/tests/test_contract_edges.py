import builtins
import keyword
import tempfile
import unittest
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.constraints import introduces_subject
from ideaflow.contracts import ContractError
from ideaflow.spec import _interfaces
from ideaflow.specflow import run


class ContractEdges(unittest.TestCase):
    def test_explicit_disable_is_distinct_from_using_a_prohibited_feature(self):
        self.assertFalse(introduces_subject("eval", "用白名单解析算式，禁用 eval/exec。"))
        self.assertTrue(introduces_subject("eval", "用白名单解析算式，但错误时使用 eval。"))

    def test_reserved_names_are_not_exports(self):
        for name in [*dir(builtins), *keyword.kwlist, '__hidden', 'hidden__']:
            with self.subTest(name=name):
                row = _interfaces('表达式输入 ' + name + "('os')", 7, legacy=False)[0]
                self.assertEqual(row['name'], 'handle07')
                self.assertIn('str', row['input'])
                self.assertIn('str', row['output'])

    def test_exclusion_scope(self):
        for text in ['仅依赖 Python 标准库并启动脚本；例如在无第三方依赖环境中启动计算器', '不依赖第三方库', '仅限标准库，不使用第三方依赖']:
            self.assertFalse(introduces_subject('第三方依赖', text))
        self.assertTrue(introduces_subject('第三方依赖', '无第三方依赖，但引入第三方库'))
        subject = '跨运行历史记录或持久化最近结果'
        self.assertFalse(introduces_subject(subject, '实现最近结果引用，退出后结果清除'))
        self.assertFalse(introduces_subject(subject, '不持久化最近结果'))
        for text in ['跨会话持久化最近结果', '保存跨运行历史记录', '退出后清除，仍持久化最近结果']:
            self.assertTrue(introduces_subject(subject, text))

    def test_retry_preserves_signed_prd_across_seconds(self):
        with tempfile.TemporaryDirectory() as folder:
            def execute(stamp, target=None, signer='测试'):
                with patch('ideaflow.snapshot.now_iso', return_value=stamp):
                    return run('做一个校园二手书交易小程序', out_dir=folder, target_dir=target,
                               agent=MockAgent(), confirm=signer)
            first = execute('2026-12-15T23:59:59+08:00')
            path = first.out_dir / 'prd.v1.md'
            signed = path.read_bytes()
            second = execute('2026-12-16T00:00:01+08:00', first.out_dir)
            self.assertEqual(first.snapshot.confirmed_at, second.snapshot.confirmed_at)
            with self.assertRaisesRegex(ContractError, '签核'):
                execute('2026-12-16T00:00:02+08:00', first.out_dir, '其他人')
            self.assertEqual(path.read_bytes(), signed)
