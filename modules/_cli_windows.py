"""Windows AppContainer permissions and process-tree lifetime."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes as C
from ctypes import wintypes as W
import os
import msvcrt
from pathlib import Path
import subprocess
from uuid import uuid4

kernel = C.WinDLL("kernel32", use_last_error=True)
security = C.WinDLL("advapi32", use_last_error=True)
profiles = C.WinDLL("userenv", use_last_error=True)
PTR = C.c_void_p
SIZE = C.c_size_t


def _api(library, name, result, *params):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = params
    return function


def _check(ok, operation="Windows API"):
    if not ok:
        raise OSError(f"{operation}: {C.WinError(C.get_last_error())}")
    return ok


class SidAndAttributes(C.Structure):
    _fields_ = [("sid", PTR), ("attributes", W.DWORD)]


class Capabilities(C.Structure):
    _fields_ = [("app", PTR), ("capabilities", C.POINTER(SidAndAttributes)),
                ("count", W.DWORD), ("reserved", W.DWORD)]


class Startup(C.Structure):
    _fields_ = [
        ("cb", W.DWORD), ("reserved", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR),
        ("x", W.DWORD), ("y", W.DWORD), ("width", W.DWORD), ("height", W.DWORD),
        ("x_chars", W.DWORD), ("y_chars", W.DWORD), ("fill", W.DWORD), ("flags", W.DWORD),
        ("show", W.WORD), ("reserved_size", W.WORD), ("reserved_bytes", PTR),
        ("stdin", W.HANDLE), ("stdout", W.HANDLE), ("stderr", W.HANDLE),
        ("attribute_list", PTR),
    ]


class ProcessInfo(C.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE),
                ("pid", W.DWORD), ("tid", W.DWORD)]


class BasicJobLimits(C.Structure):
    _fields_ = [
        ("process_time", C.c_longlong), ("job_time", C.c_longlong), ("flags", W.DWORD),
        ("min_working_set", SIZE), ("max_working_set", SIZE), ("active_limit", W.DWORD),
        ("affinity", SIZE), ("priority", W.DWORD), ("scheduling_class", W.DWORD),
    ]


class JobLimits(C.Structure):
    _fields_ = [
        ("basic", BasicJobLimits), ("io", C.c_ulonglong * 6),
        ("memory", SIZE * 4),
    ]


@contextmanager
def isolated_profile(root: Path, workspace: Path, tools: Path):
    """Grant a fresh AppContainer SID access only to the disposable files."""
    create = _api(profiles, "CreateAppContainerProfile", C.c_long, W.LPCWSTR,
                  W.LPCWSTR, W.LPCWSTR, PTR, W.DWORD, C.POINTER(PTR))
    delete = _api(profiles, "DeleteAppContainerProfile", C.c_long, W.LPCWSTR)
    free_sid = _api(security, "FreeSid", PTR, PTR)
    stringify = _api(security, "ConvertSidToStringSidW", W.BOOL, PTR, C.POINTER(W.LPWSTR))
    local_free = _api(kernel, "LocalFree", PTR, PTR)
    name = "IdeaFlow.Bot." + uuid4().hex
    identity = PTR()
    result = create(name, name, "Disposable IdeaFlow CLI Bot", None, 0, C.byref(identity))
    if result != 0:
        raise OSError(f"CreateAppContainerProfile failed (0x{result & 0xffffffff:08x})")
    try:
        sid = W.LPWSTR()
        _check(stringify(identity, C.byref(sid)))
        try:
            identity_text = sid.value
        finally:
            local_free(C.cast(sid, PTR))
        icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        for target, access in ((root, "RX"), (workspace, "(OI)(CI)M"), (tools, "(OI)(CI)RX")):
            result = subprocess.run(
                [str(icacls), str(target), "/grant", f"*{identity_text}:{access}"],
                stdin=subprocess.DEVNULL, capture_output=True, check=False,
                encoding="utf-8", errors="replace", timeout=15,
            )
            if result.returncode:
                raise OSError(f"Could not grant AppContainer access to {target.name}: {result.stderr}")
        result = subprocess.run(
            [str(icacls), str(workspace), "/setintegritylevel", "(OI)(CI)L"],
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
            encoding="utf-8", errors="replace", timeout=15,
        )
        if result.returncode:
            raise OSError(f"Could not set workspace integrity level: {result.stderr}")
        yield identity_text
    finally:
        free_sid(identity)
        delete(name)


def run(argv: list[str], identity: str, working_dir: str, environment: dict) -> int:
    """Run the worker in a kill-on-close Job, with AppContainer integration when requested."""
    close = _api(kernel, "CloseHandle", W.BOOL, W.HANDLE)
    local_free = _api(kernel, "LocalFree", PTR, PTR)
    from_string = _api(security, "ConvertStringSidToSidW", W.BOOL, W.LPCWSTR, C.POINTER(PTR))
    init_attrs = _api(kernel, "InitializeProcThreadAttributeList", W.BOOL,
                      PTR, W.DWORD, W.DWORD, C.POINTER(SIZE))
    update_attr = _api(kernel, "UpdateProcThreadAttribute", W.BOOL, PTR, W.DWORD,
                       SIZE, PTR, SIZE, PTR, PTR)
    delete_attrs = _api(kernel, "DeleteProcThreadAttributeList", None, PTR)

    with ExitStack() as cleanup:
        attributes = 3 if identity else 2
        size = SIZE()
        init_attrs(None, attributes, 0, C.byref(size))
        buffer = C.create_string_buffer(size.value)
        _check(init_attrs(buffer, attributes, 0, C.byref(size)))
        cleanup.callback(delete_attrs, buffer)

        if identity:
            app, internet = PTR(), PTR()
            _check(from_string(identity, C.byref(app)))
            cleanup.callback(local_free, app)
            _check(from_string("S-1-15-3-1", C.byref(internet)))  # Internet Client
            cleanup.callback(local_free, internet)
            permission = SidAndAttributes(internet, 4)  # SE_GROUP_ENABLED
            capabilities = Capabilities(app, C.pointer(permission), 1, 0)
            _check(update_attr(buffer, 0, 0x00020009, C.byref(capabilities),
                               C.sizeof(capabilities), None, None))

        stdio = (W.HANDLE * 3)(*(msvcrt.get_osfhandle(fd) for fd in range(3)))
        for handle in stdio:
            os.set_handle_inheritable(handle, True)
        _check(update_attr(buffer, 0, 0x00020002, stdio, C.sizeof(stdio), None, None))

        job = _check(_api(kernel, "CreateJobObjectW", W.HANDLE, PTR, W.LPCWSTR)(None, None))
        cleanup.callback(close, job)
        limits = JobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        set_job = _api(kernel, "SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, PTR, W.DWORD)
        _check(set_job(job, 9, C.byref(limits), C.sizeof(limits)))
        jobs = (W.HANDLE * 1)(job)
        _check(update_attr(buffer, 0, 0x0002000d, jobs, C.sizeof(jobs), None, None))

        setup = Startup()
        setup.cb = C.sizeof(setup)
        setup.flags = 0x100  # STARTF_USESTDHANDLES
        setup.stdin, setup.stdout, setup.stderr = stdio
        setup.attribute_list = C.cast(buffer, PTR)
        process = ProcessInfo()
        create = _api(kernel, "CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR,
                      PTR, PTR, W.BOOL, W.DWORD, PTR, W.LPCWSTR,
                      C.POINTER(Startup), C.POINTER(ProcessInfo))
        flags = 0x00080000 | 0x08000000 | 0x400  # extended startup, no window, Unicode environment
        entries = [f"{key}={environment[key]}" for key in sorted(environment, key=str.casefold)]
        env = C.create_unicode_buffer("\0".join(entries) + "\0")
        _check(create(argv[0], C.create_unicode_buffer(subprocess.list2cmdline(argv)),
                      None, None, True, flags, env, working_dir, C.byref(setup), C.byref(process)),
               "CreateProcessW")
        cleanup.callback(close, process.thread)
        cleanup.callback(close, process.process)
        wait = _api(kernel, "WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
        if wait(process.process, 0xffffffff) != 0:
            raise C.WinError(C.get_last_error())
        result = W.DWORD()
        get_exit = _api(kernel, "GetExitCodeProcess", W.BOOL, W.HANDLE, C.POINTER(W.DWORD))
        _check(get_exit(process.process, C.byref(result)))
        return result.value
