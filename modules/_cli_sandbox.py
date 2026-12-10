"""Trusted platform launcher. It installs isolation before running the worker."""
import ctypes as C
import os
from pathlib import Path
import sys


def linux_sandbox(workspace: Path, tools: Path):
    """Landlock grants workspace access without exposing the caller's filesystem."""
    kernel = C.CDLL(None, use_errno=True)
    syscall = kernel.syscall
    syscall.restype = C.c_long

    def checked(result):
        if result < 0:
            errno = C.get_errno()
            raise OSError(errno, os.strerror(errno))
        return result

    create_ruleset, add_rule, restrict_self = 444, 445, 446
    version = checked(syscall(create_ruleset, None, 0, 1))  # LANDLOCK_CREATE_RULESET_VERSION
    if version < 3:
        raise OSError("Isolated workers require Linux Landlock ABI 3 or newer")
    handled = (1 << 15) - 1  # Filesystem rights through TRUNCATE.

    class Ruleset(C.Structure):
        _fields_ = [("access", C.c_uint64)]

    class PathRule(C.Structure):
        _pack_ = 1
        _fields_ = [("access", C.c_uint64), ("parent", C.c_int32)]

    rules = Ruleset(handled)
    fd = checked(syscall(create_ruleset, C.byref(rules), C.sizeof(rules), 0))
    try:
        def allow(path, rights):
            if not path.exists():
                return
            parent = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathRule(rights, parent)
                checked(syscall(add_rule, fd, 1, C.byref(rule), 0))
            finally:
                os.close(parent)

        execute, write, read, list_dir = 1, 2, 4, 8
        allow(workspace, handled)
        allow(tools, read | list_dir | execute)
        # The loader, standard runtimes and TLS trust store are system assets.
        for name in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/local/lib", "/lib", "/lib64",
                     "/etc/ssl/certs"):
            allow(Path(name), read | list_dir | execute)
        for name in ("/etc/ld.so.cache", "/etc/hosts", "/etc/resolv.conf", "/dev/urandom"):
            allow(Path(name), read)
        allow(Path("/dev/null"), read | write)
        # Covers Python installed by a CI tool cache or version manager.
        base = Path(sys.base_prefix)
        for path in (base / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}",
                     base / "lib64" / f"python{sys.version_info.major}.{sys.version_info.minor}"):
            allow(path, read | list_dir | execute)
        allow(Path(sys._base_executable).resolve(), read | execute)
        for library in (base / "lib").glob("libpython*.so*"):
            allow(library.resolve(), read | execute)

        checked(kernel.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(syscall(restrict_self, fd, 0))
    finally:
        os.close(fd)


def main():
    identity, workspace, tools, *argv = sys.argv[1:]
    environment = {key.removeprefix("FLOW_ENV_"): value for key, value in os.environ.items()
                   if key.startswith("FLOW_ENV_")}
    try:
        if os.name == "nt":
            from _cli_windows import run
            return run(argv, identity, workspace, environment)
        if identity:
            if sys.platform != "linux":
                raise OSError("Isolated workers require Windows AppContainer or Linux Landlock")
            linux_sandbox(Path(workspace), Path(tools))
        os.execve(argv[0], argv, environment)
    except OSError as error:
        print(f"flow launcher: {error}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
