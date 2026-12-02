import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ideaflow.agents import LLMAgent
from ideaflow.roles import ALL_ROLES


class RoleModelsTest(unittest.TestCase):
    def test_selected_connection_and_audit(self):
        used = []
        def chat(client, *args):
            used.append((client.model, client.api_key, client.base_url))
            return '{"questions":["why?"]}', {}
        with tempfile.TemporaryDirectory() as folder, patch.object(LLMAgent, "_chat", chat):
            log = Path(folder) / "ai_calls.jsonl"
            client = LLMAgent(base_url="https://default.test", model="default", api_key="default-key",
                              audit_path=log, role_configs={"ba": dict(base_url="https://ba.test", model="ba", api_key="ba-key")})
            for role in ("ba","tech"):
                client.respond("clarify", ALL_ROLES[role], {"idea":"sample"})
            self.assertEqual(used, [("ba","ba-key","https://ba.test"),("default","default-key","https://default.test")])
            self.assertEqual([json.loads(line)["model"] for line in log.read_text(encoding="utf8").splitlines()], ["ba","default"])

