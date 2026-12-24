"""HTTP contract and Web service acceptance regression suite."""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))
import scaffold_contract
import web_project

FIX = ROOT / "tests/fixtures/web_notes_pipeline"


def read(path):
    return json.loads(path.read_bytes())


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_w01_generated_entry(tmp_path):
    scaffold = scaffold_contract.build_scaffold_contract(read(FIX / "spec.json"))
    profile = read(FIX / "profile.json")
    source = web_project.generate_entry_source(scaffold, profile)
    module, _, _, _ = web_project._backend_context(scaffold, profile)
    backend = tmp_path / module["file_path"]
    backend.parent.mkdir(parents=True, exist_ok=True)
    backend.write_text("def handle_request(method,path,payload): return 200,dict(method=method,path=path)")
    entry = tmp_path / scaffold["assembly"]["entry_file"]
    entry.write_text(source, encoding="utf8")
    adapter = project_adapters.WebAdapter()
    session = adapter.start(tmp_path, contract=profile["web"])
    try:
        url = urlsplit(session.url)
        for verb in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            conn = HTTPConnection(url.hostname, url.port, timeout=3)
            try:
                path = "/api/items?id=SEC-001&flag=false&a=%2F&a="
                conn.request(verb, path)
                assert json.load(conn.getresponse()) == dict(method=verb, path=path)
            finally:
                conn.close()
    finally:
        adapter.stop(session)



import agentic_executor
import build_project
import coordinator
import execution_contract
import project_adapters
import project_review
import review_gate
import testgen
import web_quality_probes as probes
from acceptance_report import validate_acceptance_report
from scripts.tacc.cases import CaseError, load_cases
from scripts.tacc.runner import run_case


@pytest.fixture(scope="module")
def frozen(tmp_path_factory):
    root = tmp_path_factory.mktemp("service")
    profile = read(FIX / "profile.json")
    boundary = next(c for c in profile["web"]["checks"] if c["id"] == "ui-reject-empty")
    boundary["expected_network_errors"] = [dict(method="POST", path="/api/notes", status=400)]
    profile_path = root / "profile.json"
    profile_path.write_text(json.dumps(profile))
    with pytest.MonkeyPatch.context() as env:
        env.setenv("IDEAFLOW_BROWSER_DRIVER", str(FIX / "browser_stub.py"))
        result = build_project.build(
            spec_path=FIX / "spec.json", profile_path=profile_path,
            out_dir=root / "build", provider=build_project.TranscriptProvider(FIX / "transcript.json"),
            transcript_path=FIX / "transcript.json")
    project = Path(result["project"])
    baseline = root / "baseline-v1.json"
    args = ["--workspace", str(project), "--spec", str(FIX / "spec.json")]
    subprocess.run([sys.executable, str(ROOT / "scripts/freeze_baseline.py"), *args,
                    "--approved-by", "test", "--out", str(baseline), "--policy-version", "v2",
                    "--capability", "web_service"], check=True)

    def attempt(name, code, driver=None, policy="v2", capability="web_service"):
        out = root / name / "acceptance_report.json"
        env = os.environ.copy()
        env.pop("IDEAFLOW_BROWSER_DRIVER", None)
        if driver is not None:
            env["IDEAFLOW_BROWSER_DRIVER"] = driver
        proc = subprocess.run([sys.executable, str(ROOT / "scripts/run_t_acc.py"), *args,
                               "--out", str(out), "--baseline", str(baseline),
                               "--policy-version", policy, "--capability", capability],
                              env=env, capture_output=True, timeout=180)
        assert out.exists(), proc.stderr.decode(errors="replace")
        report = read(out)
        assert proc.returncode == code == report["exit_code"], (proc.stderr, report["failures"])
        return out, report

    return project, attempt


def test_w13_v2_real_acceptance_and_consumers(frozen):
    project, attempt = frozen
    path, report = attempt("passed", 0)
    assert len({row["id"] for row in report["checks"]} & {"web_quality"}) == 1
    quality = path.with_name("web_quality.json")
    assert read(quality)["browser"]["checks"][0]["driver_kind"] == "real_browser"
    binding = dict(policy_version="v2", capability="web_service")
    state = dict(**binding, attempt_id=report["attempt_id"], report_path=str(path),
                 baseline_hash=report["baseline_ref"]["hash"], absorbed_attempts={})
    checks = dict(t_acc=dict(status="passed", exit_code=0, report_path=str(path)))
    pin = dict(**binding, workspace_hash=execution_contract.digest(execution_contract.workspace_files(project)),
               report_hash=hashlib.sha256(path.read_bytes()).hexdigest())
    coordinator.absorb_attempt(state, report)
    assert state["recovery_state"] == "T_ACC_PASSED"
    assert execution_contract.gate_status(project, checks, pin)["can_confirm"]
    stripped = dict(report, checks=[r for r in report["checks"] if r["id"] != "web_quality"])
    with pytest.raises(ValueError):
        validate_acceptance_report(stripped, **binding)
    original = quality.read_bytes()
    quality.write_bytes(original + b" ")
    coordinator.absorb_attempt(state, report)
    assert state["recovery_state"] == "RECOVERY_REQUIRED"
    assert not execution_contract.gate_status(project, checks, pin)["can_confirm"]
    quality.write_bytes(original)


def test_w14_unavailable_and_stub(frozen):
    _, attempt = frozen
    for name, driver in [("unavailable", ""), ("stub", str(FIX / "browser_stub.py"))]:
        path, _ = attempt(name, 3, driver)
        quality = read(path.with_name("web_quality.json"))
        assert quality["browser"]["status"] == "blocked"
        if not driver:
            assert quality["browser"]["checks"][0]["code"] == "RUNNER_UNAVAILABLE"


def test_w15_downgrade(frozen):
    project, attempt = frozen
    attempt("legacy", 2, policy="legacy")
    attempt("static", 2, capability="static_web")
    path = project / "app_manifest.json"
    original = path.read_bytes()
    manifest = read(path)
    manifest["delivery_contract"]["capability"] = "static_web"
    try:
        path.write_text(json.dumps(manifest))
        attempt("altered", 2)
    finally:
        path.write_bytes(original)


def test_w16_failed_quality(frozen):
    project, attempt = frozen
    entry = project / "main.py"
    original = entry.read_bytes()
    try:
        entry.write_bytes(original.replace(b"ThreadingHTTPServer", b"HTTPServer"))
        path, _ = attempt("serial", 1)
        quality = read(path.with_name("web_quality.json"))
        assert quality["ast"]["status"] == quality["concurrency"]["concurrency"] == "failed"
    finally:
        entry.write_bytes(original)



def test_w02_bindings_and_mro(tmp_path):
    path = tmp_path / "server.py"
    imports = ("import http.server as hs\nfrom http.server import HTTPServer as H\n"
               "from socketserver import ThreadingMixIn as T\n")
    for body, count in [
            ("H()", 1), ("hs.HTTPServer()", 1), ("alias=H\nalias()", 1),
            ("class S(T,H): pass\nS()", 0), ("class S(H,T): pass\nS()", 1),
            ("class H: pass\nH()", 0), ("hs.ThreadingHTTPServer()", 0),
            ("def f(H): return H()", 0), ("def test_server(): H()", 0), ("", 0)]:
        path.write_text(imports + body)
        assert len(probes.check_single_threaded_server_ast(path)) == count, body


def test_w03_review_version(tmp_path):
    (tmp_path / "main.py").write_text("from http.server import HTTPServer\nHTTPServer((), None)\n")
    scaffold = scaffold_contract.build_scaffold_contract(read(FIX / "spec.json"))
    module = scaffold["modules"][0]
    (tmp_path / "main.py").rename(tmp_path / module["file_path"])
    for version, expected in [("legacy", "advisory"), ("v2", "blocking")]:
        result = review_gate.review_module(tmp_path, module, scaffold,
                                           run_tests=False, web_quality_policy=version)
        assert [x["severity"] for x in result["issues"]
                if x["rule"] == "WEB-SINGLE-THREADED-SERVER"] == [expected]


def test_w04_strict_query():
    parse = probes.parse_strict_query_value
    assert parse("SEC-001", "string") == "SEC-001"
    assert parse("-12", "int") == -12
    assert parse("false", "bool") is parse("0", "bool") is False
    assert parse("1", "bool") is parse("true", "bool") is True
    for bad in ["1２", "1.0", "1_000", "01", "", " ", "1 ", "0", "-1", ["1", "2"]]:
        with pytest.raises(ValueError):
            parse(bad, "positive_int")
    with pytest.raises(ValueError):
        parse("False", "bool")


def test_w05_derivation(tmp_path):
    derive = scaffold_contract.derive_http_contract
    assert derive({}, workspace=tmp_path)["status"] == "unknown"
    spec = {"acceptance": [{"input": "GET /api/items?page=1"}]}
    assert derive(spec)["status"] == "partial"
    route = dict(path="/api/items", query_params={"page": "positive_int"})
    spec["http_contract"] = {"routes": [route]}
    original = json.dumps(spec)
    contract = derive(spec)
    assert contract["status"] == "verified" and contract["routes"][0]["sample"] == {"page": "1"}
    profile = dict(verified=True, routes=[dict(route, query_params={"page": "bool"})])
    assert derive(spec, profile)["status"] == "conflict"
    assert json.dumps(spec) == original
    (tmp_path / "api.py").write_text("path = '/api/items'")
    assert derive({"acceptance": [{"input": "GET /api/items"}]}, workspace=tmp_path)["status"] == "verified"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        parts = urlsplit(self.path)
        code, body = 200, b'{"items":[1]}'
        if parts.path == "/strict":
            params = parse_qs(parts.query, keep_blank_values=True)
            if params.get("page") != ["1"] or params.get("flag") != ["false"]:
                code = 400
        if parts.path == "/private":
            code = 403
        if parts.path == "/empty":
            body = b'{"items":[]}'
        if parts.path == "/":
            body = b'<html><body>ready<script>fetch("/bad?token=HiddenValue")</script></body></html>'
        if parts.path == "/bad":
            code = 500
        if parts.path == "/favicon.ico":
            code = 404
        self.send_response(code)
        self.send_header("Content-Type", "text/html" if parts.path == "/" else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.mark.parametrize("server,expected", [(HTTPServer, "failed"), (ThreadingHTTPServer, "passed")])
def test_w06_dual_connections(server, expected):
    with serving(server(("127.0.0.1", 0), Handler)) as address:
        result = probes.probe_keepalive_concurrency(*address)
        assert result["keepalive"] == result["preconnect"] == result["concurrency"] == expected
        assert result["baseline_ms"] is not None


def test_w07_query_mutations():
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as (host, port):
        for path, status in [("strict", "passed"), ("ignored", "failed"),
                             ("private", "blocked"), ("empty", "blocked")]:
            result = probes.run_query_contract_probes(f"http://{host}:{port}", [
                dict(path=f"/{path}?page=1&flag=false", query_params={"page": "positive_int", "flag": "bool"})])
            assert result["status"] == status, result
            if status == "passed":
                assert {m["param"] for m in result["checks"][0]["mutations"]} == {"page", "flag"}


def browser_case(**options):
    return dict(case_id="CASE-ui", acceptance_ids=["ACC-01"], category="normal",
                framework="unittest", level="external", executor="browser", test_ref="web:ui",
                execution=dict(steps=[dict(action="goto", path="/"),
                                      dict(action="expect_text", text="ready")], **options),
                expected={"status": "passed"}, oracle_ref="spec#ACC-01", timeout_seconds=20)


def browser(tmp_path, **options):
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as (host, port):
        session = project_adapters.WebSession(None, f"http://{host}:{port}", port,
                                              tmp_path, tmp_path, runtime_dir=tmp_path)
        return run_case(browser_case(**options), tmp_path, web={
            "adapter": project_adapters.WebAdapter(), "session": session})


def test_w08_browser_lifecycle(tmp_path, monkeypatch):
    monkeypatch.delenv("IDEAFLOW_BROWSER_DRIVER", raising=False)
    result = browser(tmp_path)
    assert result["status"] == "failed", result
    web = result["web_evidence"]["web"]
    assert web["driver_kind"] == "real_browser"
    assert web["network"]["counts"]["completed"] >= 2
    assert "HiddenValue" not in json.dumps(result)


def test_w09_exact_exemptions(tmp_path, monkeypatch):
    monkeypatch.delenv("IDEAFLOW_BROWSER_DRIVER", raising=False)
    for method, expected in [("GET", "passed"), ("POST", "failed")]:
        result = browser(tmp_path, expected_network_errors=[
            dict(method=method, path="/bad?token=HiddenValue", status=500)])
        assert result["status"] == expected, result


def test_w10_final_entry_ast(tmp_path):
    spec = read(ROOT / "cases/specs/jiaowu.spec.json")
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    build = agentic_executor.prepare_agentic(tmp_path, spec, web_quality_policy="v2")

    def writer(out_dir, prompt, timeout):
        root = out_dir
        assert "DEC-02" in prompt and "parse_qs" in prompt
        (root / "main.py").write_text(
            "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
            "import sys\nHTTPServer(('127.0.0.1',int(sys.argv[-1])),BaseHTTPRequestHandler).serve_forever()")
        (root / "README.md").write_text("python main.py")
        return {"exit_code": 0}

    with pytest.raises(agentic_executor.AgenticExecutionError, match="WEB-SINGLE-THREADED-SERVER"):
        agentic_executor.assemble_agentic(tmp_path, spec, build, runner=writer)
    assert read(tmp_path / "artifacts/agentic_delivery.json")["web_quality"]["status"] == "failed"


def test_w11_network_schema_and_generation(tmp_path):
    policy = dict(fail_on_request_failed=True, fail_on_network_error=False,
                  wait_for_requests_ms=123, expected_network_errors=[])
    profile = read(FIX / "profile.json")
    for check in profile["web"]["checks"]:
        if check["type"] == "browser":
            check.update(policy)
    cases = testgen.web_check_external_cases(read(FIX / "spec.json"), profile)
    execution = next(c["execution"] for c in cases if c["executor"] == "browser")
    assert all(execution[k] == v for k, v in policy.items())
    path = tmp_path / "cases.json"
    for key, bad in [("fail_on_request_failed", "false"), ("fail_on_network_error", 0),
                     ("wait_for_requests_ms", True), ("expected_network_errors", {})]:
        case = browser_case(**{key: bad})
        path.write_text(json.dumps(dict(schema_version="1.0", cases=[case])))
        with pytest.raises(CaseError):
            load_cases(path)


def test_w12_driver_bad_output(tmp_path, monkeypatch):
    script = tmp_path / "stub.py"
    script.write_text("print('broken /path?password=PrivateValue Authorization: Bearer OtherValue')")
    monkeypatch.setenv("IDEAFLOW_BROWSER_DRIVER", str(script))
    row = browser(tmp_path)
    assert row["code"] == "RUNNER_BAD_OUTPUT"
    assert "PrivateValue" not in str(row) and "OtherValue" not in str(row)


def test_w17_review_evidence(tmp_path):
    quality = dict(status="failed", detail="Cookie: secret-value\n" + "x" * 9000)
    spec = read(FIX / "spec.json")
    context = project_review.build_context(tmp_path, spec, delivery_checks={"web_quality": quality})
    compact = project_review._compact_context(context, file_char_budget=1000, per_file_cap=300)
    for view in [context, compact]:
        evidence = view["deterministic_evidence"]["web_quality"]
        assert evidence["status"] == "failed" and len(str(evidence)) < 3200
        assert "secret-value" not in str(evidence)
    summary, report = project_review.run_review(lambda *a, **k: {}, tmp_path, spec,
                                                context=context, max_attempts=1)
    assert summary["status"] != "passed"
    assert report["deterministic_evidence"]["web_quality"]["status"] == "failed"


def test_w08_overdue_failed_and_truncation(tmp_path):
    from scripts.browser_driver import _run
    from types import SimpleNamespace

    class Request:
        method = "GET"
        failure = "Authorization: Bearer Private"

        def __init__(self, path):
            self.url = "http://localhost" + path

    class Page:
        def __init__(self, mode):
            self.events = {}
            self.mode = mode

        def on(self, name, handler):
            self.events[name] = handler

        def goto(self, *args, **kwargs):
            for i in range(21):
                req = Request("/favicon.ico" if i < 20 else "/api/error?key=Private")
                self.events["request"](req)
                if i == 20 and self.mode == "pending":
                    return
                if i == 20 and self.mode == "failed":
                    self.events["requestfailed"](req)
                    return
                self.events["response"](SimpleNamespace(request=req, url=req.url, status=404))
                self.events["requestfinished"](req)

    for mode, field in [("pending", "overdue_requests"), ("failed", "failed_requests"),
                        ("http", "http_errors")]:
        result = _run(Page(mode), dict(url="http://localhost", steps=[dict(action="goto")]), tmp_path)
        assert result["status"] == "failed"
        assert result["network"]["counts"][field] == (21 if mode == "http" else 1)
        assert len(result["network"]["http_errors"]) == 20
        assert "Private" not in str(result)


def test_w12_deadline(tmp_path, monkeypatch):
    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(15)")
    monkeypatch.setenv("IDEAFLOW_BROWSER_DRIVER", str(script))
    session = project_adapters.WebSession(None, "http://localhost", 80, tmp_path, tmp_path)
    start = time.monotonic()
    row = run_case(browser_case(), tmp_path, deadline=start + .4,
                   web=dict(adapter=project_adapters.WebAdapter(), session=session))
    assert row["code"] == "RUNNER_TIMEOUT" and time.monotonic() - start < 6



def test_w10_agentic_delivery_real_browser(tmp_path, monkeypatch):
    monkeypatch.delenv("IDEAFLOW_BROWSER_DRIVER", raising=False)
    spec = read(FIX / "spec.json")
    build = agentic_executor.prepare_agentic(tmp_path, spec, web_quality_policy="v2")
    build["cases"]["cases"] = [browser_case()]
    (tmp_path / "main.py").write_text("""
import sys
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(b'<html><body>ready</body></html>')
ThreadingHTTPServer(('127.0.0.1', int(sys.argv[-1])), Handler).serve_forever()
""")
    result = agentic_executor.verify_agentic_delivery(tmp_path, spec, build, timeout=30)
    assert result["status"] == "passed", result
    quality = read(Path(result["report_path"]))["web_quality"]
    assert quality["browser"]["checks"][0]["driver_kind"] == "real_browser"
    assert quality["concurrency"]["preconnect"] == "passed"
    assert quality["query"]["status"] == "passed"


def test_w17_shards_and_model_cannot_override(tmp_path):
    spec = read(FIX / "spec.json")
    (tmp_path / "main.py").write_text("print(1)")
    checks = {"t_acc": {"web_quality": {"status": "failed"}}}
    context = project_review.build_context(tmp_path, spec, delivery_checks=checks)
    shards = project_review._build_review_shards(tmp_path, context, spec, char_budget=1)
    assert shards
    for shard in shards:
        assert shard["context"]["deterministic_evidence"]["web_quality"]["status"] == "failed"

    def reviewer(*args, **kwargs):
        return dict(schema_version="1.0", verdict="passed", summary="ok", findings=[],
                    checked_acceptance=[dict(acceptance_id="ACC-01", status="covered",
                                             evidence="main.py:1")])

    summary, report = project_review.run_review(reviewer, tmp_path, spec, context=context)
    assert summary["status"] == "manual_required" and not summary["errors"]
    assert report["deterministic_evidence"]["web_quality"]["status"] == "failed"
