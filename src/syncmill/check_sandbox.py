"""Closed box for running strangers' code (``syncmill check``).

Everything the checker executes from a downloaded or proposed version - probes,
the packages they import, build scripts, the project's own tests - runs through
``Sandbox``. The code inside is assumed hostile. It gets:

- the system's programs and libraries, plus the paths named in ``read``, all
  read-only, and one writable place;
- no home directory, no other process, no network, no environment beyond a
  small fixed set, no terminal;
- limits on processes, memory, file size, written bytes, output and time, and
  its whole process tree is gone when the call returns.

Linux uses bubblewrap, macOS the system's ``sandbox-exec``. There is no
unprotected fallback: without a working sandbox the check refuses to run.
``check_guard`` is the small watcher process both share.

What stays open: the kernel itself (a kernel exploit escapes any such box),
timing and load, and facts about the machine under ``/proc``. On macOS there is
no process or network namespace, so loopback is refused rather than private, and
a process that detaches itself outlives the call (still inside the sandbox).
"""

from __future__ import annotations

import functools
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from . import check_guard
from .agents import OutputLimitExceeded, _sync_run
from .check_model import CheckError

_MB = 2**20
_SCRATCH = "/tmp"  # inside the sandbox; an empty in-memory directory there
_HOME = "/tmp/home"

# System files a program may need to start. Deliberately not all of /etc: as
# root the sandbox could otherwise read shadow files and private keys.
_LINUX_ETC = (
    "/etc/alternatives", "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d",
    "/etc/ssl/certs", "/etc/ssl/openssl.cnf", "/etc/pki/tls/certs",
    "/etc/pki/ca-trust/extracted", "/etc/mime.types", "/etc/fonts",
    "/etc/crypto-policies",
)
_MACOS_READ = (
    "/usr/lib", "/usr/bin", "/usr/sbin", "/usr/libexec", "/usr/share", "/bin", "/sbin",
    "/System", "/Library/Frameworks", "/Library/Developer", "/Library/Apple",
    "/private/var/db/dyld", "/private/var/db/timezone", "/private/etc/ssl",
    *(
        f"{brew}/{part}"
        for brew in ("/opt/homebrew", "/usr/local")
        for part in ("bin", "lib", "opt", "share", "Cellar", "Frameworks")
    ),
)


# -- stopping everything ----------------------------------------------------


class Stopped(CheckError):
    """The person interrupted the check while this was waiting."""


class _StopLine:
    """A pipe every started command watches; closing our end stops them all.

    Threads cannot be interrupted, so Ctrl-C would otherwise wait for whatever
    their commands still have to do, which can be many minutes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ends = os.pipe()  # neither end is inherited unless asked
        self._cut = False

    def reader(self) -> int:
        """A copy of the reading end; the caller closes it."""
        with self._lock:
            if self._cut:
                raise Stopped("The check was interrupted.")
            return os.dup(self._ends[0])

    def cut(self) -> None:
        with self._lock:
            if not self._cut:
                self._cut = True
                os.close(self._ends[1])

    def renew(self) -> None:
        with self._lock:
            if self._cut:
                os.close(self._ends[0])
                self._ends, self._cut = os.pipe(), False

    @property
    def is_cut(self) -> bool:
        return self._cut


_STOP = _StopLine()


def refuse_when_stopped() -> None:
    """For long work without a command of its own, such as a download."""
    if _STOP.is_cut:
        raise Stopped("The check was interrupted.")


@contextmanager
def stoppable(
    command: Sequence[str], settings: Sequence[str] = ("env=keep",)
) -> Iterator[tuple[list[str], tuple[int, ...]]]:
    """(argv, ``pass_fds``) for ``command`` under the guard, ending with the check."""
    reader = _STOP.reader()
    try:
        yield _guard([*settings, f"stop_fd={reader}"], command), (reader,)
    finally:
        os.close(reader)


@contextmanager
def worker_pool(jobs: int) -> Iterator[ThreadPoolExecutor]:
    """Threads that start sandboxed commands, and end soon after Ctrl-C.

    An interrupt stops every command running anywhere in this process; an
    ordinary error only drops the work not yet started.
    """
    pool = ThreadPoolExecutor(max(jobs, 1))
    try:
        yield pool
    except Exception:
        pool.shutdown(cancel_futures=True)
        raise
    except BaseException:
        _STOP.cut()
        try:
            pool.shutdown(cancel_futures=True)
        finally:
            _STOP.renew()
        raise
    pool.shutdown()


def _guard(settings: Sequence[str], command: Sequence[str]) -> list[str]:
    guard = os.path.abspath(check_guard.__file__)
    return [sys.executable, "-I", "-S", guard, *settings, "--", *command]


@dataclass(frozen=True)
class Limits:
    """Ceilings for one command. Generous for a probe, small for an attack."""

    processes: int = 128
    memory_mb: int = 2048  # resident, whole tree
    address_space_mb: int = 8192  # per process; some runtimes reserve a lot
    file_mb: int = 256  # one file
    scratch_mb: int = 512  # everything written
    output_mb: int = 8


@dataclass(frozen=True)
class SandboxResult:
    """How a command ended. Anything it did wrong is in here, never raised."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    stopped: str = ""  # which limit ended the run, "" when none did
    seconds: float = 0.0


def fixed_environment(path_first: str = "") -> dict[str, str]:
    """The whole environment of a sandboxed command, equal on every machine."""
    return {
        "PATH": ":".join(filter(None, [path_first, "/usr/local/bin:/usr/bin:/bin"])),
        "HOME": _HOME,
        "TMPDIR": _SCRATCH,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "TERM": "dumb",
        "COLUMNS": "80",
        "LINES": "24",
        "USER": "check",
        "LOGNAME": "check",
        "PYTHONHASHSEED": "0",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHON_COLORS": "0",
    }


def _is_broad(path: Path) -> bool:
    """True for a directory whose sharing would hand over the home directory."""
    home = Path(os.path.realpath(Path.home()))
    real = Path(os.path.realpath(path))
    return real == Path("/") or real == home or real in home.parents


@dataclass(frozen=True)
class Runtime:
    """What a program needs besides the system's files and ``read``."""

    links: tuple[tuple[Path, str], ...]  # (link, what it says), recreated as is
    paths: tuple[Path, ...]  # real files and directories


_SYSTEM_TOPS = ("usr", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "etc", "nix")


def runtime_of(program: str) -> Runtime:
    """Follow ``program`` to the real interpreter, one path component at a time.

    Links on the way are passed on as links: what lies beside them, in
    ~/.local/bin for one, is nobody's business. Only where the interpreter really
    lives is shared.
    """
    links: list[tuple[Path, str]] = []
    here, rest = Path("/"), list(Path(os.path.abspath(program)).parts[1:])
    for _ in range(1000):
        if not rest:
            break
        part = rest.pop(0)
        if part == "..":
            here = here.parent
            continue
        step = here / part
        if not step.is_symlink():
            here = step
            continue
        target = os.readlink(step)
        if step.parts[1] not in _SYSTEM_TOPS:
            links.append((step, target))
        if os.path.isabs(target):
            here = Path("/")
        rest[:0] = [item for item in Path(target).parts if item != "/"]
        if len(links) > 40:
            break
    if not links or not here.is_file() or here.parts[1] in _SYSTEM_TOPS:
        return Runtime(tuple(dict.fromkeys(links)), ())
    prefix = here.parent.parent
    # An interpreter installed straight into ~/.local or the home directory
    # shares its prefix with everything else kept there.
    if _is_broad(prefix) or prefix == Path(os.path.realpath(Path.home())) / ".local":
        found = [
            here, *prefix.glob("lib/python3*"), *prefix.glob("lib/libpython3*"),
            *prefix.glob("include/python3*"),
        ]
    else:
        found = [prefix]
    return Runtime(tuple(dict.fromkeys(links)), tuple(found))


class Sandbox:
    """Shared behaviour; ``find_sandbox`` returns the one for this system."""

    def __init__(self, limits: Limits | None = None):
        self.limits = limits or Limits()

    def with_limits(self, **changes: int) -> Sandbox:
        """The same sandbox with some ceilings changed (for builds, say)."""
        return type(self)(replace(self.limits, **changes))

    def available(self) -> str | None:
        """Why this sandbox cannot be used here, or None when it can."""
        raise NotImplementedError

    def argv(
        self, cmd: Sequence[str], *, read: Sequence[Path], write: Path | None,
        cwd: Path | None = None, env: Mapping[str, str] | None = None,
    ) -> list[str]:
        """``cmd`` wrapped so it sees ``read`` (read-only) and ``write`` only.

        ``write=None`` gives a private scratch directory that disappears with
        the command; ``cwd`` defaults to the writable place. ``env`` is added to
        the fixed environment. ``run`` is the better entry: it also bounds time
        and output.
        """
        raise NotImplementedError

    def run(
        self, cmd: Sequence[str], *, read: Sequence[Path], write: Path | None = None,
        cwd: Path | None = None, env: Mapping[str, str] | None = None,
        timeout: int = 60,
    ) -> SandboxResult:
        """Run ``cmd`` to its end; never raises for what the command does."""
        argv = self.argv(cmd, read=read, write=write, cwd=cwd, env=env)
        started = time.monotonic()

        def result(code: int, out: object, err: object, **how: object) -> SandboxResult:
            return SandboxResult(
                code, _text(out), _text(err), seconds=time.monotonic() - started, **how
            )

        reader = _STOP.reader()
        argv.insert(argv.index("--"), f"stop_fd={reader}")
        try:
            done = _sync_run(
                argv, timeout=timeout, output_max_bytes=self.limits.output_mb * _MB,
                stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"}, cwd="/",
                start_new_session=True, pass_fds=(reader,),
            )
        except subprocess.TimeoutExpired as exc:
            return result(124, exc.output, exc.stderr, timed_out=True)
        except OutputLimitExceeded:
            reason = f"more than {self.limits.output_mb} MB of output"
            return result(check_guard.STOPPED_EXIT, b"", reason, stopped=reason)
        except OSError as exc:
            raise CheckError(f"Cannot start the sandbox: {exc}") from exc
        finally:
            os.close(reader)
        # Its answer is not the command's: never let it count as an outcome.
        refuse_when_stopped()
        stderr, stopped = _text(done.stderr), ""
        if done.returncode == check_guard.STOPPED_EXIT:
            stderr, mark, tail = stderr.rpartition(check_guard.STOPPED_PREFIX)
            stopped = tail.strip() if mark else ""
            stderr = stderr if mark else tail
        return result(done.returncode, done.stdout, stderr, stopped=stopped)

    def _guarded(self, argv: list[str], write: Path | None) -> list[str]:
        limits = self.limits
        settings = [
            f"procs={limits.processes}", f"rss={limits.memory_mb * _MB}",
            f"as={limits.address_space_mb * _MB}", f"fsize={limits.file_mb * _MB}",
        ]
        if write is not None:
            settings += [f"disk={limits.scratch_mb * _MB}", f"disk_path={write}"]
        return _guard(settings, argv)


def _text(raw: object) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw if isinstance(raw, str) else ""


def _shared(paths: Sequence[Path]) -> list[tuple[str, str]]:
    """(real path, path to show it at) for everything readable, parents first."""
    pairs: dict[str, str] = {}
    for path in paths:
        if not path.exists():
            raise CheckError(f"Cannot share a missing path with the sandbox: {path}")
        if _is_broad(path):
            raise CheckError(f"Refusing to share {path} with the sandbox.")
        real = os.path.realpath(path)
        pairs[os.path.abspath(path)] = real
        pairs[real] = real
    return sorted(((real, shown) for shown, real in pairs.items()), key=lambda p: p[1])


def _limit_processes(count: int, cmd: Sequence[str]) -> list[str]:
    """``cmd`` started with a process limit; the shells disagree on the letter."""
    script = (
        f'(ulimit -u {count}) 2>/dev/null && ulimit -u {count} '
        f'|| ulimit -p {count} 2>/dev/null; exec "$@"'
    )
    return ["/bin/sh", "-c", script, "sh", *cmd]


# -- Linux ------------------------------------------------------------------


@functools.lru_cache(maxsize=4)
def _bwrap_options(program: str) -> frozenset[str]:
    """Options this bubblewrap knows; distributions ship very different ages."""
    try:
        done = _sync_run([program, "--help"], timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(re.findall(r"--[a-z0-9-]+", _text(done.stdout) + _text(done.stderr)))


def _own_process_count() -> bool:
    """Whether the kernel counts processes per user namespace (Linux 5.14+).

    Before that the limit counts everything the person runs, so a browser with
    many tabs would make every probe fail; the guard's count remains.
    """
    numbers = re.findall(r"\d+", platform.release())
    return tuple(int(item) for item in numbers[:2]) >= (5, 14)


class BubblewrapSandbox(Sandbox):
    def available(self) -> str | None:
        program = shutil.which("bwrap")
        if program is None:
            return (
                "bubblewrap is not installed. Install it with your package manager, "
                "for example: sudo apt install bubblewrap"
            )
        probe = _sync_run_quiet(self.argv(["/bin/sh", "-c", "exit 0"], read=[], write=None))
        if probe is None:
            return None
        hint = ""
        if re.search(r"uid map|user namespace|namespace", probe):
            hint = (
                " This system does not let bubblewrap create user namespaces "
                "(on Ubuntu, an AppArmor profile for bwrap allows it; in a container, "
                "the container must)."
            )
        return f"bubblewrap does not work here: {probe or 'unknown reason'}.{hint}"

    def argv(
        self, cmd: Sequence[str], *, read: Sequence[Path], write: Path | None,
        cwd: Path | None = None, env: Mapping[str, str] | None = None,
    ) -> list[str]:
        program = shutil.which("bwrap")
        if program is None:
            raise CheckError(self.available() or "bubblewrap is missing.")
        known = _bwrap_options(program)
        size = str(self.limits.scratch_mb * _MB)

        def memory_dir(path: str) -> list[str]:
            return [*(["--size", size] if "--size" in known else []), "--tmpfs", path]

        args = [
            program, "--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc",
            "--unshare-uts", "--unshare-cgroup-try", "--hostname", "check",
            "--uid", "1000", "--gid", "1000", "--cap-drop", "ALL",
            "--die-with-parent", "--new-session",
        ]
        if "--disable-userns" in known:
            args += ["--disable-userns"]
        if "--seccomp" in known:
            args += ["--seccomp", check_guard.SECCOMP_MARK]
        args += ["--ro-bind", "/usr", "/usr"]
        for name in ("bin", "sbin", "lib", "lib32", "lib64", "libx32"):
            top = Path("/", name)
            if top.is_symlink():
                args += ["--symlink", os.readlink(top), str(top)]
            elif top.is_dir():
                args += ["--ro-bind", str(top), str(top)]
        for path in _LINUX_ETC:
            args += ["--ro-bind-try", path, path]
        if Path("/nix/store").is_dir():
            args += ["--ro-bind", "/nix/store", "/nix/store"]
        args += ["--proc", "/proc", "--dev", "/dev", *memory_dir("/dev/shm")]
        args += [*memory_dir(_SCRATCH), "--dir", _HOME]
        runtime = runtime_of(cmd[0])
        for link, target in runtime.links:
            args += ["--symlink", target, str(link)]
        through = {link for link, _ in runtime.links}
        for real, shown in _shared([*read, *runtime.paths]):
            if real == shown or not through & {Path(shown), *Path(shown).parents}:
                args += ["--ro-bind", real, shown]
        if write is not None:
            _refuse_broad(write)
            args += ["--bind", os.path.realpath(write), os.path.abspath(write)]
        # The root and /dev are in-memory too, and have no size of their own.
        args += ["--remount-ro", "/dev", "--remount-ro", "/"]
        args += ["--chdir", os.path.abspath(cwd or write or _SCRATCH), "--clearenv"]
        first = str(Path(cmd[0]).parent) if os.path.isabs(cmd[0]) else ""
        for key, value in {**fixed_environment(first), **(env or {})}.items():
            args += ["--setenv", key, value]
        limited = (
            _limit_processes(self.limits.processes * 2, cmd)
            if _own_process_count() else list(cmd)
        )
        return self._guarded([*args, "--", *limited], write)


def _refuse_broad(path: Path) -> None:
    if not path.is_dir() or _is_broad(path):
        raise CheckError(f"Refusing to let the sandbox write to {path}.")


def _sync_run_quiet(argv: list[str]) -> str | None:
    """None when ``argv`` succeeds, else the last line it complained with."""
    try:
        done = _sync_run(argv, timeout=20, stdin=subprocess.DEVNULL, cwd="/")
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    if done.returncode == 0:
        return None
    lines = (_text(done.stderr) + _text(done.stdout)).strip().splitlines()
    return lines[-1].strip().rstrip(".") if lines else f"exit code {done.returncode}"


# -- macOS ------------------------------------------------------------------

# Paths come in as parameters (-D), never pasted into the text, so no directory
# name can add a rule.
_SEATBELT_BASE = """\
(version 1)
(deny default)
(allow process-exec)
(allow process-fork)
(allow signal (target same-sandbox))
(allow process-info* (target same-sandbox))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read* (literal "/"))
(allow file-read* file-write-data file-ioctl
  (literal "/dev/null") (literal "/dev/zero") (literal "/dev/random")
  (literal "/dev/urandom") (literal "/dev/dtracehelper"))
(allow file-read* file-write-data (subpath "/dev/fd"))
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))
(allow ipc-posix-sem)
(deny network*)
"""


def seatbelt_profile(readable: int) -> str:
    """The sandbox-exec profile for ``readable`` numbered read parameters."""
    lines = [_SEATBELT_BASE.rstrip()]
    lines += [f'(allow file-read* (subpath (param "READ_{i}")))' for i in range(readable)]
    lines.append('(allow file-read* file-write* (subpath (param "WRITE")))')
    return "\n".join(lines) + "\n"


class SeatbeltSandbox(Sandbox):
    program = "/usr/bin/sandbox-exec"

    def available(self) -> str | None:
        if not os.access(self.program, os.X_OK):
            return f"{self.program} is missing from this macOS."
        with tempfile.TemporaryDirectory(prefix="syncmill-check-") as scratch:
            problem = _sync_run_quiet(
                self.argv(["/bin/sh", "-c", "exit 0"], read=[], write=Path(scratch))
            )
        return None if problem is None else f"sandbox-exec does not work here: {problem}."

    def argv(
        self, cmd: Sequence[str], *, read: Sequence[Path], write: Path | None,
        cwd: Path | None = None, env: Mapping[str, str] | None = None,
    ) -> list[str]:
        if write is None:
            raise CheckError("On macOS a sandboxed command needs a writable directory.")
        _refuse_broad(write)
        # Rules match real paths: /tmp and /var are links to /private/... here.
        place = os.path.realpath(write)
        shared = [real for real, _ in _shared([*read, *runtime_of(cmd[0]).paths])]
        readable = list(dict.fromkeys([
            *(path for path in _MACOS_READ if os.path.exists(path)), *shared,
        ]))
        args = [self.program, "-p", seatbelt_profile(len(readable))]
        for index, path in enumerate(readable):
            args += ["-D", f"READ_{index}={path}"]
        args += ["-D", f"WRITE={place}"]
        first = str(Path(cmd[0]).parent) if os.path.isabs(cmd[0]) else ""
        values = {
            **fixed_environment(first), "HOME": place, "TMPDIR": place, **(env or {}),
        }
        start = os.path.realpath(cwd or place)
        inside = ["/bin/sh", "-c", 'cd "$0" && exec "$@"', start, *cmd]
        settings = [f"{key}={value}" for key, value in values.items()]
        # The process limit counts everything the person runs, so only the guard
        # counts here.
        return self._guarded([*args, "/usr/bin/env", "-i", *settings, *inside], write)

    def run(
        self, cmd: Sequence[str], *, read: Sequence[Path], write: Path | None = None,
        cwd: Path | None = None, env: Mapping[str, str] | None = None,
        timeout: int = 60,
    ) -> SandboxResult:
        if write is not None:
            return super().run(
                cmd, read=read, write=write, cwd=cwd, env=env, timeout=timeout
            )
        with tempfile.TemporaryDirectory(prefix="syncmill-check-") as scratch:
            return super().run(
                cmd, read=read, write=Path(scratch), cwd=cwd, env=env, timeout=timeout
            )


def find_sandbox() -> Sandbox:
    """The working sandbox of this system; ``CheckError`` says what is missing."""
    sandbox: Sandbox
    if sys.platform == "darwin":
        sandbox = SeatbeltSandbox()
    elif sys.platform == "linux":
        sandbox = BubblewrapSandbox()
    else:
        raise CheckError("Checking code needs Linux or macOS.")
    problem = sandbox.available()
    if problem:
        raise CheckError(f"No safe place to run downloaded code: {problem}")
    return sandbox
