"""Workspace isolation from an immutable snapshot of the complete Git state."""

from __future__ import annotations

import contextlib
import logging
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from syncmill.platform_support import require_supported_platform
from syncmill.command_errors import command_error
from syncmill.git_env import isolated_git_env

# Private cross-import (the session.py precedent) — one implementation of the
# reaped/pid-recycling-safe group kill; agents.py imports nothing from here, so
# the graph stays acyclic.
from syncmill.agents import _close_process_streams, _kill_process_group

logger = logging.getLogger(__name__)

#: Written into a supervisor run's private workspace as soon as the directory
#: exists, holding the owning process's pid. Proof of ownership AND of liveness
#: for ``sweep_orphaned_workspaces``.
_RUN_SENTINEL = ".syncmill-run"

#: Written by ``retain()`` to exempt a recovery workspace from the sweep
#: permanently. A separate file rather than removing the run sentinel: adding a
#: file is the operation more likely to succeed, and the exemption has to be
#: recorded on disk for a LATER process to honor.
_RECOVERY_MARKER = ".syncmill-recovery"

#: How often a live pool rewrites its run sentinel. The sweep's age backstop
#: overrides a live pid (``workspace.stale_seconds``, floor one hour), and
#: ``acquire`` alone cannot keep the marker fresh: the concurrent strategies
#: acquire every worktree up front, so a run longer than the backstop would
#: freeze its own mtime and be collected mid-flight by another process's
#: startup sweep. Well under the one-hour floor so a single refresh may fail.
_SENTINEL_REFRESH_SECONDS = 60.0

#: Backstop for the one case pid liveness can't decide: the owner is gone but
#: its pid has since been reused by an unrelated process, which would otherwise
#: protect the leak forever. Deliberately long — the pid check already collects
#: the ordinary crash promptly, so this only bounds a rare case, and being wrong
#: here deletes a live run's workspace. Operators who need a different window
#: set ``workspace.stale_seconds`` (floor: an hour) — this stays the default
#: every direct caller gets.
_STALE_WORKSPACE_SECONDS = 7 * 24 * 3600

#: Hang bound for every git subprocess in this module — a wedged git (a stale
#: index.lock left by a crashed peer, a prompting clean/smudge/LFS filter, a
#: broken fsmonitor) must never hang a run, or the Supervisor's finally-time
#: cleanup, forever. Deliberately generous: this is hang PROTECTION, not a
#: latency bound — a snapshot of a large repository legitimately takes minutes.
_GIT_TIMEOUT_SECONDS = 600.0


def _run_git(cmd, **kwargs):
    """Bounded git runner that kills the WHOLE process tree on timeout.

    ``subprocess.run(timeout=...)`` terminates only the direct child, so a
    clean/smudge/LFS filter or fsmonitor daemon git spawned survived the
    timeout as an orphan (codex round-4 major, reproduced). Git therefore
    launches in its own process group (POSIX) and a timeout — or an interrupt
    unwinding this frame, which the detached group would otherwise never
    receive — SIGKILLs the group before the direct child.

    A timeout still degrades into each call site's EXISTING failure idiom
    instead of introducing a new exception type at 23 sites: non-``check``
    callers get a failed ``CompletedProcess`` (rc 124, the coreutils timeout
    convention) whose stderr names the timeout, and ``check=True`` callers get
    the ``CalledProcessError`` they already handle.
    """
    require_supported_platform()
    timeout = kwargs.pop("timeout", _GIT_TIMEOUT_SECONDS)
    check = kwargs.pop("check", False)
    input_data = kwargs.pop("input", None)  # run()-style; feeds communicate()
    if input_data is not None:
        kwargs["stdin"] = subprocess.PIPE
    if kwargs.pop("capture_output", False):
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    kwargs.setdefault("start_new_session", os.name == "posix")
    text = bool(kwargs.get("text"))
    # NOT a `with Popen(...)` block — Popen.__exit__ ends with an UNBOUNDED
    # wait(), so an unreapable child would hang this frame on the way out,
    # defeating the timeout contract (the _sync_run rule; codex round-5).
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        try:
            stdout, stderr = proc.communicate(input=input_data, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc, owned=True)  # we launched this group
            proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5.0)
            note = f"git command timed out after {timeout}s: {' '.join(cmd)}"
            empty = "" if text else b""
            note_b = note if text else note.encode()
            if check:
                raise subprocess.CalledProcessError(
                    124, cmd, output=empty, stderr=note_b
                ) from None
            return subprocess.CompletedProcess(cmd, 124, stdout=empty, stderr=note_b)
        except BaseException:
            # A Ctrl-C that unwinds this frame never reaches the detached
            # group — kill the tree before propagating (the _sync_run rule).
            with contextlib.suppress(Exception):
                _kill_process_group(proc, owned=True)
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5.0)
            raise
    finally:
        _close_process_streams(proc)
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, cmd, output=stdout, stderr=stderr
        )
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def git_apply_argv(*flags: str) -> list[str]:
    """Argv that applies a stored patch from stdin, immune to ``apply.whitespace``.

    Every patch syncmill applies (to the source, a verify clone, a rebuilt
    checkout, or in reverse to roll one back) is bytes it captured itself
    and the caller has reviewed or digest-checked. Without an explicit
    ``--whitespace``, ``git apply`` follows the user's ``apply.whitespace``:
    ``fix`` rewrites the whitespace on lines it adds (forward, or the lines
    a reverse restores) and still exits 0, while ``error`` refuses the patch.
    Each one breaks "apply what was reviewed", so the option is fixed here.
    Working-tree conversions (``core.autocrlf``, ``eol`` and filter
    attributes) still apply, as they do to any checkout of that repository.
    """
    return ["git", "apply", *flags, "--binary", "--whitespace=nowarn", "-"]


def git_diff_argv(*args: str) -> list[str]:
    """Argv for a diff that is stored or judged, whatever the user's Git shows.

    ``git diff`` follows settings made for reading: an external diff program, a
    text conversion or colors leave a patch that cannot be applied, and
    ``diff.ignoreSubmodules`` hides a nested repository. Each option here undoes
    one such setting, and with Git's defaults the output is the same bytes as
    without them. A caller that reads hunks also passes ``-U3``: it cannot
    be here because it turns ``--stat`` into a full diff. ``GIT_DIFF_OPTS`` beats
    ``-U``; :func:`pinned_git_env` drops it.

    Settings that only reshape a usable patch (renames, abbreviated ids, quoted
    paths) are fixed too: a room compares a stored patch with a new capture byte
    for byte, and the user may change a setting in between. Git has no option for
    a diff driver's ``xfuncname`` and ``binary``, so those still apply.

    Not for :func:`repository_fingerprint`, whose output is a persisted contract.
    """
    return [
        "git", "-c", "diff.suppressBlankEmpty=false", "-c", "core.quotePath=true",
        "-c", "core.abbrev=auto",
        "diff", "--no-ext-diff", "--no-textconv", "--no-color",
        "--ignore-submodules=none", "--submodule=short",
        "--src-prefix=a/", "--dst-prefix=b/", "-O/dev/null",
        "-M", "-l1000", "--diff-algorithm=default", "--indent-heuristic",
        "--inter-hunk-context=0", *args,
    ]


@dataclass
class Worktree:
    path: Path
    branch: str | None
    agent_id: str
    is_git: bool
    is_temp: bool = False
    base_commit: str | None = None
    #: The worktree's admin directory in the control repository, resolved from
    #: the control side (:func:`trusted_admin_dir`). Git run on the worktree after
    #: an agent's turn uses it instead of the worktree's own ``.git`` file, which
    #: the agent can rewrite. In memory only; ``None`` on the legacy in-repo path.
    git_dir: Path | None = None
    #: The user's repository this worktree was made for; ``None`` as above.
    source_root: Path | None = None


class WorkspaceError(RuntimeError):
    """A repository cannot be snapshotted safely."""


@dataclass
class RepositorySnapshot:
    source_root: Path
    run_root: Path
    control_repo: Path
    commit: str
    source_head: str
    source_fingerprint: str
    sweepable: bool = False


class PatchCaptureError(WorkspaceError):
    """Mandatory patch capture failed; the workspace must be retained."""


@dataclass(frozen=True)
class CapturedChanges:
    files: tuple[str, ...]
    patch: str


@dataclass(frozen=True)
class StoppedAttempt:
    """An attempt that hit a limit, and the worktree still holding its edits."""

    index: int  # 1-based position in the run: route attempt, competitor, stage
    agent_id: str
    worktree: Worktree


def trusted_admin_dir(control_repo: Path, worktree_path: Path) -> Path:
    """The admin directory of ``worktree_path`` in ``control_repo``, found from
    the control side alone.

    A linked worktree names its admin directory in its own ``.git`` file, and
    the agent working in the worktree can rewrite that file to point Git at a
    directory it planted, whose config then names programs Git runs
    (``core.fsmonitor``, a clean filter, ``diff.external``) (#269). So the binding
    is read the other way: each admin directory's ``gitdir`` file names the
    worktree marker it belongs to, and the control repository is outside the
    agent's reach. Nothing under ``worktree_path`` is opened, stat'ed or
    resolved: its parent is the syncmill-owned worktrees root, and the
    comparison is on normalized path strings, so a symlink planted in the
    worktree cannot alias another worktree's marker.
    """
    admin_root = Path(os.path.realpath(control_repo / ".git" / "worktrees"))
    expected = os.path.normpath(
        os.path.join(os.path.realpath(worktree_path.parent), worktree_path.name, ".git")
    )
    try:
        entries = list(os.scandir(admin_root))
    except OSError as exc:
        raise WorkspaceError(f"cannot read worktree admin directories: {exc}") from exc
    matches: list[Path] = []
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        try:
            raw = (Path(entry.path) / "gitdir").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        backlink = raw if os.path.isabs(raw) else os.path.join(entry.path, raw)
        if os.path.normpath(backlink) == expected:
            matches.append(Path(entry.path))
    if len(matches) != 1:
        raise WorkspaceError(
            f"worktree {worktree_path} has {len(matches)} admin directories in the "
            "control repository, expected exactly one"
        )
    return matches[0]


def pinned_git_env(
    workdir: Path,
    git_dir: Path | None,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """``isolated_git_env`` for Git run on ``workdir``, bound to ``git_dir``.

    With a ``git_dir`` (see :func:`trusted_admin_dir`), ``GIT_DIR`` and
    ``GIT_WORK_TREE`` are set after the ambient routing variables are stripped,
    so Git never reads the worktree's own ``.git`` file. ``None`` keeps ordinary
    discovery: only the legacy in-repo worktrees, which have no control side.

    ``GIT_DIFF_OPTS`` is dropped: it overrides a diff's own ``-U`` option.
    """
    env = isolated_git_env(overrides)
    env.pop("GIT_DIFF_OPTS", None)
    if git_dir is not None:
        env["GIT_DIR"] = str(git_dir)
        env["GIT_WORK_TREE"] = str(workdir)
    return env


_GITLINK_HEADER = re.compile(
    rb"^(?:(?:new file mode|deleted file mode|old mode|new mode) 160000"
    rb"|index [0-9a-f]+\.\.[0-9a-f]+ 160000)$",
    re.MULTILINE,
)


def patch_has_gitlink(patch: bytes) -> bool:
    """Whether a captured patch records an embedded repository. A patch holds
    only the commit id of one, so it cannot rebuild that repository's files."""
    return _GITLINK_HEADER.search(patch) is not None


_ADDED_GITLINK = re.compile(
    rb"^(?:new file mode 160000|new mode 160000|index [0-9a-f]+\.\.[0-9a-f]+ 160000)$",
    re.MULTILINE,
)

#: Why a result with a nested repository is stopped before its worktree goes.
NESTED_REPOSITORY = (
    "the changes include a nested Git repository, and a patch holds only its "
    "commit id, not its files"
)


def patch_adds_gitlink(patch: bytes) -> bool:
    """Whether applying ``patch`` should bring in a nested repository's files,
    which it does not hold: Git would leave an empty directory and exit 0. A
    deleted gitlink needs no files."""
    return _ADDED_GITLINK.search(patch) is not None


class LfsRuleAddedError(PatchCaptureError):
    """The change puts a file under Git LFS that its base commit does not."""


_LFS_POINTER = re.compile(
    rb"version https://git-lfs\.github\.com/spec/v1\n(?:ext-[^\n]*\n)*"
    rb"oid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n"
)
#: git-lfs itself never reads more than this to recognize a pointer.
_LFS_POINTER_MAX_BYTES = 1024


def _lfs_store(cwd: Path, env: dict[str, str]) -> Path:
    """Where git-lfs keeps a repository's objects; follows ``lfs.storage``."""
    proc = _run_git(
        ["git", "lfs", "env"], cwd=str(cwd), env=env, capture_output=True, timeout=120.0
    )
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if line.startswith(b"LocalMediaDir="):
                store = Path(os.fsdecode(line.partition(b"=")[2]))
                if store.is_absolute():
                    return store
    raise command_error(
        PatchCaptureError,
        "could not find the Git LFS object store",
        proc.stderr.decode(errors="replace"),
    )


def _lfs_filter_configured(workdir: Path, env: dict[str, str]) -> bool:
    """Whether Git could have turned a file into a pointer. Without git-lfs set up,
    a pointer in a change is only a file the agent moved or copied."""
    proc = _run_git(
        ["git", "config", "--get-regexp", r"^filter\.lfs\.(clean|process)$"],
        cwd=str(workdir), env=env, capture_output=True, timeout=120.0,
    )
    if proc.returncode not in (0, 1):  # 1: no such setting
        raise command_error(
            PatchCaptureError,
            "could not read the Git LFS filter setting",
            proc.stderr.decode(errors="replace"),
        )
    return proc.returncode == 0


def _lfs_object_intact(path: Path, oid: str, size: int) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == oid


def _copy_lfs_object(source: Path, target: Path, oid: str, size: int) -> None:
    """Copy one object, checked against its own id, and publish it whole."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".syncmill-", dir=target.parent)
    try:
        digest, copied = hashlib.sha256(), 0
        with os.fdopen(fd, "wb") as out, source.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                copied += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest() != oid or copied != size:
            raise PatchCaptureError(f"Git LFS object {oid} is damaged")
        shutil.copymode(source, name)  # mkstemp's 0600 is not git-lfs's mode
        os.replace(name, target)
    except BaseException:
        with contextlib.suppress(OSError):  # must not hide the first failure
            os.unlink(name)
        raise


def _under_lfs(
    paths: Iterable[bytes], cwd: Path, env: dict[str, str], *source: str
) -> set[bytes]:
    """The ``paths`` Git runs through the ``lfs`` filter in the checkout ``cwd``."""
    proc = _run_git(
        ["git", "check-attr", *source, "-z", "--stdin", "filter"], cwd=str(cwd), env=env,
        input=b"".join(raw + b"\0" for raw in paths), capture_output=True, timeout=120.0,
    )
    if proc.returncode != 0:
        raise command_error(
            PatchCaptureError,
            "could not read the Git attributes",
            proc.stderr.decode(errors="replace"),
        )
    fields = proc.stdout.split(b"\0")
    return {raw for raw, value in zip(fields[::3], fields[2::3]) if value == b"lfs"}


def _refuse_visible_store(target: Path, source_root: Path, env: dict[str, str]) -> None:
    """Refuse an ``lfs.storage`` Git would list as untracked files: writing there
    changes the source's fingerprint, and ``apply`` would refuse the run."""
    root = Path(os.path.realpath(source_root))
    # Not through the object itself: a link there is replaced, not followed.
    resolved = Path(os.path.realpath(target.parent)) / target.name
    if not resolved.is_relative_to(root) or resolved.relative_to(root).parts[0] == ".git":
        return
    ignored = _run_git(
        ["git", "check-ignore", "-q", "--", str(resolved)],
        cwd=str(root), env=env, capture_output=True, timeout=120.0,
    )
    if ignored.returncode != 0:
        raise PatchCaptureError(
            f"your lfs.storage is inside the checkout and not ignored ({resolved}); "
            "add it to .gitignore, then run again"
        )


def _keep_lfs_objects(
    workdir: Path, base: str, env: dict[str, str], run: Callable[..., bytes],
    source_root: Path,
) -> None:
    """Copy the Git LFS content of the staged change to ``source_root``'s store.

    A patch holds only a pointer for such a file, and git-lfs stored the bytes in
    the control clone, which is removed with the workspace (#335).
    """
    entries = run(*git_diff_argv(
        "--cached", "--raw", "--no-renames", "--no-abbrev", "--diff-filter=d", "-z", base,
    )).split(b"\0")
    blobs = [
        (raw, meta.split()[3])
        for meta, raw in zip(entries[::2], entries[1::2])
        if meta.split()[1] in (b"100644", b"100755")
    ]
    if not blobs or not _lfs_filter_configured(workdir, env):
        return
    sizes = run(
        "git", "cat-file", "--batch-check=%(objectsize)",
        stdin=b"".join(blob + b"\n" for _, blob in blobs),
    ).split()
    small = [
        entry for entry, blob_size in zip(blobs, sizes, strict=True)
        if int(blob_size) <= _LFS_POINTER_MAX_BYTES
    ]
    data = run(
        "git", "cat-file", "--batch",
        stdin=b"".join(blob + b"\n" for _, blob in small),
    )
    pointers: dict[bytes, tuple[str, int]] = {}
    position = 0
    for raw, _ in small:
        start = data.index(b"\n", position) + 1
        end = start + int(data[position:start].split()[2])
        match = _LFS_POINTER.fullmatch(data, start, end)
        if match:
            pointers[raw] = (match[1].decode(), int(match[2]))
        position = end + 1

    # Pointer text in an ordinary file is only text. Read from the worktree, as
    # `git add` did: an ignored .gitattributes converts files too.
    paths = _under_lfs(pointers, workdir, env) if pointers else set()
    if not paths:
        return
    here = _lfs_store(workdir, env)

    def stored(store: Path, oid: str) -> Path:
        return store / oid[:2] / oid[2:4] / oid

    for raw in sorted(paths):
        oid = pointers[raw][0]
        if stored(here, oid).is_file():
            continue
        # Nothing to lose if the file was a pointer already, as in a checkout made
        # without downloading. Otherwise the file holds the only copy.
        with (workdir / os.fsdecode(raw)).open("rb") as stream:
            own = _LFS_POINTER.fullmatch(stream.read(_LFS_POINTER_MAX_BYTES + 1))
        if own is None or own[1].decode() != oid:
            raise PatchCaptureError(
                f"the Git LFS object of {os.fsdecode(raw)!r} is missing"
            )
        paths.remove(raw)
    if not paths:
        return
    source_env = isolated_git_env()
    # `git apply` does not use a .gitattributes from the patch it applies, and would
    # leave the pointer text. The patch is applied to the source, and to clones of it
    # (`continue`, `branch-from`, `--verify`), which lack its .git/info/attributes.
    run("git", "read-tree", base)
    ruled = _under_lfs(paths, source_root, source_env) & _under_lfs(
        paths, workdir, env, "--cached"
    )
    other = sorted(os.fsdecode(raw) for raw in paths - ruled)
    if other:
        more = f" and {len(other) - 1} more" if len(other) > 1 else ""
        raise LfsRuleAddedError(
            f"{other[0]!r}{more} came under Git LFS in this change but not in your "
            "repository, and applying the patch would leave a pointer instead of the "
            "file; commit the .gitattributes rule first, and check that "
            ".git/info/attributes does not change it, then run again"
        )
    there = _lfs_store(source_root, source_env)
    for oid, size in sorted({pointers[raw] for raw in paths}):
        target = stored(there, oid)
        if not _lfs_object_intact(target, oid, size):
            _refuse_visible_store(target, source_root, source_env)
            _copy_lfs_object(stored(here, oid), target, oid, size)


def capture_changes(
    workdir: Path,
    base_commit: str | None = None,
    *,
    git_dir: Path | None,
    lfs_root: Path | None = None,
) -> CapturedChanges:
    """Capture a binary patch with a private index; never alter the live index.

    ``lfs_root`` is the source repository when the patch may outlive the workspace:
    the Git LFS objects it points at are copied to that repository's LFS store. A
    caller that only compares the patch omits it, and nothing is written.
    """
    require_supported_platform()
    base = base_commit or "HEAD"
    try:
        with tempfile.TemporaryDirectory(prefix="syncmill-patch-") as directory:
            env = pinned_git_env(
                workdir, git_dir, {"GIT_INDEX_FILE": str(Path(directory) / "index")}
            )

            def run(*argv: str, stdin: bytes | None = None) -> bytes:
                proc = _run_git(
                    list(argv), cwd=str(workdir), env=env, input=stdin,
                    capture_output=True, timeout=120.0,
                )
                if proc.returncode != 0:
                    raise command_error(
                        PatchCaptureError,
                        f"patch capture failed: {' '.join(argv)}",
                        proc.stderr.decode(errors="replace"),
                    )
                return proc.stdout

            run("git", "read-tree", base)
            run("git", "add", "-A")
            names = run(*git_diff_argv("--cached", "--name-only", "-z", base))
            patch = run(*git_diff_argv("-U3", "--cached", "--binary", base)).decode(
                "utf-8", errors="surrogateescape"
            )
            files = tuple(sorted(os.fsdecode(name) for name in names.split(b"\0") if name))
            if files and not patch:
                raise PatchCaptureError("changed files produced no applyable patch")
            if lfs_root is not None:
                _keep_lfs_objects(workdir, base, env, run, lfs_root)
            return CapturedChanges(files, patch)
    except PatchCaptureError:
        raise
    except Exception as exc:
        raise PatchCaptureError(f"patch capture failed: {exc}") from exc


#: The version new root records are stamped with (#262). A record keeps the
#: version it was created with: every value later written into it, or compared
#: against it, is computed in that version (``like=``), so a fingerprint stored
#: before an upgrade still matches an unchanged source after it.
CURRENT_FINGERPRINT_VERSION = 2
_V2_PREFIX = "v2:"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CURRENT = object()


def fingerprint_version(value: object) -> int | None:
    """1 for a bare 64-hex value, 2 for ``v2:`` + 64-hex, else ``None``."""
    if not isinstance(value, str):
        return None
    if _HEX64.fullmatch(value):
        return 1
    if value.startswith(_V2_PREFIX) and _HEX64.fullmatch(value[len(_V2_PREFIX):]):
        return 2
    return None


def _framed(data: bytes) -> bytes:
    return str(len(data)).encode("ascii") + b"\0" + data


def repository_fingerprint(repo_root: Path, *, like: object = _CURRENT) -> str:
    """Digest HEAD plus tracked/untracked changes, excluding ignored files.

    The commit identity is part of the source contract even for a clean checkout:
    two different clean HEADs must never compare equal merely because both have an
    empty working-tree diff.

    Without ``like`` the current version is computed; only a site creating a
    new root record omits it. With ``like`` (a stored fingerprint) the digest is
    computed in that value's version, and an unrecognized ``like`` (``None``
    included) raises :class:`WorkspaceError`.

    v1 (bare hex) is a persisted contract and stays byte-identical: each
    untracked entry is ``path NUL`` + ``L``/``F`` + target/bytes. v2 frames
    every section and entry with its byte length and tags a file Git would
    record as 100755 (owner execute bit) ``X``, closing v1's two gaps (crafted contents that collide across entries,
    and an untracked file's exec bit going unnoticed).

    Not strictly read-only: porcelain ``git status`` and ``git diff`` refresh the
    index's stat cache, and ``git diff`` does so even with ``GIT_OPTIONAL_LOCKS=0``.
    File contents, staged changes and HEAD are untouched, and git skips the write
    when ``index.lock`` is held (#183).
    """
    if like is _CURRENT:
        version = CURRENT_FINGERPRINT_VERSION
    else:
        found = fingerprint_version(like)
        if found is None:
            raise WorkspaceError("unrecognized stored repository fingerprint")
        version = found
    framed = version >= 2
    digest = hashlib.sha256()
    if framed:
        digest.update(b"syncmill-repository-fingerprint-v2\0")
    env = isolated_git_env()
    commands = (
        ["git", "rev-parse", "--verify", "HEAD"],
        ["git", "status", "--porcelain=v2", "--untracked-files=all"],
        ["git", "diff", "--binary", "HEAD"],
    )
    for command in commands:
        proc = _run_git(
            command, cwd=str(repo_root), env=env, capture_output=True
        )
        if proc.returncode != 0:
            raise command_error(
                WorkspaceError,
                f"{' '.join(command)} failed",
                proc.stderr.decode(errors="replace"),
            )
        digest.update(_framed(proc.stdout) if framed else proc.stdout)
    untracked = _run_git(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=str(repo_root), env=env, capture_output=True,
    )
    if untracked.returncode != 0:
        raise WorkspaceError("could not enumerate untracked files")
    for raw in sorted(p for p in untracked.stdout.split(b"\0") if p):
        rel = os.fsdecode(raw)
        path = repo_root / rel
        digest.update(_framed(raw) if framed else raw + b"\0")
        try:
            # lstat first so a FIFO is refused instead of blocking read_bytes.
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                tag, content = b"L", os.readlink(path).encode(errors="surrogateescape")
            elif stat.S_ISREG(st.st_mode):
                content = path.read_bytes()
                # Git's own rule: a regular file is 100755 iff the owner
                # execute bit is set, so the snapshot's mode changes exactly
                # when this tag does.
                tag = b"X" if framed and st.st_mode & stat.S_IXUSR else b"F"
            else:
                raise WorkspaceError(
                    f"untracked path {rel} is not a regular file or symlink"
                )
        except OSError as exc:
            raise WorkspaceError(f"could not read untracked file {rel}: {exc}") from exc
        digest.update(tag + (_framed(content) if framed else content))
    hexdigest = digest.hexdigest()
    return _V2_PREFIX + hexdigest if framed else hexdigest


def like_stored(stored: object) -> object:
    """The ``like`` for computing a value to compare with, or write into, the
    record holding ``stored``: ``stored`` itself when it is a recognized
    fingerprint, else the current version (an unrecognized or missing value
    then simply mismatches, exactly as before versioning)."""
    return stored if fingerprint_version(stored) is not None else _CURRENT


def fingerprint_matches(repo_root: Path, stored: object) -> bool:
    """Whether the source still matches ``stored``, recomputed in its version.

    A ``None`` or unrecognized ``stored`` is simply a mismatch, as a plain
    ``!=`` against it was before versioning: the current fingerprint is still
    computed first, so a git or filesystem failure raises exactly as it did."""
    if fingerprint_version(stored) is None:
        repository_fingerprint(repo_root)
        return False
    return repository_fingerprint(repo_root, like=stored) == stored


def _seed_snapshot_index(source: Path, index: Path, env: dict) -> bool:
    """Seed the snapshot index from the source repo's LIVE index, best-effort.

    A fresh index populated by ``git read-tree`` carries no stat cache, so the
    following ``git add -A`` re-hashes the content of EVERY tracked file — tens
    of seconds per run on a large repository. The live index's stat cache lets
    ``add -A`` skip files whose stat still matches (git's racily-clean handling
    re-hashes anything ambiguous), so only genuinely dirty paths are hashed.
    The resulting tree is identical either way: ``add -A`` syncs the index to
    the exact worktree state regardless of its starting point. Returns False on
    any failure — the caller falls back to the read-tree path (which also covers
    an incompatible seed: split index, torn copy — those fail the subsequent git
    command and are rebuilt unseeded).
    """
    # REFUSE the seed when the live index carries suppressive per-entry flags.
    # `assume-unchanged` (lowercase tag) and `skip-worktree` ('S'/'s') make git
    # trust the index over the worktree, so a seeded `git add -A` would silently
    # snapshot STALE content for a genuinely edited file — an incomplete
    # snapshot, the one failure mode worse than a slow one. The unseeded
    # read-tree path starts from a flag-free index and re-hashes everything,
    # which is exactly the pre-seed behavior for these repos. `ls-files -v`
    # tags every regular entry 'H'; anything else is grounds to fall back
    # (conservative: an unrecognized tag costs only the slow path).
    flags = _run_git(
        ["git", "ls-files", "-v"], cwd=str(source),
        env=env, capture_output=True, text=True,
    )
    if flags.returncode != 0 or any(
        line[:1] != "H" for line in flags.stdout.splitlines() if line
    ):
        return False
    probe = _run_git(
        ["git", "rev-parse", "--git-path", "index"], cwd=str(source),
        env=env, capture_output=True, text=True,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return False
    src = Path(probe.stdout.strip())
    if not src.is_absolute():
        src = source / src
    try:
        shutil.copyfile(src, index)
    except OSError:
        return False
    return True


def _populate_snapshot_index(
    source: Path, source_head: str, snapshot_env: dict, *, seeded: bool
) -> None:
    """Bring the snapshot index to the exact worktree state (raises on failure)."""
    commands = (
        [["git", "add", "-A"]]
        if seeded
        else [["git", "read-tree", source_head], ["git", "add", "-A"]]
    )
    for command in commands:
        proc = _run_git(
            command, cwd=str(source), env=snapshot_env,
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise command_error(WorkspaceError, "snapshot index failed", proc.stderr)


def capture_repository_snapshot(
    repo_root: Path,
    run_id: str,
    workspace_root: Path,
    *,
    sweepable: bool = False,
    fingerprint_like: object = _CURRENT,
) -> RepositorySnapshot:
    """Capture HEAD + tracked dirty state + untracked files in a private clone.

    The source branch, object database and staged index contents are never
    modified; the fingerprint taken here refreshes the index's stat cache, as
    ``git status`` would (see ``repository_fingerprint``). Ignored files stay out
    of the snapshot by normal Git rules.

    ``sweepable`` marks the workspace as a disposable supervisor run, claiming it
    for ``sweep_orphaned_workspaces`` the moment the directory exists — before
    the clone, which is the slow part an interrupt is most likely to land in, and
    an unmarked leftover is one the sweep can never reclaim. Rooms and
    interactive sessions leave it False: their workspaces are tracked externally
    and may outlive any run, so nothing may reclaim them on liveness or age.

    ``fingerprint_like`` computes the snapshot's fingerprint in the version of
    an existing record the snapshot serves (a room's next round, a workflow's
    execution); omitted, the current version, for a new root.
    """
    require_supported_platform()
    source = repo_root.resolve()
    env = isolated_git_env()
    if not _is_git_repo(source):
        raise WorkspaceError(f"not a Git repository: {source}")
    top = _run_git(
        ["git", "rev-parse", "--show-toplevel"], cwd=str(source),
        env=env, capture_output=True, text=True,
    )
    if top.returncode != 0 or not top.stdout.strip():
        # Without this check an empty stdout resolves Path("") to the PROCESS
        # CWD, which would then anchor every subsequent git command.
        raise command_error(
            WorkspaceError, f"cannot resolve git toplevel for {source}", top.stderr
        )
    source = Path(top.stdout.strip()).resolve()
    head = _run_git(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=str(source),
        env=env, capture_output=True, text=True,
    )
    if head.returncode != 0:
        raise WorkspaceError("repository has no initial commit")
    source_head = head.stdout.strip()
    unmerged = _run_git(
        ["git", "diff", "--name-only", "--diff-filter=U"], cwd=str(source),
        env=env, capture_output=True, text=True,
    )
    if unmerged.stdout.strip():
        raise WorkspaceError("repository has unresolved merge conflicts")
    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        probe = _run_git(
            ["git", "rev-parse", "--verify", "-q", marker], cwd=str(source),
            env=env, capture_output=True,
        )
        if probe.returncode == 0:
            raise WorkspaceError(f"repository operation in progress: {marker}")
    sparse = _run_git(
        ["git", "config", "--bool", "core.sparseCheckout"], cwd=str(source),
        env=env, capture_output=True, text=True,
    )
    if sparse.returncode == 0 and sparse.stdout.strip() == "true":
        raise WorkspaceError("sparse checkouts are not supported yet")
    # Gitlinks, not .gitmodules, are authoritative (including staged changes).
    for command in (
        ["git", "ls-tree", "-r", "-z", "HEAD"],
        ["git", "ls-files", "--stage", "-z"],
    ):
        links = _run_git(command, cwd=str(source), env=env, capture_output=True)
        if links.returncode != 0:
            raise WorkspaceError("could not validate repository submodules")
        if any(record.startswith(b"160000 ") for record in links.stdout.split(b"\0")):
            raise WorkspaceError(
                "submodule repositories are not supported; "
                "use a repository without gitlinks"
            )

    for operation_dir in ("rebase-merge", "rebase-apply"):
        probe = _run_git(
            ["git", "rev-parse", "--git-path", operation_dir], cwd=str(source),
            env=env, capture_output=True, text=True,
        )
        operation_path = Path(probe.stdout.strip())
        if not operation_path.is_absolute():
            operation_path = source / operation_path
        if probe.returncode == 0 and operation_path.exists():
            raise WorkspaceError(f"repository operation in progress: {operation_dir}")

    fingerprint_before = repository_fingerprint(source, like=fingerprint_like)

    run_root = workspace_root.expanduser().resolve() / run_id
    control = run_root / "control"
    if run_root.exists():
        raise WorkspaceError(f"workspace already exists for run {run_id}")
    try:
        run_root.mkdir(parents=True, mode=0o700)
        if sweepable:
            write_run_sentinel(run_root)
        clone = _run_git(
            ["git", "clone", "--shared", "--no-checkout", str(source), str(control)],
            env=env, capture_output=True, text=True,
        )
        if clone.returncode != 0:
            raise command_error(WorkspaceError, "private clone failed", clone.stderr)
        index = run_root / "snapshot.index"
        snapshot_env = isolated_git_env({
            "GIT_DIR": str(control / ".git"),
            "GIT_WORK_TREE": str(source),
            "GIT_INDEX_FILE": str(index),
            "GIT_AUTHOR_NAME": "syncmill",
            "GIT_AUTHOR_EMAIL": "syncmill@local",
            "GIT_COMMITTER_NAME": "syncmill",
            "GIT_COMMITTER_EMAIL": "syncmill@local",
        })
        seeded = _seed_snapshot_index(source, index, env)
        try:
            _populate_snapshot_index(source, source_head, snapshot_env, seeded=seeded)
        except WorkspaceError:
            if not seeded:
                raise
            # The seed was incompatible (split index, torn copy) — rebuild the
            # index from scratch on the always-correct read-tree path.
            index.unlink(missing_ok=True)
            _populate_snapshot_index(source, source_head, snapshot_env, seeded=False)
        tree = _run_git(
            ["git", "write-tree"], cwd=str(source), env=snapshot_env,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        commit = _run_git(
            ["git", "commit-tree", tree, "-p", source_head, "-m", f"syncmill snapshot {run_id}"],
            cwd=str(source), env=snapshot_env,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        fingerprint = repository_fingerprint(source, like=fingerprint_like)
        if fingerprint != fingerprint_before:
            raise WorkspaceError(
                "working tree changed while the snapshot was being captured; retry"
            )
        index.unlink(missing_ok=True)
        return RepositorySnapshot(
            source, run_root, control, commit, source_head, fingerprint, sweepable
        )
    except Exception as exc:
        shutil.rmtree(run_root, ignore_errors=True)
        if isinstance(exc, WorkspaceError):
            raise
        raise WorkspaceError(f"could not create repository snapshot: {exc}") from exc


def create_worktree(
    repo_root: Path, agent_id: str, task_id: str, slot: int | None = None
) -> Worktree:
    """Create an isolated workspace for an agent.

    Uses git worktree if in a git repo, falls back to tempdir otherwise.

    ``slot`` disambiguates repeat worktrees for the **same** ``(agent_id,
    task_id)`` within one run. The branch and path are derived from
    ``agent_id`` + ``task_id`` alone, so a second ``git worktree add`` for the same
    agent would otherwise collide on an existing branch/path, fail, and silently
    fall back to a (non-git, empty) tempdir. Most strategies acquire one worktree
    per agent and pass ``None`` (the original bare naming); ``DecomposeStrategy``
    acquires several per agent (planner + per-subtask + per-synthesizer), so
    ``WorktreePool`` threads a per-acquire ``slot`` to keep every worktree distinct.
    """
    require_supported_platform()
    if not _is_git_repo(repo_root):
        return _create_tempdir(agent_id)

    tag = task_id[:8] if slot is None else f"{task_id[:8]}-{slot}"
    branch = f"syncmill/{agent_id}/{tag}"
    worktree_dir = repo_root.parent / ".syncmill-worktrees"
    worktree_path = worktree_dir / f"{agent_id}-{tag}"

    try:
        worktree_dir.mkdir(parents=True, exist_ok=True)
        _run_git(
            ["git", "worktree", "add", "-b", branch, str(worktree_path)],
            capture_output=True, text=True, cwd=str(repo_root),
            env=isolated_git_env(),
            check=True,
        )
        logger.debug("Created worktree at %s (branch: %s)", worktree_path, branch)
        return Worktree(
            path=worktree_path,
            branch=branch,
            agent_id=agent_id,
            is_git=True,
            base_commit=_rev_parse(repo_root, "HEAD"),
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        logger.warning("Failed to create git worktree: %s. Falling back to tempdir.", exc)
        return _create_tempdir(agent_id)


def _checkout_from_patch(
    control_repo: Path, worktree: Worktree, patch: bytes | None
) -> Worktree:
    """Add ``worktree`` at its base commit, then apply ``patch`` on top.

    The one recipe for a checkout built from a stored patch.
    """
    env = isolated_git_env()
    worktree.path.parent.mkdir(parents=True, exist_ok=True)
    proc = _run_git(
        ["git", "worktree", "add", "-b", str(worktree.branch), str(worktree.path),
         str(worktree.base_commit)],
        cwd=str(control_repo), env=env,
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise command_error(WorkspaceError, "worktree creation failed", proc.stderr)
    worktree.git_dir = trusted_admin_dir(control_repo, worktree.path)
    if patch:
        proc = _run_git(
            git_apply_argv(),
            cwd=str(worktree.path), env=env,
            input=patch, capture_output=True,
        )
        if proc.returncode != 0:
            cleanup_worktree(control_repo, worktree)
            raise command_error(
                WorkspaceError,
                "could not restore parent patch",
                proc.stderr.decode(errors="replace"),
            )
    return worktree


def _checkout_verified(
    control_repo: Path, worktree: Worktree, patch: bytes, files: Sequence[str]
) -> None:
    _checkout_from_patch(control_repo, worktree, patch)
    rebuilt = capture_changes(
        worktree.path, worktree.base_commit, git_dir=worktree.git_dir
    )
    if (
        rebuilt.patch.encode("utf-8", errors="surrogateescape") != patch
        or list(rebuilt.files) != sorted(files)
    ):
        raise WorkspaceError(f"worktree {worktree.path} does not reproduce its patch")


#: Where a room keeps copies of the checkouts a rebuild replaced, beside
#: ``worktrees/`` in the run root, so cleaning the room's workspaces removes them.
KEPT_DIR = "kept"
_PARTIAL_SUFFIX = ".partial"


def _own_git_file(source_fd: int) -> tuple[int, int] | None:
    """The device and inode of the ``.git`` file of the checkout open at
    ``source_fd``, or ``None`` when it has none.

    The file names the admin directory the rebuilt checkout will use, so a copy
    holding it would be a working tree of that checkout's index. It is found by
    asking the filesystem for ``.git`` and not by comparing names: on a
    case-insensitive volume the entry can be listed as ``.GIT``. Anything else
    under that name (a directory, a link, a file with a second name) is not what
    Git wrote there, and leaving it out could lose content, so it is refused.
    """
    try:
        info = os.stat(".git", dir_fd=source_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise WorkspaceError("its .git is not the file Git wrote for a linked worktree")
    return info.st_dev, info.st_ino


def _copy_directory(
    source_fd: int, target: Path, *, leave_out: tuple[int, int] | None = None
) -> None:
    """Copy the open directory ``source_fd`` into the new directory ``target``.

    No link is followed: a link is copied as a link, and a file or directory
    that became one since it was listed fails the copy. Sockets, fifos and
    devices are left out, and so is the entry of this directory whose device and
    inode are ``leave_out``.
    """
    with os.scandir(source_fd) as entries:
        names = sorted(entry.name for entry in entries)
    for name in names:
        info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) == leave_out:
            continue
        copy = target / name
        if stat.S_ISLNK(info.st_mode):
            os.symlink(os.readlink(name, dir_fd=source_fd), copy)
        elif stat.S_ISDIR(info.st_mode):
            child = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_fd
            )
            try:
                os.mkdir(copy, 0o700)
                _copy_directory(child, copy)
            finally:
                os.close(child)
            # Owner access stays, so cleaning the room can remove the copy.
            os.chmod(copy, info.st_mode & 0o777 | 0o700)
        elif stat.S_ISREG(info.st_mode):
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=source_fd)
            with os.fdopen(descriptor, "rb") as reader, open(copy, "xb") as writer:
                shutil.copyfileobj(reader, writer)
            os.chmod(copy, info.st_mode & 0o777)  # no setuid, setgid or sticky bit
            os.utime(copy, ns=(info.st_atime_ns, info.st_mtime_ns))


def keep_checkout_copy(checkout: Path, kept_root: Path) -> Path:
    """Copy ``checkout`` as plain files to a new directory under ``kept_root``.

    The copy is what a rebuild leaves of the files its patch does not hold:
    ignored files, an embedded repository, what a failed attempt wrote. It is not
    a Git working tree and the control repository does not know it: the
    checkout's own ``.git`` file is left out (:func:`_own_git_file`), and a copy
    that still has a ``.git`` at its top is not finished. It is written under a
    ``.partial`` name and renamed when done, so a directory without that suffix
    is a copy that finished. A process still writing into the checkout while it
    is copied is not detected.
    """
    try:
        try:
            os.mkdir(kept_root, 0o700)
        except FileExistsError:
            pass
        if not stat.S_ISDIR(os.lstat(kept_root).st_mode):
            raise WorkspaceError(f"{kept_root} is not a directory")
        number = 1
        while os.path.lexists(kept_root / f"{checkout.name}-{number}") or os.path.lexists(
            kept_root / f"{checkout.name}-{number}{_PARTIAL_SUFFIX}"
        ):
            number += 1
        kept = kept_root / f"{checkout.name}-{number}"
        partial = kept_root / f"{kept.name}{_PARTIAL_SUFFIX}"
        source_fd = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.mkdir(partial, 0o700)  # fails if another attempt owns the name
            try:
                _copy_directory(source_fd, partial, leave_out=_own_git_file(source_fd))
                if os.path.lexists(partial / ".git"):
                    raise WorkspaceError("the copy would be a Git working tree")
                if os.path.lexists(kept):
                    raise WorkspaceError(f"{kept} appeared while the copy was made")
                os.rename(partial, kept)
            except BaseException:
                shutil.rmtree(partial, ignore_errors=True)
                raise
        finally:
            os.close(source_fd)
    except (OSError, WorkspaceError) as exc:
        raise WorkspaceError(
            f"could not keep a copy of worktree {checkout}, so it was not replaced: {exc}"
        ) from exc
    return kept


def kept_checkouts(run_root: Path) -> list[Path]:
    """The finished copies under ``run_root``, each checkout's in the order made."""

    def order(path: Path) -> tuple[str, int, str]:
        name, _, number = path.name.rpartition("-")
        if number.isascii() and number.isdigit():
            return name, int(number), ""
        return path.name, 0, number

    kept_root = run_root / KEPT_DIR
    try:
        # A ``kept`` that is a link is not a directory this module made.
        descriptor = os.open(kept_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        with os.scandir(descriptor) as entries:
            return sorted(
                (
                    kept_root / entry.name
                    for entry in entries
                    if entry.is_dir(follow_symlinks=False)
                    and not entry.name.endswith(_PARTIAL_SUFFIX)
                ),
                key=order,
            )
    except OSError:
        return []
    finally:
        os.close(descriptor)


def rebuild_worktree(
    control_repo: Path,
    worktree: Worktree,
    patch: bytes,
    files: Sequence[str],
    *,
    kept_root: Path | None = None,
) -> Path:
    """Replace ``worktree`` with a fresh checkout holding exactly ``patch``, and
    return where the old checkout's files were copied.

    Same path and branch, so a provider session bound to the path still resumes.
    Everything else leaves the checkout, ignored files included: this is not a
    repair of the tree in place, which would have to reason about ignore rules
    the old tree changed, embedded repositories and directory collisions. So the
    old files are copied first (:func:`keep_checkout_copy`, by default to
    ``kept/`` beside the checkout); if that fails, nothing is replaced and no
    copy is left. The copy holds working files: not what was only staged, and
    not the commits an agent made in the checkout, whose branch is deleted and
    starts again at the base.

    The patch is proven on a scratch checkout before that. ``files`` is the list
    recorded with the patch: one stored before #334 under a diff driver that
    prints nothing lacks a file the list still names.
    """
    rehearsal = Worktree(
        worktree.path.with_name(f"{worktree.path.name}-rebuild"),
        f"{worktree.branch}-rebuild",
        worktree.agent_id,
        True,
        base_commit=worktree.base_commit,
    )
    try:
        _checkout_verified(control_repo, rehearsal, patch, files)
    finally:
        cleanup_worktree(control_repo, rehearsal)
    kept = keep_checkout_copy(worktree.path, kept_root or worktree.path.parent / KEPT_DIR)
    if not cleanup_worktree(control_repo, worktree):
        raise WorkspaceError(
            f"could not remove worktree {worktree.path}; its files were copied to {kept}"
        )
    try:
        _checkout_verified(control_repo, worktree, patch, files)
    except WorkspaceError as exc:
        raise WorkspaceError(f"{exc}; the old files were copied to {kept}") from exc
    return kept


def cleanup_worktree(repo_root: Path, worktree: Worktree) -> bool:
    """Remove a worktree and its branch. Returns True if the path is gone after."""
    require_supported_platform()
    if worktree.is_temp:
        try:
            shutil.rmtree(worktree.path, ignore_errors=True)
            logger.debug("Cleaned up tempdir %s", worktree.path)
        except Exception:
            pass
        return not worktree.path.exists()

    if not worktree.is_git or not worktree.branch:
        return False

    try:
        env = isolated_git_env()
        rm = _run_git(
            ["git", "worktree", "remove", str(worktree.path), "--force"],
            capture_output=True, text=True, cwd=str(repo_root), env=env,
        )
        if rm.returncode != 0:
            logger.warning(
                "git worktree remove failed for %s: %s", worktree.path, rm.stderr.strip()
            )
        br = _run_git(
            ["git", "branch", "-D", worktree.branch],
            capture_output=True, text=True, cwd=str(repo_root), env=env,
        )
        if br.returncode != 0:
            logger.warning(
                "git branch -D failed for %s: %s", worktree.branch, br.stderr.strip()
            )
        logger.debug("Cleaned up worktree %s (branch: %s)", worktree.path, worktree.branch)
        return not worktree.path.exists()
    except Exception as exc:
        logger.warning("Failed to cleanup worktree: %s", exc)
        return False


class WorktreePool:
    """Creates per-run worktrees on demand and tracks every one for cleanup.

    A run's worktree topology is the *strategy's* decision, but their lifetime is
    the *Supervisor's*: it owns one pool per run and calls ``cleanup_all`` in a
    ``finally``, so however many worktrees a strategy acquires (one per agent for
    concurrent isolation, or a single shared one for a sequential pipeline) all
    normally get torn down. Explicit recovery retention exempts the private run
    workspace so it can be inspected after an undecidable failure.

    Worktrees are still created by ``create_worktree``, so each lands on its own
    ``syncmill/{agent}/{taskid}-{slot}`` branch beside ``repo_root`` (tempdir
    fallback for non-git repos). Every ``acquire`` gets a distinct ``slot`` (a
    per-pool monotonic counter), so even repeat acquisitions for the **same** agent
    — which ``DecomposeStrategy`` makes (planner + per-subtask + per-synthesizer) —
    get distinct branches/paths and never collide on ``git worktree add``.
    """

    supports_snapshots = True

    def __init__(
        self,
        repo_root: Path,
        task_id: str,
        snapshot: RepositorySnapshot | None = None,
        seed_patch: bytes | None = None,
    ):
        require_supported_platform()
        self._snapshot = snapshot
        self._seed_patch = seed_patch
        self._stopped: list[StoppedAttempt] = []
        self._repo_root = snapshot.control_repo if snapshot is not None else repo_root
        self._task_id = task_id
        self._worktrees: list[Worktree] = []
        self._next_slot = 0  # per-acquire discriminator → distinct repeat worktrees
        self._retained = False
        if snapshot is not None and snapshot.sweepable:
            # Re-claim: capture_repository_snapshot already wrote the sentinel, but
            # this process may not be the one that did (a resumed/handed-off
            # workspace), and the sweep reads the pid to decide liveness.
            with contextlib.suppress(OSError):
                write_run_sentinel(snapshot.run_root)
        self._stop_keepalive = threading.Event()
        self._keepalive: threading.Thread | None = None
        self._start_keepalive()

    def _start_keepalive(self) -> None:
        """Keep this run's sentinel fresh for as long as the pool is alive.

        The sweep asks the OWNING PID whether the run is alive, but ages out a
        live pid after ``workspace.stale_seconds`` as the pid-reuse backstop.
        A run that legitimately outlives that window (a long council, a slow
        provider) must not be mistaken for a recycled pid, and its only proof of
        activity is this marker — an agent thinking for an hour writes nothing.
        Daemon thread: it must never hold up interpreter exit, and a run whose
        process is gone SHOULD age out.
        """
        if self._snapshot is None or not self._snapshot.sweepable:
            return
        # Bind the Event and the path LOCALLY: a closure over `self` would make
        # the running thread keep the pool alive, so a pool dropped without
        # cleanup_all() could never be collected — one leak per run in a
        # long-lived process (`board run --loop`, the TUI).
        run_root = self._snapshot.run_root
        stop = self._stop_keepalive

        def _refresh() -> None:
            while not stop.wait(_SENTINEL_REFRESH_SECONDS):
                # Best-effort, like every other sentinel write: a failed refresh
                # forfeits THIS tick only. Returning here would make one
                # transient error (a full disk, a brief NFS hiccup) permanently
                # disable protection and restore the very failure mode this
                # thread exists to prevent — the sweep deleting a live run.
                with contextlib.suppress(Exception):
                    write_run_sentinel(run_root)

        self._keepalive = threading.Thread(
            target=_refresh, name="syncmill-workspace-keepalive", daemon=True
        )
        self._keepalive.start()
        # A pool dropped without cleanup_all()/retain() would otherwise keep
        # refreshing forever, holding a dead run's workspace out of the sweep.
        # The finalizer only touches the Event, so it never resurrects the pool.
        self._keepalive_finalizer = weakref.finalize(self, stop.set)

    def _stop_keepalive_thread(self) -> None:
        """Stop refreshing. Safe to call repeatedly and from any exit path."""
        self._stop_keepalive.set()
        finalizer = getattr(self, "_keepalive_finalizer", None)
        if finalizer is not None:
            finalizer.detach()  # already stopped; nothing left for GC to do

    def retain(self, *, notice: bool = True) -> None:
        """Keep the private workspace for manual recovery after artifact failure.

        ``notice=False`` is for a workspace kept on purpose for later use (a
        room's members work in it round after round): it is retained the same
        way, but ``cleanup_all`` does not announce it as a recovery workspace.
        Any later plain ``retain()`` (a failure) turns the notice back on.
        """
        self._retained = True
        self._retain_notice = notice
        # A retained workspace carries _RECOVERY_MARKER and is exempt from the
        # sweep, so the liveness refresh has nothing left to protect.
        self._stop_keepalive_thread()
        if self._snapshot is not None:
            # ADD an exemption marker rather than removing the run sentinel:
            # creating a file is the operation more likely to succeed, and if it
            # does fail the workspace is still marked as a run rather than being
            # left in a state where neither file says anything.
            with contextlib.suppress(OSError):
                (self._snapshot.run_root / _RECOVERY_MARKER).write_text("")

    def acquire(self, agent_id: str) -> Worktree:
        """Create and track an isolated worktree for ``agent_id``.

        Each call advances ``slot`` so acquiring the same agent twice in one run
        (Decompose's planner/subtask/synthesis phases) never collides.
        """
        # Claim the slot up front: a failed `git worktree add` used to leave
        # `_next_slot` unadvanced, so a retried acquire recomputed the SAME
        # branch/path — now guaranteed to fail again against the partial
        # leftovers of the first attempt. A skipped slot is just a gap.
        slot = self._next_slot
        self._next_slot += 1
        if self._snapshot is None:
            worktree = create_worktree(
                self._repo_root, agent_id, self._task_id, slot=slot
            )
        else:
            # Refresh the liveness marker: the sweep's age backstop exists for a
            # reused pid, and a run doing real work must not age into it.
            if self._snapshot.sweepable:
                with contextlib.suppress(OSError):
                    write_run_sentinel(self._snapshot.run_root)
            tag = f"{self._task_id[:8]}-{slot}"
            branch = f"syncmill/{agent_id}/{tag}"
            path = self._snapshot.run_root / "worktrees" / f"{agent_id}-{tag}"
            worktree = _checkout_from_patch(
                self._snapshot.control_repo,
                Worktree(
                    path, branch, agent_id, True, base_commit=self._snapshot.commit,
                    source_root=self._snapshot.source_root,
                ),
                self._seed_patch,
            )
        self._worktrees.append(worktree)
        return worktree

    def note_stopped(self, index: int, agent_id: str, worktree: Worktree) -> None:
        """Remember that ``worktree`` holds the edits of an attempt stopped at a
        limit. Only a note: the Supervisor captures it, and only if the run fails."""
        self._stopped.append(StoppedAttempt(index, agent_id, worktree))

    @property
    def stopped_attempts(self) -> list[StoppedAttempt]:
        return list(self._stopped)

    @property
    def worktrees(self) -> list[Worktree]:
        """Every worktree acquired so far (a fresh copy)."""
        return list(self._worktrees)

    def cleanup_all(self) -> int:
        """Remove all acquired worktrees + branches. Returns the count removed.

        Each removal is independent — one failure never skips the rest — so a
        single stuck worktree can't strand the others.
        """
        self._stop_keepalive_thread()
        if self._retained:
            if getattr(self, "_retain_notice", True):
                logger.warning(
                    "Retaining recovery workspace at %s%s",
                    self.recovery_path, self.retention_warning,
                )
            return 0
        if self._snapshot is not None:
            # Snapshot pools place every worktree, its branch, and the worktree
            # registration metadata INSIDE run_root (the control clone) — the
            # rmtree below removes all of it, so the per-worktree
            # `git worktree remove` + `git branch -D` pair spawned two
            # subprocesses per worktree only to delete files about to be
            # deleted anyway (Decompose acquires the most: planner + per-subtask
            # + per-synthesizer).
            removed = len(self._worktrees)
            self._worktrees.clear()
            shutil.rmtree(self._snapshot.run_root, ignore_errors=True)
            return removed
        removed = 0
        for worktree in self._worktrees:
            try:
                if cleanup_worktree(self._repo_root, worktree):
                    removed += 1
            except Exception as exc:  # pragma: no cover - cleanup_worktree guards itself
                logger.warning("Failed to clean up worktree %s: %s", worktree.path, exc)
        self._worktrees.clear()
        return removed

    @property
    def recovery_path(self) -> Path | None:
        return self._snapshot.run_root if self._snapshot is not None else None

    @property
    def retention_recorded(self) -> bool:
        """Whether the marker ``retain()`` writes is on disk. Without it the
        sweep deletes the workspace once this process has exited."""
        root = self.recovery_path
        return root is not None and recovery_recorded(root)

    @property
    def retention_warning(self) -> str:
        """What to append to a notice that names ``recovery_path``: empty, unless
        the marker is missing from a workspace the sweep may delete (a room's
        carries no run sentinel, so the sweep never takes it)."""
        if self._snapshot is None or not self._snapshot.sweepable:
            return ""
        return "" if self.retention_recorded else f". {COPY_NOW}"


#: Ends every notice about a workspace whose recovery marker is not on disk.
COPY_NOW = "Copy what you need now: a later run may delete it."


def recovery_recorded(run_root: Path) -> bool:
    """Whether ``run_root`` carries the marker that exempts it from the sweep."""
    try:
        return (run_root / _RECOVERY_MARKER).is_file()
    except OSError:
        return False


def write_run_sentinel(run_root: Path) -> None:
    """Claim ``run_root`` for this process: ownership plus a liveness handle.

    Written as soon as the directory exists — BEFORE the expensive clone — so an
    interrupt partway through setup still leaves a directory the sweep can
    recognise. An unmarked directory is never swept, so a marker written late is
    a permanent leak.
    """
    require_supported_platform()
    (run_root / _RUN_SENTINEL).write_text(f"{os.getpid()}\n", encoding="utf-8")


def _process_is_alive(pid: int) -> bool:
    require_supported_platform()
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return True  # undecidable — assume alive, never delete on a guess
    return True


def _sentinel_owner_pid(sentinel: Path) -> int | None:
    """The pid recorded in a run sentinel, or ``None`` if it has none.

    Sentinels written before this carried no pid; those fall back to age alone.
    """
    try:
        return int(sentinel.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def sweep_orphaned_workspaces(
    workspace_root: Path, *, older_than: float = _STALE_WORKSPACE_SECONDS
) -> int:
    """Remove abandoned private run workspaces under ``workspace_root``.

    ``WorktreePool.cleanup_all`` removes a run's workspace on every ordinary exit,
    but a SIGKILL or power loss skips it, and nothing else reclaims the control
    clone plus its worktrees — so they accumulate under ``workspace.root``
    forever. This is the counterpart of ``cleanup_orphaned_worktrees``, which only
    ever sees the legacy in-repo worktree layout.

    Three guards keep it from touching anything it shouldn't. ``workspace.root``
    is shared with room and interactive-session workspaces, whose lifecycles are
    tracked externally and can legitimately outlive any run, so a directory is
    only a candidate if it carries ``_RUN_SENTINEL``. A workspace ``retain()``
    marked for recovery is exempt permanently. And the run is only abandoned if
    **the process that created it is gone** — asked directly, not inferred from
    file timestamps, so no amount of idleness, tree size, or scan budget can make
    a live run look dead. That is the whole reason liveness is a pid and not an
    mtime: an agent thinking for hours writes nothing, and a heuristic that
    guesses wrong deletes the workspace out from under it.

    Age is only the backstop for the case a pid cannot decide — the owner is gone
    but its pid has been reused, which would otherwise protect the leak forever —
    so a live pid stops protecting a workspace once it is that stale. ``acquire``
    refreshes the sentinel, so a run that is doing anything at all stays fresh, and
    the backstop only reaches a workspace nothing has touched for ``older_than``
    (the CLI passes ``workspace.stale_seconds``; a week by default). A sentinel
    with no pid (written by an older version) falls back to age alone.

    Fully best-effort: every error is ignored, like the sweeps in ``monitor.py``
    and ``session.py``. Returns the number of workspaces removed.
    """
    require_supported_platform()
    try:
        entries = list(workspace_root.expanduser().iterdir())
    except OSError:
        return 0
    now = time.time()
    removed = 0
    for entry in entries:
        if entry.name.startswith(("session-", "room-")):
            continue
        try:
            sentinel = entry / _RUN_SENTINEL
            if not (entry.is_dir() and sentinel.is_file()):
                continue
            if (entry / _RECOVERY_MARKER).exists():
                continue
            pid = _sentinel_owner_pid(sentinel)
            stale = now - sentinel.stat().st_mtime > older_than
            if pid is not None and _process_is_alive(pid) and not stale:
                continue
            if pid is None and not stale:
                continue  # no pid recorded: age is all there is to go on
        except OSError:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            removed += 1
            logger.info("Swept abandoned run workspace %s", entry)
    return removed


@dataclass
class RetainedWorkspace:
    """One recovery-retained workspace under ``workspace.root`` (#118)."""

    name: str  # the workspace directory name (the run's dir name)
    path: Path
    age_seconds: float


def list_retained_workspaces(workspace_root: Path) -> list[RetainedWorkspace]:
    """Enumerate recovery-retained workspaces (oldest first).

    These are the dirs ``retain()`` marked with ``_RECOVERY_MARKER`` —
    permanently exempt from ``sweep_orphaned_workspaces``, so without this
    surface they accumulate forever. Read-only and best-effort: enumeration
    errors yield an empty/partial list, never an exception.

    BOTH sentinels are required: ``_RUN_SENTINEL`` is this module's ownership
    proof, and the recovery marker alone is just a filename a foreign
    directory could happen to contain — which this listing feeds to a
    destructive verb. Room and interactive-session workspaces are created
    ``sweepable=False`` (no run sentinel) and so are deliberately out of
    scope here; a room's retained workspace is tracked in the rooms store,
    where ``syncmill room recover`` reconciles its ownership and
    ``syncmill room close`` is what actually reclaims the directory.
    """
    retained: list[RetainedWorkspace] = []
    now = time.time()
    require_supported_platform()
    try:
        entries = list(workspace_root.expanduser().iterdir())
    except OSError:
        return retained
    for entry in entries:
        if entry.name.startswith(("session-", "room-")):
            continue
        try:
            marker = entry / _RECOVERY_MARKER
            if not (
                entry.is_dir()
                and marker.is_file()
                and (entry / _RUN_SENTINEL).is_file()
            ):
                continue
            age = max(0.0, now - marker.stat().st_mtime)
        except OSError:
            continue
        retained.append(RetainedWorkspace(entry.name, entry, age))
    retained.sort(key=lambda ws: -ws.age_seconds)
    return retained


def discard_retained_workspace(workspace_root: Path, name: str) -> Path:
    """Explicitly delete ONE recovery-retained workspace; fail closed.

    Deletion stays explicit/human (#118): nothing ever auto-reaps a retained
    workspace, this is the operator's reclaim verb. Destructive-boundary
    exactness: the caller's ``name`` is matched as an exact child directory —
    never a glob, never a path that can escape ``workspace_root`` — and BOTH
    the ``_RECOVERY_MARKER`` written by ``retain()`` and this module's
    ``_RUN_SENTINEL`` ownership proof must be present, so an ordinary (possibly
    live) run workspace, a room/session workspace, or a foreign directory that
    merely contains a file of that name is refused with ``WorkspaceError``
    rather than removed.
    """
    require_supported_platform()
    root = workspace_root.expanduser()
    target = root / name
    if target.name.startswith(("session-", "room-")):
        raise WorkspaceError(
            "not a recovery-retained run workspace; "
            "use the session/room lifecycle to discard this workspace"
        )
    try:
        if target.resolve().parent != root.resolve():
            raise WorkspaceError(f"not a workspace name: {name!r}")
    except OSError as exc:
        raise WorkspaceError(f"could not resolve workspace {name!r}: {exc}") from exc
    if not target.is_dir():
        raise WorkspaceError(f"no retained workspace named {name!r}")
    if not (
        (target / _RECOVERY_MARKER).is_file() and (target / _RUN_SENTINEL).is_file()
    ):
        raise WorkspaceError(
            f"{name!r} is not a recovery-retained run workspace; refusing to delete"
        )
    shutil.rmtree(target)
    return target


def cleanup_orphaned_worktrees(repo_root: Path) -> int:
    """Remove orphaned syncmill worktrees left by crashed executions."""
    require_supported_platform()
    if not _is_git_repo(repo_root):
        return 0

    syncmill_dir = (repo_root.parent / ".syncmill-worktrees").resolve()
    cleaned = 0
    try:
        proc = _run_git(
            ["git", "worktree", "list", "--porcelain"],
            capture_output=True, text=True, cwd=str(repo_root),
            env=isolated_git_env(),
        )
        if proc.returncode != 0:
            return 0

        entry: dict[str, str | None] = {"path": None, "branch": None}

        def _flush() -> int:
            path, branch = entry["path"], entry["branch"]
            if not (branch and branch.startswith("syncmill/") and path):
                return 0
            wt_path = Path(path)
            # Only ever touch worktrees inside our own .syncmill-worktrees dir —
            # never force-remove a worktree/branch git reports from elsewhere.
            if not _within(wt_path, syncmill_dir):
                logger.warning("Skipping worktree outside %s: %s", syncmill_dir, wt_path)
                return 0
            if not wt_path.exists() or _is_empty_worktree(wt_path):
                removed = cleanup_worktree(
                    repo_root,
                    Worktree(path=wt_path, branch=branch, agent_id="orphan", is_git=True),
                )
                return 1 if removed else 0
            return 0

        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                entry = {"path": line[len("worktree "):], "branch": None}
            elif line.startswith("branch refs/heads/"):
                entry["branch"] = line[len("branch refs/heads/"):]
            elif line == "":
                cleaned += _flush()
                entry = {"path": None, "branch": None}
        # Flush the final entry if porcelain output had no trailing blank line.
        cleaned += _flush()
    except Exception as exc:
        logger.warning("Error during orphan cleanup: %s", exc)

    if cleaned:
        logger.info("Cleaned up %d orphaned worktree(s)", cleaned)
    return cleaned


def _within(path: Path, parent: Path) -> bool:
    """True if ``path`` is ``parent`` or nested under it (containment guard)."""
    try:
        path.resolve().relative_to(parent)
        return True
    except (ValueError, OSError):
        return False


def _is_git_repo(path: Path) -> bool:
    try:
        proc = _run_git(
            ["git", "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, cwd=str(path),
            env=isolated_git_env(),
        )
        return proc.returncode == 0
    except Exception:
        return False


def _rev_parse(path: Path, revision: str) -> str | None:
    try:
        proc = _run_git(
            ["git", "rev-parse", "--verify", revision],
            capture_output=True, text=True, cwd=str(path),
            env=isolated_git_env(),
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except OSError:
        return None


def _create_tempdir(agent_id: str) -> Worktree:
    tmpdir = Path(tempfile.mkdtemp(prefix=f"syncmill-{agent_id}-"))
    logger.debug("Created tempdir workspace at %s", tmpdir)
    return Worktree(
        path=tmpdir,
        branch=None,
        agent_id=agent_id,
        is_git=False,
        is_temp=True,
    )


def _is_empty_worktree(path: Path) -> bool:
    """Check if a worktree directory has no meaningful changes.

    Returns False if emptiness can't be proven (status error/exception), so a
    transient failure never causes a worktree with real work to be deleted.
    """
    try:
        proc = _run_git(
            ["git", "status", "--porcelain"],
            capture_output=True, text=True, cwd=str(path),
            env=isolated_git_env(),
        )
        return proc.returncode == 0 and not proc.stdout.strip()
    except Exception:
        return False
