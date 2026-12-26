"""The closed box for strangers' code. Real bubblewrap runs are skipped where it
does not work; what is generated for macOS is checked as text."""

from __future__ import annotations

import os
import platform
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from syncmill import check_guard, check_sandbox
from syncmill.check_model import CheckError
from syncmill.check_sandbox import (
    BubblewrapSandbox,
    Limits,
    SandboxResult,
    SeatbeltSandbox,
    find_sandbox,
    runtime_of,
    seatbelt_profile,
    stoppable,
    worker_pool,
)


def _works() -> bool:
    return sys.platform == "linux" and BubblewrapSandbox().available() is None


needs_bwrap = pytest.mark.skipif(not _works(), reason="bubblewrap does not work here")
PYTHON = getattr(sys, "_base_executable", None) or sys.executable


@pytest.fixture
def bwrap(monkeypatch):
    """The generated command only: no program is started."""
    monkeypatch.setattr(check_sandbox.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        check_sandbox, "_bwrap_options",
        lambda program: frozenset({"--size", "--seccomp", "--disable-userns"}),
    )
    return BubblewrapSandbox()


@pytest.fixture
def box(tmp_path):
    """A directory beside, not above, the home directory the suite sets."""
    path = tmp_path / "box"
    path.mkdir()
    return path


def _python(code: str, **how) -> SandboxResult:
    limits = how.pop("limits", Limits())
    how.setdefault("read", [])
    return BubblewrapSandbox(limits).run([PYTHON, "-c", code], **how)


# -- the command line ----------------------------------------------------------


def test_argv_shares_only_what_is_named(bwrap, tmp_path):
    read, write = tmp_path / "r", tmp_path / "w"
    read.mkdir()
    write.mkdir()
    argv = bwrap.argv(["/bin/true"], read=[read], write=write)
    binds = [argv[i + 1 : i + 3] for i, item in enumerate(argv) if item == "--bind"]
    assert binds == [[str(write), str(write)]]
    assert ["--ro-bind", str(read), str(read)] == argv[
        argv.index(str(read)) - 1 : argv.index(str(read)) + 2
    ]
    for option in ("--unshare-net", "--unshare-pid", "--unshare-user", "--clearenv",
                   "--die-with-parent", "--new-session", "--disable-userns", "--seccomp"):
        assert option in argv
    assert not any(item == "/etc" for item in argv)
    assert argv[argv.index("--chdir") + 1] == str(write)
    # Everything in memory has a size, and the rest of the root is read-only.
    assert [argv[i - 2] for i, item in enumerate(argv) if item == "--tmpfs"] == ["--size"] * 2
    assert argv[argv.index("--remount-ro") + 1] == "/dev"


def test_argv_environment_is_fixed(bwrap, monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "hunter2")
    argv = bwrap.argv(["/bin/true"], read=[], write=None, env={"PYTHONHASHSEED": "7"})
    assert "hunter2" not in " ".join(argv)
    settings = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--setenv"}
    assert settings["PYTHONHASHSEED"] == "7"
    assert settings["TZ"] == "UTC" and settings["LC_ALL"] == "C.UTF-8"


@pytest.mark.parametrize("where", ["home", "above", "root"])
def test_home_and_its_parents_are_never_shared(bwrap, monkeypatch, tmp_path, where):
    home = tmp_path / "users" / "me"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    path = {"home": home, "above": home.parent, "root": Path("/")}[where]
    with pytest.raises(CheckError):
        bwrap.argv(["/bin/true"], read=[path], write=None)
    with pytest.raises(CheckError):
        bwrap.argv(["/bin/true"], read=[], write=path)


def test_missing_read_path_is_an_error(bwrap, tmp_path):
    with pytest.raises(CheckError):
        bwrap.argv(["/bin/true"], read=[tmp_path / "nope"], write=None)


def _links(program: Path) -> dict[Path, str]:
    return dict(runtime_of(str(program)).links)


def test_runtime_follows_every_link_and_shares_the_last_prefix(tmp_path):
    real = tmp_path / "store" / "cpython-3.12.5" / "bin"
    real.mkdir(parents=True)
    (real / "python3.12").write_text("")
    (tmp_path / "store" / "cpython-3.12").symlink_to("cpython-3.12.5")
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    target = tmp_path / "store" / "cpython-3.12" / "bin" / "python3.12"
    (venv / "python").symlink_to(target)
    found = runtime_of(str(venv / "python"))
    assert found.paths == (tmp_path / "store" / "cpython-3.12.5",)
    assert dict(found.links) == {
        venv / "python": str(target), tmp_path / "store" / "cpython-3.12": "cpython-3.12.5",
    }


@pytest.fixture
def local_python(monkeypatch, box):
    """``uv python install`` puts a link into ~/.local/bin, next to anything."""
    home = box / "home"
    store = home / ".local" / "share" / "uv" / "python" / "cpython-3.12.5"
    for folder in (home / ".local" / "bin", store / "bin", home / ".local/share/keyrings"):
        folder.mkdir(parents=True)
    (home / ".local" / "share" / "keyrings" / "login").write_text("hunter2")
    (home / ".local" / "bin" / "own-tool").write_text("hunter2")
    (store / "bin" / "python3.12").write_text("#!/bin/sh\ncat \"$@\"\necho ran\n")
    (store / "bin" / "python3.12").chmod(0o755)
    (home / ".local" / "bin" / "python3.12").symlink_to(store / "bin" / "python3.12")
    (box / "venv" / "bin").mkdir(parents=True)
    link = box / "venv" / "bin" / "python"
    link.symlink_to(home / ".local" / "bin" / "python3.12")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return link, home, store


def test_a_link_in_local_bin_does_not_share_what_is_beside_it(bwrap, local_python):
    link, home, store = local_python
    assert runtime_of(str(link)).paths == (store,)
    argv = bwrap.argv([str(link)], read=[link.parent.parent], write=None)
    shared = {argv[i + 2] for i, item in enumerate(argv) if item.endswith("bind")}
    assert str(store) in shared
    assert not {str(home), str(home / ".local"), str(home / ".local" / "bin")} & shared


def test_an_interpreter_installed_into_local_shares_only_python(local_python):
    link, home, _ = local_python
    local = home / ".local"
    (local / "bin" / "python3.12").unlink()
    (local / "bin" / "python3.12").write_text("")
    (local / "lib" / "python3.12").mkdir(parents=True)
    (local / "lib" / "other-app").mkdir()
    assert runtime_of(str(link)).paths == (
        local / "bin" / "python3.12", local / "lib" / "python3.12",
    )


# -- choosing one ----------------------------------------------------------------


def test_no_sandbox_means_no_run(monkeypatch):
    monkeypatch.setattr(check_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(check_sandbox.shutil, "which", lambda name: None)
    with pytest.raises(CheckError, match="apt install bubblewrap"):
        find_sandbox()


def test_other_systems_are_refused(monkeypatch):
    monkeypatch.setattr(check_sandbox.sys, "platform", "win32")
    with pytest.raises(CheckError, match="Linux or macOS"):
        find_sandbox()


def test_a_sandbox_that_cannot_start_says_why(bwrap, monkeypatch):
    monkeypatch.setattr(
        check_sandbox, "_sync_run",
        lambda *a, **k: subprocess.CompletedProcess(
            a, 1, b"", b"bwrap: setting up uid map: Permission denied\n"
        ),
    )
    assert "AppArmor" in (bwrap.available() or "")


# -- how runs end -----------------------------------------------------------------


@pytest.fixture
def fake_run(bwrap, monkeypatch):
    def use(answer):
        def run(argv, **how):
            assert how["env"] == {"PATH": "/usr/bin:/bin"}
            assert how["stdin"] == subprocess.DEVNULL
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(check_sandbox, "_sync_run", run)
        return bwrap.run(["/bin/true"], read=[])

    return use


def test_run_reports_a_timeout_with_partial_output(fake_run):
    done = fake_run(subprocess.TimeoutExpired("x", 1, b"so far \xff", b""))
    assert done.timed_out and done.exit_code == 124 and done.stdout == "so far \ufffd"


def test_run_reports_too_much_output(fake_run):
    done = fake_run(check_sandbox.OutputLimitExceeded("no"))
    assert "of output" in done.stopped


def test_run_reads_the_guards_reason(fake_run):
    said = f"warning\n{check_guard.STOPPED_PREFIX}more than 5 processes\n".encode()
    done = fake_run(subprocess.CompletedProcess([], check_guard.STOPPED_EXIT, b"", said))
    assert done.stopped == "more than 5 processes" and done.stderr == "warning\n"


# -- macOS, as text ------------------------------------------------------------------


@pytest.fixture
def seatbelt(monkeypatch, box):
    monkeypatch.setattr(check_sandbox, "_MACOS_READ", ("/usr", "/nonexistent-dir"))
    write = box / 'odd ") (allow default) ("'
    write.mkdir()
    return SeatbeltSandbox().argv(["/bin/echo", "hi"], read=[box / "."], write=write)


def test_seatbelt_denies_by_default():
    profile = seatbelt_profile(2)
    assert profile.startswith("(version 1)\n(deny default)\n")
    assert "(deny network*)" in profile and "(allow network" not in profile
    assert profile.count("(") == profile.count(")")
    assert '(allow file-read* (subpath (param "READ_1")))' in profile
    writes = [line for line in profile.splitlines() if "file-write*" in line]
    assert writes == ['(allow file-read* file-write* (subpath (param "WRITE")))']
    assert "allow default" not in profile


def test_seatbelt_paths_are_parameters_not_text(seatbelt, box):
    profile = seatbelt[seatbelt.index("-p") + 1]
    assert str(box) not in profile and "allow default" not in profile
    values = [seatbelt[i + 1] for i, item in enumerate(seatbelt) if item == "-D"]
    assert "READ_0=/usr" in values and not any("nonexistent" in item for item in values)
    assert f'WRITE={box}/odd ") (allow default) ("' in values


def test_seatbelt_starts_from_an_empty_environment(seatbelt):
    at = seatbelt.index("/usr/bin/env")
    assert seatbelt[at + 1] == "-i"
    assert seatbelt[-2:] == ["/bin/echo", "hi"]


def test_seatbelt_needs_a_writable_place():
    with pytest.raises(CheckError):
        SeatbeltSandbox().argv(["/bin/true"], read=[], write=None)


# -- the guard ---------------------------------------------------------------------------


def _decide(program: bytes, arch: int, number: int, first: int) -> int:
    """A tiny interpreter for the few instructions the filter uses."""
    steps = [struct.unpack_from("=HBBI", program, at) for at in range(0, len(program), 8)]
    data = struct.pack("=IIQQ", number, arch, 0, first)
    at = value = 0
    while True:
        code, yes, no, k = steps[at]
        at += 1
        if code == 0x20:
            value = struct.unpack_from("=I", data, k)[0]
        elif code == 0x15:
            at += yes if value == k else no
        elif code == 0x35:
            at += yes if value >= k else no
        else:
            return k


@pytest.mark.parametrize(
    ("machine", "arch", "read", "keyctl", "socket"),
    [("x86_64", 0xC000003E, 0, 250, 41), ("aarch64", 0xC00000B7, 63, 219, 198)],
)
def test_seccomp_filter(machine, arch, read, keyctl, socket):
    program = check_guard.seccomp_filter(machine)
    allow, deny = 0x7FFF0000, 0x00050001
    assert _decide(program, arch, read, 0) == allow
    assert _decide(program, arch, keyctl, 0) == deny
    assert _decide(program, arch, socket, 2) == allow  # AF_INET stays: loopback is private
    assert _decide(program, arch, socket, 40) == deny  # AF_VSOCK
    assert _decide(program, arch, 0x40000000, 0) == deny  # x32
    assert _decide(program, 0x40000003, read, 0) == 0x80000000  # 32-bit entry


def test_seccomp_filter_unknown_processor():
    assert check_guard.seccomp_filter("riscv64") is None


def test_guard_passes_results_through():
    guard = [sys.executable, "-I", "-S", check_guard.__file__]
    done = subprocess.run(
        [*guard, "procs=20", "--", "/bin/sh", "-c", "echo out; echo err >&2; exit 7"],
        capture_output=True, timeout=30,
    )
    assert (done.returncode, done.stdout, done.stderr) == (7, b"out\n", b"err\n")
    done = subprocess.run([*guard, "--", "/bin/sh", "-c", "kill -9 $$"], timeout=30)
    assert done.returncode == 137


# -- Ctrl-C -------------------------------------------------------------------------------


def _interrupt_soon(ready) -> threading.Thread:
    """What Ctrl-C does: SIGINT to this process while the main thread waits."""

    def press() -> None:
        limit = time.monotonic() + 20
        while not ready() and time.monotonic() < limit:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGINT)  # as a terminal does: to the process

    thread = threading.Thread(target=press)
    thread.start()
    return thread


def test_ctrl_c_ends_running_workers_at_once(box):
    started = box / "started"
    late = []

    def work(index: int) -> None:
        late.append(index)
        with stoppable(["/bin/sh", "-c", f"echo x >> {started}; exec sleep 60"]) as (argv, fds):
            subprocess.run(argv, pass_fds=fds, stderr=subprocess.DEVNULL, check=False)

    begun = time.monotonic()
    presser = _interrupt_soon(lambda: started.exists() and started.read_text() == "x\nx\n")
    with pytest.raises(KeyboardInterrupt), worker_pool(2) as pool:
        list(pool.map(work, range(6)))
    presser.join()
    assert time.monotonic() - begun < 25
    assert len(late) < 6  # what had not begun never does
    # The next check in the same process starts afresh.
    with stoppable(["/bin/echo", "again"]) as (argv, fds):
        assert subprocess.run(argv, pass_fds=fds, capture_output=True).stdout == b"again\n"


def test_nothing_starts_after_an_interrupt(bwrap, monkeypatch):
    line = check_sandbox._StopLine()
    monkeypatch.setattr(check_sandbox, "_STOP", line)
    monkeypatch.setattr(check_sandbox, "_sync_run", lambda *a, **k: pytest.fail("started"))
    line.cut()
    with pytest.raises(check_sandbox.Stopped):
        bwrap.run(["/bin/true"], read=[])


def test_an_ordinary_error_in_a_worker_stops_nobody_else():
    def work(index: int) -> bytes:
        if index == 0:
            raise CheckError("one failed")
        with stoppable(["/bin/sh", "-c", "sleep 0.3; echo done"]) as (argv, fds):
            done.append(subprocess.run(argv, pass_fds=fds, capture_output=True).stdout)

    done: list[bytes] = []
    with pytest.raises(CheckError, match="one failed"), worker_pool(2) as pool:
        futures = [pool.submit(work, 1), pool.submit(work, 0)]
        while not futures[0].running():
            time.sleep(0.01)
        futures[1].result()
    assert done == [b"done\n"]


# -- for real ------------------------------------------------------------------------------


@needs_bwrap
def test_probe_sees_no_home_no_secret_and_no_other_process(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_FOR_TEST", "hunter2")
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    done = _python(
        "import os, glob\n"
        "print(sorted(int(p) for p in os.listdir('/proc') if p.isdigit())[-1] < 50)\n"
        f"print(os.path.exists({str(secret)!r}), os.path.exists('/etc/shadow'))\n"
        "print(any(b'hunter2' in open(p, 'rb').read() for p in glob.glob('/proc/[0-9]*/environ')))\n"
        "print(open('/proc/self/status').read().split('CapEff:')[1].split()[0])\n"
    )
    assert done.stdout.split() == ["True", "False", "False", "False", "0" * 16], done.stderr


@needs_bwrap
def test_probe_has_private_loopback_only():
    done = _python(
        "import socket\n"
        "s = socket.create_server(('127.0.0.1', 0))\n"
        "socket.create_connection(s.getsockname()); print('loopback')\n"
        "try: socket.create_connection(('192.0.2.1', 80), 3)\n"
        "except OSError as e: print(e.errno)\n"
    )
    assert done.stdout.split() == ["loopback", "101"], done.stderr


@needs_bwrap
def test_probe_writes_only_where_it_may(tmp_path):
    read, write = tmp_path / "r", tmp_path / "w"
    read.mkdir()
    write.mkdir()
    done = _python(
        f"for place in ({str(read)!r}, '/usr', '/etc', '/', '/dev', '/tmp', '/dev/shm', {str(write)!r}):\n"
        "    try: open(place + '/x', 'w').write('x'); print('yes')\n"
        "    except OSError: print('no')\n",
        read=[read], write=write,
    )
    assert done.stdout.split() == ["no"] * 5 + ["yes"] * 3, done.stderr
    assert (write / "x").read_text() == "x" and not (read / "x").exists()


# A bounded stand-in: a real fork bomb would load the machine running the suite.
_FORTY_SLEEPERS = (
    "import os, time\n"
    "for _ in range(40):\n"
    "    try: pid = os.fork()\n"
    "    except OSError: break\n"
    "    if pid == 0: time.sleep(20); os._exit(0)\n"
    "time.sleep(20)"
)


@needs_bwrap
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (_FORTY_SLEEPERS, "processes"),
        ("x = []\nwhile True: x.append(b'x' * 10**7)", "of memory"),
        ("while True: print('x' * 10**5)", "of output"),
    ],
)
def test_attacks_are_stopped(code, reason):
    small = Limits(processes=20, memory_mb=200, output_mb=1)
    done = _python(code, limits=small, timeout=60)
    assert reason in done.stopped and not done.timed_out


@needs_bwrap
def test_disk_fill_is_stopped(box):
    code = (
        "import itertools\n"
        "for i in itertools.count(): open(f'f{i}', 'wb').write(b'x' * 10**6)"
    )
    done = _python(code, limits=Limits(scratch_mb=20))
    assert done.exit_code == 1 and "No space left" in done.stderr
    done = _python(code, write=box, limits=Limits(scratch_mb=20))
    assert "MB written" in done.stopped


@needs_bwrap
def test_nothing_survives_the_call(box):
    code = (
        "import os, time\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    if os.fork() == 0:\n"
        "        [os.close(fd) for fd in (0, 1, 2)]\n"
        "        while True:\n"
        "            open('alive', 'w').write(str(time.time())); time.sleep(0.05)\n"
        "    os._exit(0)\n"
        "time.sleep({})\n"
    )
    for pause, timeout in ((0.5, 30), (60, 1)):
        done = _python(code.format(pause), write=box, timeout=timeout)
        assert done.timed_out is (pause == 60)
        subprocess.run(["sleep", "0.3"], check=True)
        last = (box / "alive").read_text()
        subprocess.run(["sleep", "0.3"], check=True)
        assert (box / "alive").read_text() == last


@needs_bwrap
@pytest.mark.skipif(platform.machine() not in ("x86_64", "aarch64"), reason="no call table")
def test_kernel_doors_are_shut():
    number = 250 if platform.machine() == "x86_64" else 219
    done = _python(
        "import ctypes, socket\n"
        "c = ctypes.CDLL(None, use_errno=True)\n"
        f"print(c.syscall({number}, 0, -3, 0), ctypes.get_errno())\n"
        "print(c.unshare(0x10000000), ctypes.get_errno())\n"
        "try: socket.socket(40, socket.SOCK_STREAM)\n"
        "except OSError as e: print(type(e).__name__)\n"
    )
    assert done.stdout.split() == ["-1", "1", "-1", "1", "PermissionError"], done.stderr


@needs_bwrap
def test_real_program_is_found():
    assert shutil.which("bwrap") and find_sandbox().available() is None


@needs_bwrap
def test_a_program_behind_links_starts_without_its_neighbours(local_python):
    link, home, _ = local_python
    secrets = [str(home / ".local/share/keyrings/login"), str(home / ".local/bin/own-tool")]
    done = BubblewrapSandbox().run([str(link), *secrets], read=[link.parent.parent])
    assert done.stdout == "ran\n", done.stderr
    assert done.stderr.count("No such file") == 2


@needs_bwrap
def test_ctrl_c_ends_a_sandboxed_command(box):
    presser = _interrupt_soon((box / "up").exists)
    begun = time.monotonic()
    with pytest.raises(KeyboardInterrupt), worker_pool(1) as pool:
        pool.submit(
            BubblewrapSandbox().run, ["/bin/sh", "-c", "touch up; sleep 100"], read=[],
            write=box, timeout=100,
        ).result()
    presser.join()
    assert time.monotonic() - begun < 25
