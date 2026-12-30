"""Watcher process around one sandboxed command (``syncmill check``).

``check_sandbox`` starts this file by path with ``python -I -S``, so it may
import the standard library only, and nothing from syncmill. It exists because
three limits cannot be set on a command from outside in any other portable way:

- the kernel's per-user process limit does not apply to root, and memory limits
  are per process, so a fork bomb is only stopped by counting the whole tree;
- a full disk is the sum of many files, each below the file size limit;
- the command must die with syncmill, even when syncmill is killed outright, and
  when the person presses Ctrl-C while a worker thread waits for it.

``stop_fd`` is the reading end of a pipe syncmill holds: its end of file means
stop, whether syncmill closed it or is gone. ``env=keep`` passes our environment
on; only for programs of the person's own, such as uv.

Usage: check_guard.py KEY=VALUE... -- COMMAND...   (keys: see ``_KEYS``)
"""

from __future__ import annotations

import os
import resource
import select
import signal
import struct
import sys
import time

STOPPED_EXIT = 125
STOPPED_PREFIX = "syncmill-check: stopped: "
SECCOMP_MARK = "@SECCOMP@"
_KEYS = {"procs", "rss", "as", "fsize", "cpu", "disk", "disk_path", "stop_fd", "env"}
_POLL_SECONDS = 0.1
# The kernel exempts root from the process limit, so there the watcher alone
# stands between a fork bomb (thousands of processes a second) and the machine.
_ROOT_POLL_SECONDS = 0.01
_DISK_SECONDS = 0.5  # between two walks of the writable directory

# Calls no Python package needs and an attacker likes: kernel keyrings (the
# user's own keys are reachable through them), kernel interfaces with a long
# record of local root holes, and anything that changes mounts or namespaces.
# number on x86_64, number on aarch64
_DENIED_CALLS = {
    "ptrace": (101, 117),
    "add_key": (248, 217),
    "request_key": (249, 218),
    "keyctl": (250, 219),
    "perf_event_open": (298, 241),
    "bpf": (321, 280),
    "userfaultfd": (323, 282),
    "io_uring_setup": (425, 425),
    "io_uring_enter": (426, 426),
    "io_uring_register": (427, 427),
    "kexec_load": (246, 104),
    "init_module": (175, 105),
    "finit_module": (313, 273),
    "mount": (165, 40),
    "umount2": (166, 39),
    "pivot_root": (155, 41),
    "setns": (308, 268),
    "unshare": (272, 97),
    "open_by_handle_at": (304, 265),
    "process_vm_readv": (310, 270),
    "process_vm_writev": (311, 271),
    "pidfd_getfd": (438, 438),
    "open_tree": (428, 428),
    "move_mount": (429, 429),
    "fsopen": (430, 430),
    "fsmount": (432, 432),
}
_SOCKET_CALL = (41, 198)
_AF_VSOCK = 40  # reaches a virtual machine's host past the network namespace
_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}


def seccomp_filter(machine: str) -> bytes | None:
    """Classic BPF program that refuses ``_DENIED_CALLS`` with EPERM.

    None on a processor whose call numbers are not listed: a wrong table would
    refuse innocent calls.
    """
    arch = _AUDIT_ARCH.get(machine)
    if arch is None:
        return None
    column = 0 if machine == "x86_64" else 1
    ld, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    allow, deny, kill = 0x7FFF0000, 0x00050001, 0x80000000
    calls = [numbers[column] for numbers in _DENIED_CALLS.values()]
    code = [
        (ld, 0, 0, 4),  # architecture of the call
        (jeq, 1, 0, arch),
        (ret, 0, 0, kill),
        (ld, 0, 0, 0),  # call number
        (jge, 0, 1, 0x40000000),  # x32 numbering would slip past the table
        (ret, 0, 0, deny),
    ]
    for number in calls:
        code += [(jeq, 0, 1, number), (ret, 0, 0, deny)]
    code += [
        (jeq, 0, 3, _SOCKET_CALL[column]),
        (ld, 0, 0, 16),  # low half of the first argument (little endian)
        (jeq, 0, 1, _AF_VSOCK),
        (ret, 0, 0, deny),
        (ret, 0, 0, allow),
    ]
    return b"".join(struct.pack("=HBBI", *step) for step in code)


def _descendants(root: int, enough: int) -> list[int]:
    """Live processes below ``root`` (Linux), without scanning all of /proc.

    Stops once more than ``enough`` are found: a fork bomb outgrows the walk.
    """
    found, queue = [], [root]
    while queue:
        pid = queue.pop()
        try:
            for task in os.listdir(f"/proc/{pid}/task"):
                with open(f"/proc/{pid}/task/{task}/children") as handle:
                    children = [int(item) for item in handle.read().split()]
                found += children
                queue += children
        except (OSError, ValueError):
            continue
        if len(found) > enough:
            break
    return found


def _resident_bytes(pids: list[int]) -> int:
    page, total = os.sysconf("SC_PAGE_SIZE"), 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/statm") as handle:
                fields = handle.read().split()
            total += (int(fields[1]) - int(fields[2])) * page  # shared pages once
        except (OSError, ValueError, IndexError):
            continue
    return total


def _tree_macos(root: int) -> tuple[int, int]:
    """Process count and resident bytes below ``root``, through ``ps``."""
    try:
        with os.popen("/bin/ps -axo pid=,ppid=,pgid=,rss=") as handle:
            rows = [[int(item) for item in line.split()] for line in handle]
    except (OSError, ValueError):
        return 0, 0
    group, members, grown = os.getpgrp(), {root}, True
    while grown:
        more = {
            row[0] for row in rows
            if len(row) == 4 and (row[1] in members or row[2] == group)
        } - members - {os.getpid()}
        grown = bool(more)
        members |= more
    return len(members), 1024 * sum(row[3] for row in rows if row[0] in members)


def _kill_leftovers() -> None:
    """End background processes of a finished command (macOS only).

    On Linux the process namespace already did. A process that left our group
    is out of reach here; it keeps the sandbox and its processor time limit.
    """
    try:
        with os.popen("/bin/ps -axo pid=,pgid=") as handle:
            rows = [[int(item) for item in line.split()] for line in handle]
    except (OSError, ValueError):
        return
    for row in rows:
        if len(row) == 2 and row[1] == os.getpgrp() and row[0] != os.getpid():
            try:
                os.kill(row[0], signal.SIGKILL)
            except OSError:
                continue


def _disk_bytes(path: str) -> int:
    total = 0
    for folder, _, names in os.walk(path, onerror=None):
        total += 4096
        for name in names:
            try:
                total += os.lstat(os.path.join(folder, name)).st_blocks * 512
            except OSError:
                continue
    return total


def _broken_limit(child: int, limits: dict[str, str], *, disk: bool) -> str:
    procs, rss = int(limits.get("procs", 0)), int(limits.get("rss", 0))
    if not procs and not rss:
        return ""
    if sys.platform == "linux":
        pids = _descendants(child, procs or 100000)
        count = len(pids)
        memory = _resident_bytes(pids) if count <= (procs or count) else 0
    else:
        count, memory = _tree_macos(child)
    if procs and count > procs:
        return f"more than {procs} processes"
    if rss and memory > rss:
        return f"more than {rss // 2**20} MB of memory"
    if disk and limits.get("disk_path"):
        allowed = int(limits["disk"])
        if _disk_bytes(limits["disk_path"]) > allowed:
            return f"more than {allowed // 2**20} MB written"
    return ""


def _set_limits(limits: dict[str, str]) -> None:
    wanted = {
        resource.RLIMIT_CORE: 0,
        resource.RLIMIT_FSIZE: int(limits.get("fsize", 0)) or None,
        resource.RLIMIT_CPU: int(limits.get("cpu", 0)) or None,
    }
    if sys.platform == "linux":  # macOS accepts and ignores it, or refuses
        wanted[resource.RLIMIT_AS] = int(limits.get("as", 0)) or None
    for which, value in wanted.items():
        if value is None:
            continue
        hard = resource.getrlimit(which)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(which, (value, value))


def _go_first() -> None:
    """Be scheduled before whatever we watch, where we may ask for that."""
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(1))
    except (OSError, AttributeError):
        try:
            os.nice(-10)
        except OSError:
            pass  # not root: the kernel's process limit holds


def _behave() -> None:
    """The command itself: ordinary scheduling, after the person's own work."""
    try:
        os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    except (OSError, AttributeError):
        pass
    os.nice(5)


def _with_seccomp(command: list[str]) -> list[str]:
    """Fill in the descriptor of the filter, or drop the option without one."""
    if SECCOMP_MARK not in command:
        return command
    at = command.index(SECCOMP_MARK)
    program = seccomp_filter(os.uname().machine)
    if program is None:
        return command[: at - 1] + command[at + 1 :]
    reader, writer = os.pipe()
    os.write(writer, program)  # far below a pipe's capacity
    os.close(writer)
    os.set_inheritable(reader, True)
    return [*command[:at], str(reader), *command[at + 1 :]]


def main(argv: list[str]) -> int:
    split = argv.index("--")
    limits = dict(item.split("=", 1) for item in argv[:split])
    if not set(limits) <= _KEYS:
        raise SystemExit("check_guard: unknown limit")
    command = _with_seccomp(argv[split + 1 :])
    parent = os.getppid()
    wake_reader, wake_writer = os.pipe()
    os.set_blocking(wake_writer, False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(wake_writer)
    stop = [int(limits["stop_fd"])] if "stop_fd" in limits else []
    for descriptor in stop:
        os.set_inheritable(descriptor, False)
    as_root = sys.platform == "linux" and os.geteuid() == 0 and "procs" in limits
    child = os.fork()
    if child == 0:
        try:
            signal.set_wakeup_fd(-1)
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            _set_limits(limits)
            _behave()
            # Process 1 of the sandbox is the sandbox program itself, and the
            # code inside can read its environment: pass nothing of ours on.
            keep = limits.get("env") == "keep"
            env = dict(os.environ) if keep else {"PATH": "/usr/bin:/bin"}
            os.execve(command[0], command, env)
        except BaseException as exc:  # the child must never return into main
            os.write(2, f"syncmill-check: cannot start: {exc}\n".encode())
        os._exit(126)
    if as_root:
        _go_first()
    reason, pause, disk_at = "", 0.01, 0.0
    while True:
        done, status = os.waitpid(child, os.WNOHANG)
        if done:
            break
        ready = select.select([wake_reader, *stop], [], [], pause)[0]
        if wake_reader in ready:
            os.read(wake_reader, 512)
            continue
        pause = _ROOT_POLL_SECONDS if as_root else _POLL_SECONDS
        now = time.monotonic()
        disk = now >= disk_at
        if disk:
            disk_at = now + _DISK_SECONDS
        if ready or os.getppid() != parent:
            reason = "syncmill stopped"
        else:
            reason = _broken_limit(child, limits, disk=disk)
        if reason:
            os.kill(child, signal.SIGKILL)  # the sandbox dies with its parent
            os.waitpid(child, 0)
            break
    if sys.platform != "linux":  # on Linux the process namespace did it
        _kill_leftovers()
    if reason:
        os.write(2, f"\n{STOPPED_PREFIX}{reason}\n".encode())
        return STOPPED_EXIT
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return os.WEXITSTATUS(status)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
