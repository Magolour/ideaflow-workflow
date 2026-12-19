"""Shared API/CLI dispatch. Both paths finish in the caller's validator."""
from __future__ import annotations

from contextlib import nullcontext
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile

from jsonschema import Draft202012Validator

from .cli_bridge import atomic_json, parse_json, schema_errors
from .llm_profiles import cli_config


class CLIBotError(RuntimeError):
    def __init__(self, message, attempts=()):
        super().__init__(message)
        self.attempts = tuple(attempts)


class CLIBotTimeoutError(CLIBotError):
    """The worker exceeded its process deadline and was terminated."""


HERE = Path(__file__).resolve().parent
BRIDGE_PACKAGES = ("jsonschema", "jsonschema_specifications", "referencing",
                   "attrs", "attr", "rpds", "typing_extensions")


def _stage_bridge(tools: Path) -> None:
    (tools / "modules").mkdir()
    shutil.copy2(HERE / "cli_bridge.py", tools / "modules")
    for name in BRIDGE_PACKAGES:
        location = importlib.util.find_spec(name)
        if not location or not location.origin:
            raise CLIBotError(f"Missing flow dependency: {name}")
        source = Path(location.origin)
        if location.submodule_search_locations:
            shutil.copytree(source.parent, tools / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, tools)


def _stage_windows_dlls(base: Path, tools: Path) -> None:
    patterns = ("python*.dll", "vcruntime*.dll", "msvcp140*.dll", "concrt140.dll",
                "ucrtbase.dll", "zlib.dll", "libcrypto*.dll", "libssl*.dll")
    for source in (base, base / "Library" / "bin"):
        if source.is_dir():
            for pattern in patterns:
                for dll in source.glob(pattern):
                    if dll.is_file() and not (tools / dll.name).exists():
                        shutil.copy2(dll, tools)


def _stage_python(tools: Path) -> Path:
    base = Path(sys.base_prefix)
    executable = Path(sys._base_executable).resolve()
    if os.name != "nt":
        return executable
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    stdlib = base / "Lib"
    with zipfile.ZipFile(tools / f"{version}.zip", "w") as library:
        for folder, dirs, files in os.walk(stdlib):
            dirs[:] = [name for name in dirs
                       if name not in {"__pycache__", "site-packages", "test", "tests", "ensurepip"}]
            for name in files:
                if name.endswith(".py"):
                    path = Path(folder) / name
                    library.write(path, path.relative_to(stdlib))
    if (base / "DLLs").is_dir():
        shutil.copytree(base / "DLLs", tools / "DLLs")
    _stage_windows_dlls(base, tools)
    target = tools / "python.exe"
    shutil.copy2(executable, target)
    (tools / f"{version}._pth").write_text(f"{version}.zip\nDLLs\n.\n", encoding="utf-8")
    return target


def _prepare_argv(command, tools, python, isolated):
    name, *arguments = command
    if name in {"python", "python3", "python.exe"}:
        name = sys.executable
    path = shutil.which(name)
    if path is None:
        raise CLIBotError(f"CLI executable not found: {name}")
    executable = Path(path).resolve()
    if executable in {Path(sys.executable).resolve(), Path(sys._base_executable).resolve()}:
        # Explicit Python scripts are copied as inputs. Their sibling files are never copied.
        for index, argument in enumerate(arguments):
            if argument in {"-c", "-m"}:
                break
            if not argument.startswith("-"):
                script = Path(argument)
                if script.is_file():
                    target = tools / "worker-script.py"
                    shutil.copy2(script, target)
                    arguments[index] = str(target)
                break
        return [str(python), *arguments]
    if isolated:
        binary = tools / executable.name
        if binary.exists():
            raise CLIBotError("CLI executable name conflicts with the staged runtime")
        shutil.copy2(executable, binary)
        executable = binary
    if os.name == "nt" and executable.suffix.casefold() not in {".exe", ".com"}:
        raise CLIBotError("CLI command must name an executable, not a shell script")
    return [str(executable), *arguments]


def _environment(allowlist, workspace, tools, python):
    worker = {key: os.environ[key] for key in allowlist
              if key in os.environ and not key.upper().startswith(("FLOW_", "PYTHON"))}
    system = {}
    if os.name == "nt":
        # Windows needs these profile locations to initialize an AppContainer.
        # Paths in the environment do not grant file access.
        names = ("SystemRoot", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "SystemDrive",
                 "ALLUSERSPROFILE", "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
        system = {name: os.environ[name] for name in names if name in os.environ}
    worker.update(system)
    worker.update(TMP=str(workspace), TEMP=str(workspace), TMPDIR=str(workspace),
                  PYTHONPATH=str(tools), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                  PYTHONUTF8="1", FLOW_WORKSPACE=str(workspace), FLOW_PYTHON=str(python),
                  PATH=os.pathsep.join((str(tools), str(python.parent), os.defpath)))
    # Prefix worker settings so the trusted launcher never loads worker-provided
    # Python modules or shared libraries before isolation is active.
    return {**system, **{"FLOW_ENV_" + name: value for name, value in worker.items()}}


def _invoke(argv, workspace, tools, identity, env, timeout):
    launcher = [sys.executable, "-IB", "-X", "utf8", "-c",
                "import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); "
                "runpy.run_module('_cli_sandbox',run_name='__main__')",
                str(HERE), identity, str(workspace), str(tools), *argv]
    hidden = {}
    if os.name == "nt":
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        hidden = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "startupinfo": info}
    with subprocess.Popen(launcher, cwd=workspace, env=env, shell=False,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                          start_new_session=os.name != "nt", **hidden) as process:
        def terminate():
            if os.name == "nt":
                process.kill()  # Closing the supervisor's job handle kills every member.
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        try:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
                return process.returncode, stdout, stderr, False
            except subprocess.TimeoutExpired:
                terminate()
                stdout, stderr = process.communicate()
                return process.returncode, stdout, stderr, True
        finally:
            terminate()  # Clean up workers that survived the primary child.


def _validated(payload, schema, validator):
    errors = schema_errors(payload, schema)
    if errors:
        raise ValueError(json.dumps(errors, ensure_ascii=False))
    result = validator(payload)
    if not isinstance(result, dict):
        raise ValueError("Business validator must return a dict")
    return result


def _cleanup_tree(root: Path) -> None:
    """Best-effort cleanup after worker exit, including Windows read-only files."""
    def retry_readonly(operation, path, exc_info):
        if (not isinstance(exc_info[1], PermissionError)
                or operation not in (os.unlink, os.remove, os.rmdir)
                or os.path.islink(path)):
            raise exc_info[1]
        os.chmod(path, stat.S_IWRITE)
        operation(path)

    for attempt in range(3):
        try:
            shutil.rmtree(root, onerror=retry_readonly)
            return
        except OSError:
            if attempt < 2:
                time.sleep(0.05)
    try:
        shutil.rmtree(root, ignore_errors=True)
    except OSError:
        pass


def run_cli_role(runtime, *, prompt: str, context: dict, schema: dict, validator,
                 keep_workspace=False, on_attempt=None) -> dict:
    """Run a role independently, then validate its final submission in the host."""
    if not isinstance(runtime, dict):
        raise ValueError("CLI runtime must be an object")
    settings = cli_config(runtime.get("cli_config", runtime))
    Draft202012Validator.check_schema(schema)
    root = Path(tempfile.mkdtemp(prefix="ideaflow-cli-")).resolve()
    workspace = root / "workspace"
    tools = root / "tools"
    attempts = []
    try:
        workspace.mkdir()
        tools.mkdir()
        (workspace / "prompt.md").write_text(prompt, encoding="utf-8")
        atomic_json(workspace / "context.json", context)
        atomic_json(workspace / "schema.json", schema)
        _stage_bridge(tools)
        python = _stage_python(tools)
        isolated = settings["isolated_workspace"]
        argv = _prepare_argv(settings["command"], tools, python, isolated)
        env = _environment(settings["env_allowlist"], workspace, tools, python)
        redactions = [os.environ[name] for name in settings["env_allowlist"]
                      if name in os.environ and os.environ[name]
                      and any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD"))]

        def redact(text):
            for value in redactions:
                text = text.replace(value, "[redacted]")
            return text

        scope = nullcontext("landlock" if isolated else "")
        if os.name == "nt" and isolated:
            from ._cli_windows import isolated_profile
            scope = isolated_profile(root, workspace, tools)

        error = ""
        with scope as identity:
            for number in range(settings["max_retries"] + 1):
                submission = workspace / "submission.json"
                submission.unlink(missing_ok=True)
                status = {"status": "pending", "retry_count": number, "last_error": error}
                atomic_json(workspace / "status.json", status)
                started = time.monotonic()
                code, stdout, stderr, timed_out = _invoke(
                    argv, workspace, tools, identity, env, settings["timeout_seconds"])
                result = None
                if timed_out:
                    error = f"CLI worker exceeded {settings['timeout_seconds']} seconds"
                elif code:
                    error = f"CLI worker exited {code}: {stderr or stdout}".strip()
                else:
                    try:
                        if submission.is_symlink():
                            raise ValueError("submission.json must be a regular workspace file")
                        payload = parse_json(submission.read_text(encoding="utf-8"))
                        result = _validated(payload, schema, validator)
                        error = ""
                    except Exception as exc:
                        error = f"Invalid submission: {exc}"
                error = redact(error)
                attempt = dict(retry_count=number, returncode=code, timed_out=timed_out,
                               elapsed_ms=round((time.monotonic() - started) * 1000),
                               stdout=redact(stdout), stderr=redact(stderr), error=error,
                               workspace=str(workspace))
                attempts.append(attempt)
                status.update(status="submitted" if result is not None else "failed", last_error=error)
                atomic_json(workspace / "status.json", status)
                if on_attempt:
                    on_attempt(dict(attempt))
                if timed_out:
                    raise CLIBotTimeoutError(error, attempts)
                if result is not None:
                    return result
        raise CLIBotError(error, attempts)
    except (OSError, subprocess.SubprocessError) as error:
        raise CLIBotError(f"Could not run CLI worker: {error}", attempts) from error
    finally:
        if not keep_workspace:
            _cleanup_tree(root)


class DualModeDispatcher:
    """Inject the existing API call and select a backend per arbitrary role name."""
    def __init__(self, roles, *, api_call, default=None):
        self.roles = dict(roles)
        self.api_call = api_call
        self.default = default or {}

    def run(self, role, *, prompt, context, schema, validator, keep_workspace=False, on_attempt=None):
        runtime = self.roles.get(role, self.default)
        mode = runtime.get("mode", "api")
        if mode == "cli":
            return run_cli_role(runtime, prompt=prompt, context=context, schema=schema,
                                validator=validator, keep_workspace=keep_workspace, on_attempt=on_attempt)
        if mode != "api":
            raise ValueError(f"Unsupported runtime mode: {mode}")
        output = self.api_call(role=role, runtime=runtime, prompt=prompt, context=context, schema=schema)
        return _validated(output, schema, validator)
