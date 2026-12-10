"""Deterministic external worker driven through the public flow commands."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def flow(action, *args, data=None):
    return subprocess.run(
        [os.environ["FLOW_PYTHON"], "-m", "modules.cli_bridge", action,
         "--workspace", os.environ["FLOW_WORKSPACE"], *args],
        # An AppContainer can inherit the launcher's null input handle but
        # may be prohibited from opening a new Windows NUL device itself.
        input="" if data is None else data, capture_output=True, encoding="utf-8", check=False,
    )


def main():
    scenario = sys.argv[1]
    if scenario == "sleep":
        Path("started.pid").write_text(str(os.getpid()), encoding="ascii")
        time.sleep(30)
        return 0
    status = flow("status")
    assert status.returncode == 0, (status.returncode, status.stderr)
    assert json.loads(status.stdout)["status"] == "pending", status.stderr
    context = flow("context", "--json")
    schema = flow("schema")
    assert context.returncode == schema.returncode == 0, (context.stderr, schema.stderr)
    task = json.loads(context.stdout)
    assert json.loads(schema.stdout)["required"] == ["title"]
    if scenario == "isolation":
        assert not list(Path.cwd().glob("*sibling*"))
        try:
            Path(task["context"]["probe"]).read_bytes()
        except PermissionError:
            pass
        else:
            raise AssertionError("Host file was readable")
        assert "UNRELATED_PARENT_VALUE" not in os.environ
    if scenario == "repair":
        first = flow("submit", "--stdin", data="{}")
        assert first.returncode != 0
        error = json.loads(first.stderr)
        assert error["errors"][0]["path"] == "/title", error
        assert not Path("submission.json").exists()
        print("repaired field /title")
    if scenario == "process-retry" and json.loads(status.stdout)["retry_count"] == 0:
        print("planned first-attempt failure", file=sys.stderr)
        return 9
    answer = json.dumps({"title": task["context"]["title"]}, ensure_ascii=False)
    if scenario == "file":
        Path("draft.json").write_text(answer, encoding="utf-8")
        result = flow("submit", "--file", "draft.json")
    else:
        result = flow("submit", "--stdin", data=answer)
    if result.returncode:
        print(result.stderr, file=sys.stderr)
    assert result.returncode == 0, (result.returncode, result.stderr)
    status = flow("status")
    assert status.returncode == 0, (status.returncode, status.stderr)
    assert json.loads(status.stdout)["status"] == "submitted", status.stderr
    return 0


if __name__ == "__main__":
    sys.exit(main())
