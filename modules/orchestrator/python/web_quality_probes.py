"""Independent Web service checks shared by assembly and external acceptance."""
import ast
import json
import re
import socket
import time
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit


def redact_url(url):
    return re.sub(r"(?i)([?&][^?&#\s=]*(?:token|password|secret|key)[^?&#\s=]*=)[^&#\s'\"<>]*",
                  r"\1[REDACTED]", str(url))


def redact_sensitive_text(text):
    return re.sub(r"""(?i)(\b(?:authorization|(?:set-)?cookie)\b["']?\s*[:=]\s*)[^\r\n]*""",
                  r"\1[REDACTED]", redact_url(text))


def redact_data(value):
    if isinstance(value, dict):
        return {k: "[REDACTED]" if str(k).lower() in {
            "authorization", "cookie", "set-cookie", "password", "token", "secret", "key"
        } else redact_data(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_data(v) for v in value]
    return redact_sensitive_text(value) if isinstance(value, str) else value


def check_single_threaded_server_ast(path):
    path = Path(path)
    if (path.name.startswith("test_") or path.stem.endswith("_test")
            or {"tests", "fixtures"} & set(path.parts)):
        return []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except SyntaxError:
        return []  # syntax errors belong to the compile gate
    issues = []

    class Bindings(ast.NodeVisitor):
        def __init__(self, names):
            self.names = names.copy()

        def resolve(self, node):
            if isinstance(node, ast.Name):
                return self.names.get(node.id)
            if isinstance(node, ast.Attribute):
                return f"{self.resolve(node.value)}.{node.attr}"
            return None

        def visit_Import(self, node):
            for item in node.names:
                top = item.name.split(".")[0]
                self.names[item.asname or top] = item.name if item.asname else top

        def visit_ImportFrom(self, node):
            for item in node.names:
                self.names[item.asname or item.name] = (
                    None if node.level else f"{node.module}.{item.name}")

        def visit_Assign(self, node):
            self.visit(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.names[target.id] = self.resolve(node.value)

        def visit_ClassDef(self, node):
            bases = [self.resolve(b) for b in node.bases]
            choice = next((b for b in bases if b in (
                "socketserver.ThreadingMixIn", "http.server.ThreadingHTTPServer",
                "http.server.HTTPServer")), None)
            self.names[node.name] = choice
            Bindings(self.names).generic_visit(node)

        def visit_FunctionDef(self, node):
            self.names[node.name] = None
            if node.name.startswith("test_") or any(
                    ast.unparse(d).split("(")[0].split(".")[-1] == "fixture"
                    for d in node.decorator_list):
                return
            child = Bindings(self.names)
            for arg in node.args.args + node.args.posonlyargs + node.args.kwonlyargs:
                child.names[arg.arg] = None
            child.generic_visit(node)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            if self.resolve(node.func) == "http.server.HTTPServer":
                issues.append(dict(rule="WEB-SINGLE-THREADED-SERVER", line=node.lineno,
                                   column=node.col_offset + 1, file=path.name))
            self.generic_visit(node)

    Bindings({}).visit(tree)
    return issues


def probe_keepalive_concurrency(host, port, health_path="/api/health", deadline=None):
    end = deadline if deadline is not None else time.monotonic() + 10
    result = dict(keepalive="inconclusive", preconnect="inconclusive",
                  concurrency="inconclusive", baseline_ms=None, detail="")
    budget = 3.0

    def remaining():
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError("deadline")
        return min(budget, left)

    def get(stack, version=11):
        client = HTTPConnection(host, port, timeout=remaining())
        stack.callback(client.close)
        if version == 10:
            client._http_vsn, client._http_vsn_str = 10, "HTTP/1.0"
        client.request("GET", health_path, headers={
            "Connection": "keep-alive" if version == 11 else "close"})
        response = client.getresponse()
        stack.callback(response.close)
        response.read()
        if response.status != 200:
            raise HTTPException(f"health HTTP {response.status}")
        return not response.will_close

    phase = "baseline"
    try:
        with ExitStack() as stack:
            start = time.monotonic()
            get(stack)
            elapsed = time.monotonic() - start
            result["baseline_ms"] = round(elapsed * 1000, 2)
            budget = max(.6, elapsed * 5 + .2)
        for phase in ("keepalive", "preconnect"):
            with ExitStack() as stack:
                if phase == "keepalive":
                    if not get(stack):
                        result[phase] = "unsupported"
                        continue
                else:
                    stack.enter_context(socket.create_connection((host, port), remaining()))
                    time.sleep(min(.05, remaining()))
                try:
                    get(stack, 11 if phase == "keepalive" else 10)
                    result[phase] = "passed"
                except TimeoutError:
                    if time.monotonic() >= end:
                        raise
                    result[phase] = "failed"
        result["concurrency"] = "failed" if "failed" in result.values() else "passed"
        if result["concurrency"] == "failed":
            result["detail"] = "second connection timed out"
    except (HTTPException, OSError) as exc:
        result["detail"] = redact_sensitive_text(f"{phase}: {exc}")
    return result


def parse_strict_query_value(raw, param_type):
    if isinstance(raw, (list, tuple)) and raw and all(v == raw[0] for v in raw):
        raw = raw[0]
    if not isinstance(raw, str) or not raw or raw.strip() != raw:
        raise ValueError("invalid or conflicting query value")
    if param_type in ("string", "str", "id"):
        return raw
    if param_type in ("boolean", "bool"):
        if raw in {"true", "1", "false", "0"}:
            return raw in {"true", "1"}
    elif param_type in ("int", "integer", "positive_int", "positive_integer"):
        pattern = r"[1-9][0-9]*" if param_type.startswith("positive") else r"-?(?:0|[1-9][0-9]*)"
        if re.fullmatch(pattern, raw):
            return int(raw)
    raise ValueError("invalid query type or value")


def run_query_contract_probes(base_url, routes, *, auth_headers=None, timeout=5.0):
    base = urlsplit(base_url)
    client_type = HTTPSConnection if base.scheme == "https" else HTTPConnection
    checks = []
    deadline = time.monotonic() + timeout

    def request(path, pairs):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError()
        client = client_type(base.hostname, base.port, timeout=left)
        try:
            client.request("GET", path + "?" + urlencode(pairs), headers=auth_headers or {})
            response = client.getresponse()
            return response.status, response.read(65536)
        finally:
            client.close()

    for route in routes:
        params = route.get("query_params") or route.get("query") or {}
        if not params:
            continue
        parts = urlsplit(route["path"])
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        sample = dict(pairs)
        sample.update(route.get("sample") or {})
        kinds = {}
        for name, desc in params.items():
            if isinstance(desc, dict):
                kinds[name] = desc.get("type")
                for key in ("example", "sample", "default"):
                    if key in desc:
                        sample.setdefault(name, desc[key])
            else:
                kinds[name] = desc
        values = {k: str(v).lower() if isinstance(v, bool) else str(v)
                  for k, v in sample.items() if v is not None}
        row = dict(path=parts.path, status="blocked", mutations=[])
        checks.append(row)
        if route.get("method", "GET").upper() != "GET":
            row["detail"] = "unsupported method"
            continue
        try:
            for name, kind in kinds.items():
                parse_strict_query_value(values.get(name), kind)
            code, raw = request(parts.path, list(values.items()))
            row["positive"] = code
            if code in (401, 403, 404, 204):
                row["detail"] = "authentication or seed required"
                continue
            if not 200 <= code < 300:
                row["status"] = "failed"
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                data = raw
            if not raw.strip() or not data or (isinstance(data, dict) and any(data.get(k) in ([], {}) for k in (
                    "items", "data", "results", "rows"))):
                row["detail"] = "empty seed"
                continue
            for name, kind in kinds.items():
                invalid = ["", " "]
                if kind in ("boolean", "bool"):
                    invalid += ["yes", "2", "False"]
                elif kind not in ("string", "str", "id"):
                    invalid += ["1２", "1.0", "1_000", "01", "+1"]
                    if kind.startswith("positive"):
                        invalid += ["0", "-1"]
                for bad in invalid + [None]:
                    changed = (list(values.items()) + [(name, "2" if values[name] != "2" else "1")]
                               if bad is None else list({**values, name: bad}.items()))
                    status, _ = request(parts.path, changed)
                    row["mutations"].append(dict(param=name, status=status,
                                                 mutation="duplicate" if bad is None else bad))
                    if status in (401, 403):
                        break
                if status in (401, 403):
                    break
            codes = {m["status"] for m in row["mutations"]}
            row["status"] = ("blocked" if codes & {401, 403} else
                             "passed" if codes <= {400, 422} else "failed")
        except (OSError, HTTPException, ValueError) as exc:
            row["detail"] = redact_sensitive_text(str(exc))
    return dict(status=aggregate_status(c["status"] for c in checks), checks=checks)


def aggregate_status(statuses):
    states = set(statuses)
    if states & {"blocked", "inconclusive", "error"}:
        return "blocked"
    return "failed" if "failed" in states else "passed"



NETWORK_FIELDS = ("fail_on_network_error", "fail_on_request_failed",
                  "expected_network_errors", "wait_for_requests_ms")


def network_options(source):
    options = {k: source[k] for k in NETWORK_FIELDS if k in source}
    for key in NETWORK_FIELDS[:2]:
        if key in options and type(options[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
    wait = options.get("wait_for_requests_ms", 0)
    if type(wait) is not int or wait < 0:
        raise ValueError("invalid wait_for_requests_ms")
    errors = options.get("expected_network_errors", [])
    if not isinstance(errors, list):
        raise ValueError("expected_network_errors must be an array")
    for item in errors:
        if (not isinstance(item, dict) or set(item) != {"method", "path", "status"}
                or not isinstance(item["method"], str) or not item["method"].isalpha()
                or not isinstance(item["path"], str) or not item["path"].startswith("/")
                or type(item["status"]) is not int or not 400 <= item["status"] <= 599):
            raise ValueError("invalid expected network error")
    return options


def evaluate_service(root, entry, session, contract, results, deadline):
    issues = check_single_threaded_server_ast(Path(root) / entry)
    browsers = [row for row in results if row.get("executor") == "browser"]
    observations = []
    for row in browsers:
        evidence = (row.get("web_evidence") or {}).get("web") or {}
        network = evidence.get("network") or {}
        trusted = evidence.get("driver_kind") == "real_browser" and "counts" in network
        observations.append(dict(case_id=row.get("case_id"), network=network,
                                 driver_kind=evidence.get("driver_kind"),
                                 status=row["status"] if trusted else "blocked",
                                 code=row.get("code"), detail=row.get("detail")))
    browser = dict(status=aggregate_status(r["status"] for r in observations)
                   if observations else "blocked", checks=observations)
    if session is None:
        concurrency = dict(concurrency="inconclusive", detail="service unavailable")
        query = dict(status="blocked")
    else:
        base = urlsplit(session.url)
        concurrency = probe_keepalive_concurrency(base.hostname, session.port,
                                                  session.health_path, deadline)
        query = run_query_contract_probes(session.url, contract["routes"],
                                          timeout=min(5, deadline - time.monotonic()))
        if contract["status"] == "conflict":
            query.update(status="blocked", detail="conflicting HTTP contract")
        elif not query["checks"]:
            query["applicable"] = False
    ast_status = "failed" if issues else "passed"
    status = aggregate_status([ast_status, concurrency["concurrency"], query["status"],
                               browser["status"]])
    return redact_data(dict(status=status, policy_version="v2", capability="web_service",
                            ast=dict(status=ast_status, issues=issues),
                            concurrency=concurrency, query=query, browser=browser,
                            contract_status=contract["status"]))
