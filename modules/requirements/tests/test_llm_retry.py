"""模型断流重试：IncompleteRead 必须进入退避重试，耗尽后给可定位错误。"""

import http.client
import unittest

from ideaflow.agents import LLMAgent
from ideaflow.contracts import ContractError
from ideaflow.roles import role_card


class LlmRetryTest(unittest.TestCase):
    def test_e1_08_extract_top_level_object(self):
        for text in ('说明 {"meta":1} {"items":[1]} 注释 }', '{"items":[1]} {"other":2}'):
            self.assertEqual(LLMAgent._parse_json(text), {'items': [1]})
        with self.assertRaises(ContractError):
            LLMAgent._parse_json('{"items":[{"id":1} bad]}')

    def test_incomplete_read_is_retried_then_succeeds(self):
        calls = []

        def transport(messages, temperature, json_mode):
            calls.append(messages)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b"partial")
            return '{"role":"ba","questions":[]}', {}

        agent = LLMAgent(api_key="fixture", model="stub", transport=transport, retries=2)
        result = agent.respond("clarify", role_card("ba"), {})
        self.assertEqual(2, len(calls))
        self.assertEqual([], result["questions"])

    def test_incomplete_read_exhaustion_is_a_transport_error(self):
        def transport(messages, temperature, json_mode):
            raise http.client.IncompleteRead(b"partial")

        agent = LLMAgent(api_key="fixture", model="stub", transport=transport, retries=1)
        with self.assertRaises(ContractError) as failure:
            agent.respond("clarify", role_card("ba"), {})
        self.assertEqual("LLM_UNAVAILABLE", failure.exception.code)


if __name__ == "__main__":
    unittest.main()
