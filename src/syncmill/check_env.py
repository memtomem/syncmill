"""Two installed versions of the same code, side by side (``syncmill check``).

``prepare_packages`` takes two releases from PyPI, ``prepare_change`` two states
of a Git repository. Both leave a check directory::

    <root>/old/venv   <root>/old/src     the old version, installed and readable
    <root>/new/venv   <root>/new/src     the new one
    <root>/tools      pytest and what the old version's tests import
    <root>/change.diff, announcement.md, pair.json, run

The same three rules shape everything here:

- **Downloaded code never runs outside the sandbox.** Installing a wheel only
  unpacks it, so wheels are installed directly; anything that must be built is
  built inside the sandbox with its build requirements fetched beforehand. Once
  a package sits in an environment, that environment's interpreter is not
  started outside the sandbox again, by us or by uv: a ``.pth`` file would run.
- **Only the version differs.** Both sides use the same interpreter and, where
  their requirements allow it, the same version of every dependency, resolved as
  of the newer release's date. What had to differ is in ``pair_notes``.
- **Extracted files are plain files.** No links, no paths outside the tree, and
  no file that would instruct an agent or configure Git for whoever reads the
  source later.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from email.parser import BytesParser, HeaderParser
from pathlib import Path, PurePosixPath
from typing import Any

from .agents import _sync_run
from .check_model import CheckError, Pair, Side
from .check_sandbox import Sandbox, refuse_when_stopped, stoppable, worker_pool

PAIR_FILE = "pair.json"
_MARKER = ".syncmill-check"
_SIDES = ("old", "new")
_MAX_TREE_BYTES = 2**30
_MAX_TREE_FILES = 100_000
_MAX_DOWNLOAD = 500 * 2**20
_MAX_ANNOUNCEMENT = 40_000
_MAX_TOOLS = 80  # packages the old tests may add to an environment
# Two, because they see different things: mypy takes a function behind an untyped
# decorator for "anything", ty still checks the call.
_CHECKERS = ("mypy", "ty")
_MAX_OPTIONAL = 60  # packages in the directory of optional ones
_MAX_DIFF_FILE = 2 * 2**20

_NAME_RE = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?:\[([\w.,\s-]+)\])?")
_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*")

# Files that act on whoever opens the tree: instructions agents load by
# themselves, their settings, and Git metadata (whose config can run programs).
_ACTING_NAMES = {
    "claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md",
    ".claude", ".codex", ".gemini", ".cursor", ".cursorrules", ".windsurfrules",
    ".mcp.json", ".kimi", ".git", ".gitmodules", ".envrc", ".vscode", ".idea",
}


# -- small helpers -------------------------------------------------------------


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _last_lines(text: str, count: int = 6) -> str:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return " ".join(lines[-count:])[:800]


@dataclass
class _Notes:
    """Collects what a reader of the report should know about the preparation."""

    lines: list[str] = field(default_factory=list)

    def add(self, line: str) -> None:
        if line not in self.lines:
            self.lines.append(line)


# -- uv --------------------------------------------------------------------------

# A person's own uv settings about where packages come from are kept; those that
# change what gets resolved are not, or two machines would check different things.
_UV_KEEP = re.compile(
    r"UV_(.*INDEX.*|CACHE_DIR|NATIVE_TLS|SYSTEM_CERTS|HTTP_.*|REQUEST_TIMEOUT|OFFLINE"
    r"|KEYRING_PROVIDER|INSECURE_HOST|PYTHON_INSTALL_DIR|PYTHON_DOWNLOADS|CONCURRENT_.*)"
)
_DROP_ENV = {"VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}


def _uv_program() -> str:
    """Where uv is. Asked before any work, so that its absence is not taken for
    a missing Python or a failed build on the way."""
    program = shutil.which("uv")
    if program is None:
        raise CheckError(
            "uv is not installed, and it installs the two versions. "
            "Get it from https://docs.astral.sh/uv/ and make sure it is on PATH."
        )
    return os.path.abspath(program)


def _uv(args: Sequence[str], root: Path, *, timeout: int = 300, stdin: str = "") -> str:
    """Run uv; ``CheckError`` with its own words when it refuses."""
    program = _uv_program()
    env = {
        key: value for key, value in os.environ.items()
        if key not in _DROP_ENV and (not key.startswith("UV_") or _UV_KEEP.fullmatch(key))
    }
    # The person's own uv.toml (index mirrors) counts, a project's around the
    # check directory does not.
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    config = home / "uv" / "uv.toml"
    chosen = ["--config-file", str(config)] if config.is_file() else ["--no-config"]
    given = root / f".uv-input-{hashlib.sha256(repr((args, stdin)).encode()).hexdigest()[:16]}"
    command = [program, *args, *chosen, "--no-progress", "--color", "never"]
    try:
        given.write_text(stdin)
        with given.open("rb") as handle, stoppable(command) as (argv, descriptors):
            done = _sync_run(
                argv, timeout=timeout, stdin=handle, cwd=root, env=env, pass_fds=descriptors
            )
    except subprocess.TimeoutExpired:
        raise CheckError(f"uv {args[0]} took longer than {timeout} s.") from None
    except OSError as exc:
        raise CheckError(f"Cannot start uv: {exc}") from exc
    finally:
        given.unlink(missing_ok=True)
    if done.returncode != 0:
        raise CheckError(_uv_words(done.stderr.decode("utf-8", "replace")))
    return done.stdout.decode("utf-8", "replace")


def _uv_words(text: str) -> str:
    """uv's refusal on one line, its reasoning tree cut but its hints whole."""
    text = re.sub(r"[\s\u2500-\u257f\u00d7]+", " ", text).strip()
    reason, *hints = re.split(r"\s(?=hint: )", text)
    return " ".join([reason[:600], *hints])


@dataclass(frozen=True)
class _Resolver:
    """uv with the choices that must be equal for both sides."""

    root: Path
    python: str
    before: str = ""  # ignore anything released later, RFC 3339
    exempt: str = ""  # the checked package itself, pinned by us
    # Makes a wheel for a dependency that ships none; None: such ones are refused.
    supply: Callable[[str], bool] | None = None

    @property
    def wheels(self) -> Path:
        return self.root / ".work" / "wheels"

    def _origin(self) -> list[str]:
        """Where packages come from and up to which date."""
        dates = ["--find-links", str(self.wheels)] if self.wheels.is_dir() else []
        if self.before:
            dates += ["--exclude-newer", self.before]
        if self.before and self.exempt:
            dates += ["--exclude-newer-package", f"{self.exempt}=2100-01-01T00:00:00Z"]
        return dates

    def lock(self, wanted: Iterable[str], label: str, prefer: str = "") -> str:
        """Exact versions for ``wanted``, keeping ``prefer``'s where allowed.

        uv reads the output file's existing pins as preferences, which is the
        "same version wherever both sides allow it" we need.
        """
        wanted = list(wanted)
        self._refuse_strange(wanted)
        for _ in range(8):  # one more dependency without a wheel each time
            try:
                return self._lock(wanted, label, prefer)
            except CheckError as exc:
                missing = set(re.findall(r"Wheels are required for `([^`]+)`", str(exc)))
                if self.supply is None or not any([self.supply(m) for m in sorted(missing)]):
                    raise
        raise CheckError("Too many dependencies come without a wheel.")

    def _refuse_strange(self, lines: Iterable[str]) -> None:
        """uv reads these lines as a requirements file, where ``-e PATH`` builds
        a tree on this machine and ``-r PATH`` quotes a file in its errors. They
        come from the compared code, so only two shapes pass: a plain named
        requirement, and a wheel we built ourselves."""
        own = re.escape((self.root / ".work").as_uri())
        address = re.compile(rf"[\w.-]+(\[[\w.,-]*\])? @ {own}/[^\s;#$\\]+\.whl")
        for line in lines:
            if not (_is_plain(line) or (address.fullmatch(line) and "/../" not in line)):
                raise CheckError(f"Refusing to install from this requirement: {line[:200]!r}")

    def _lock(self, wanted: Sequence[str], label: str, prefer: str) -> str:
        output = self.root / f".lock-{label}.txt"
        output.write_text(prefer)
        try:
            _uv(
                ["pip", "compile", "-", "--python", self.python, "--no-build",
                 "--no-header", "--no-annotate", "--quiet", "-o", str(output),
                 *self._origin()],
                self.root, stdin="\n".join(wanted) + "\n",
            )
            return output.read_text()
        finally:
            output.unlink(missing_ok=True)

    def install(self, lock: str, venv: Path) -> Path:
        """A fresh environment with exactly ``lock``; returns its interpreter.

        One install per environment and none later: see the module docstring.
        Files are copied, never linked, so nothing here shares an inode with
        uv's cache.
        """
        _uv(["venv", "--python", self.python, "--no-project", "--quiet", str(venv)],
            self.root)
        python = venv / "bin" / "python"
        before = _link_target(python)
        self._refuse_strange(filter(str.strip, lock.splitlines()))
        if lock.strip():
            _uv(["pip", "install", "--python", str(python), *self._install_options(), "-r",
                 "-"], self.root, stdin=lock)
        _same_interpreter(python, before)
        return python

    def install_into(self, lock: str, target: Path) -> None:
        """Unpack ``lock`` into a plain directory (for PYTHONPATH)."""
        self._refuse_strange(filter(str.strip, lock.splitlines()))
        _uv(["pip", "install", "--python", self.python, "--target", str(target),
             *self._install_options(), "-r", "-"], self.root, stdin=lock)

    def _install_options(self) -> list[str]:
        return ["--no-deps", "--no-build", "--link-mode", "copy", "--quiet",
                *self._origin()]


def _link_target(path: Path) -> str:
    return os.readlink(path) if path.is_symlink() else ""


def _same_interpreter(python: Path, before: str) -> None:
    """The sandbox shares what this link points at, so a package that replaced
    it could make the sandbox share any directory."""
    if _link_target(python) != before:
        raise CheckError("A package replaced the environment's Python; not going on.")


def _pins(lock: str) -> dict[str, str]:
    """``{package: version or address}`` of a compiled requirements text."""
    found = {}
    for line in lock.splitlines():
        match = re.match(r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?\s*(?:==|@)\s*([^\s;]+)", line)
        if match:
            found[_normal(match[1])] = match[2]
    return found


def _without(lock: str, names: set[str]) -> str:
    kept = []
    for line in lock.splitlines():
        match = re.match(r"[A-Za-z0-9._-]+", line)
        if match and _normal(match[0]) not in names:
            kept.append(line)
    return "\n".join(kept) + "\n"


# -- interpreter ---------------------------------------------------------------


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(item) for item in re.findall(r"\d+", version))


def _accepts(spec: str, version: tuple[int, ...]) -> bool:
    """Whether a Requires-Python text admits ``version`` (3, 12, 4)."""
    for clause in filter(None, (part.strip() for part in spec.split(","))):
        match = re.fullmatch(r"(~=|===?|!=|<=?|>=?)\s*v?(\d+(?:\.\d+)*)(\.\*)?.*", clause)
        if match is None:
            continue  # unknown wording: let the installer decide
        sign, wanted = match[1], _numbers(match[2])
        cut = version[: len(wanted)]
        padded = wanted + (0,) * (3 - len(wanted))
        good = {
            ">=": version >= padded, ">": version > padded, "<": version < padded,
            "<=": version <= padded,
            "==": cut == wanted if match[3] else version == padded,
            "===": version == padded,
            "!=": cut != wanted if match[3] else version != padded,
            "~=": version >= padded and version[: len(wanted) - 1] == wanted[:-1],
        }[sign]
        if not good:
            return False
    return True


def _interpreters(
    specs: Sequence[str], root: Path, minors: Iterable[int] = range(9, 40)
) -> Iterator[str]:
    """Usable interpreters, the one running syncmill first. Lazy: asking uv for
    others costs time and is rarely needed. ``minors`` narrows the choice."""
    own = getattr(sys, "_base_executable", None) or sys.executable
    if sys.version_info[1] in minors and all(_accepts(spec, sys.version_info[:3]) for spec in specs):
        yield own
    for minor in (13, 12, 14, 11, 10, 9):
        if minor == sys.version_info[1] or minor not in minors:
            continue
        if not all(_accepts(spec, (3, minor, 99)) for spec in specs):
            continue
        try:
            yield _uv(
                ["python", "find", f"3.{minor}", "--no-project", "--no-python-downloads",
                 "--system"], root,
            ).strip()
        except CheckError:
            continue


# -- extracting trees ----------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    """One archive member. ``link`` is a symlink's target, relative to it."""

    path: str
    read: Callable[[], bytes] | None = None
    size: int = 0
    executable: bool = False
    link: str = ""


def _safe_parts(path: str) -> tuple[str, ...] | None:
    """Path components, or None for one that must not be written."""
    if "\0" in path or "\\" in path or path.startswith("/"):
        return None
    parts = tuple(part for part in path.split("/") if part not in ("", "."))
    if not parts or ".." in parts or any(len(part.encode()) > 255 for part in parts):
        return None
    # Some file systems fold case and ignore trailing dots and spaces.
    if any(part.lower().rstrip(". ") in _ACTING_NAMES for part in parts):
        return None
    return parts


def write_tree(entries: Iterable[_Entry], target: Path) -> tuple[int, int]:
    """Write regular files only; returns (files written, entries left out).

    A symlink to a file of the same tree becomes a copy of it, any other link
    is left out, so nothing below ``target`` can lead a reader elsewhere.
    """
    target.mkdir(parents=True)
    links: list[_Entry] = []
    written: dict[tuple[str, ...], Path] = {}
    total = count = skipped = 0
    for entry in entries:
        count += 1
        if count > _MAX_TREE_FILES:
            raise CheckError(f"The source has more than {_MAX_TREE_FILES} files.")
        parts = _safe_parts(entry.path)
        if parts is None:
            skipped += 1
        elif entry.link:
            links.append(entry)
        elif entry.read is not None:
            total += entry.size
            if total > _MAX_TREE_BYTES:
                raise CheckError("The source unpacks to more than 1 GB.")
            if _write_file(target, parts, entry.read(), entry.executable):
                written[parts] = target.joinpath(*parts)
            else:
                skipped += 1
    for entry in links:
        parts = _safe_parts(entry.path)
        joined = os.path.normpath("/".join([*parts[:-1], entry.link]))
        source = written.get(tuple(joined.split("/")))
        if source is None or entry.link.startswith("/"):
            skipped += 1
            continue
        total += source.stat().st_size
        if total > _MAX_TREE_BYTES:
            raise CheckError("The source unpacks to more than 1 GB.")
        _write_file(target, parts, source.read_bytes(), os.access(source, os.X_OK))
    return len(written), skipped


def _write_file(target: Path, parts: tuple[str, ...], data: bytes, runs: bool) -> bool:
    place = target.joinpath(*parts)
    try:
        place.parent.mkdir(parents=True, exist_ok=True)
        place.unlink(missing_ok=True)  # a later member replaces an earlier one
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with open(os.open(place, flags, 0o755 if runs else 0o644), "wb") as handle:
            handle.write(data)
    except (FileExistsError, NotADirectoryError, IsADirectoryError, PermissionError):
        return False
    except OSError as exc:
        raise CheckError(f"Cannot write the source: {exc}") from exc
    return True


def _below_top(paths: Sequence[str]) -> int:
    """1 when an archive keeps everything under one directory, else 0."""
    tops = {path.lstrip("./").split("/", 1)[0] for path in paths if path.strip("./")}
    return 1 if len(tops) == 1 and any("/" in path for path in paths) else 0


def _cut(path: str, levels: int) -> str:
    return path.removeprefix("./").split("/", levels)[-1] if levels else path


def _tar_entries(archive: tarfile.TarFile) -> Iterator[_Entry]:
    members = archive.getmembers()
    levels = _below_top([item.name for item in members])
    files = {item.name: item for item in members if item.isreg()}
    for item in members:
        if item.isdir() or (levels and "/" not in item.name.removeprefix("./")):
            continue
        name = _cut(item.name, levels)
        # A hard link names a member of the archive; it is read as that member.
        real = files.get(item.linkname) if item.islnk() else item
        if item.issym():
            yield _Entry(name, link=item.linkname)
        elif real is not None and real.isreg():
            yield _Entry(
                name, lambda real=real: archive.extractfile(real).read(), real.size,
                bool(item.mode & 0o100),
            )
        else:
            yield _Entry("")  # device, pipe, dangling hard link: counted, not written


def _zip_entries(archive: zipfile.ZipFile, *, strip: bool) -> Iterator[_Entry]:
    members = archive.infolist()
    levels = _below_top([item.filename for item in members]) if strip else 0
    for item in members:
        if item.is_dir():
            continue
        name, mode = _cut(item.filename, levels), item.external_attr >> 16
        if stat.S_ISLNK(mode):
            yield _Entry(name, link=archive.read(item)[:4096].decode("utf-8", "replace"))
        else:
            yield _Entry(
                name, lambda item=item: archive.read(item), item.file_size,
                bool(mode & 0o100),
            )


def extract_archive(data: bytes, filename: str, target: Path) -> tuple[int, int]:
    """Unpack an sdist or wheel into ``target`` (see ``write_tree``)."""
    try:
        if filename.endswith((".zip", ".whl")):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return write_tree(
                    _zip_entries(archive, strip=filename.endswith(".zip")), target
                )
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            return write_tree(_tar_entries(archive), target)
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, OSError, RuntimeError,
            NotImplementedError, ValueError) as exc:
        if isinstance(exc, CheckError):
            raise
        raise CheckError(f"Cannot unpack {filename}: {exc}") from exc


def _drop_links(tree: Path) -> None:
    """Remove links code from the tree may have made while it ran."""
    for folder, folders, names in os.walk(tree):
        for name in [*folders, *names]:
            path = Path(folder, name)
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                path.unlink()


# -- PyPI ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Release:
    name: str
    version: str
    files: list[dict[str, Any]]
    requires: list[str]
    requires_python: str
    yanked: str | None  # the reason, "" when none was given, None when not yanked

    @property
    def first_upload(self) -> dt.datetime | None:
        times = [str(item.get("upload_time_iso_8601") or "") for item in self.files]
        return min(
            (dt.datetime.fromisoformat(item) for item in times if item), default=None
        )

    def file(self, kind: str) -> dict[str, Any] | None:
        return next((f for f in self.files if f.get("packagetype") == kind), None)


def _read(answer: Any, limit: int) -> bytes:
    """At most one byte more than ``limit``, giving up when the person did."""
    data = bytearray()
    while len(data) <= limit and (part := answer.read(min(2**20, limit + 1 - len(data)))):
        refuse_when_stopped()
        data += part
    return bytes(data)


def _fetch(url: str, limit: int = _MAX_DOWNLOAD) -> bytes:
    if not url.startswith("https://"):
        raise CheckError(f"Refusing a download that is not https: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "syncmill"})
    problem: Exception | None = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                data = _read(answer, limit)
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise
            problem = exc
        except (OSError, EOFError) as exc:
            problem = exc
        else:
            if len(data) > limit:
                raise CheckError(f"The download is larger than {limit // 2**20} MB: {url}")
            return data
    raise CheckError(f"Cannot reach {url.split('/')[2]}: {problem}")


def _release(name: str, version: str) -> _Release:
    try:
        found = json.loads(_fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise CheckError(f"PyPI has no {name} {version}.") from None
        raise CheckError(f"PyPI refused {name} {version}: HTTP {exc.code}") from exc
    except ValueError as exc:
        raise CheckError(f"PyPI answered nonsense for {name} {version}.") from exc
    info, files = found["info"], found.get("urls") or []
    if not files:
        raise CheckError(f"PyPI has no files for {name} {version}.")
    return _Release(
        info["name"], info["version"], files, info.get("requires_dist") or [],
        info.get("requires_python") or "",
        (info.get("yanked_reason") or "") if info.get("yanked") else None,
    )


def _download(item: dict[str, Any]) -> bytes:
    try:
        data = _fetch(item["url"])
    except urllib.error.HTTPError as exc:
        raise CheckError(f"Cannot download {item['filename']}: HTTP {exc.code}") from exc
    if hashlib.sha256(data).hexdigest() != item["digests"]["sha256"]:
        raise CheckError(f"{item['filename']} does not match the digest PyPI lists.")
    return data


def _wheel_minors(release: _Release) -> set[int] | None:
    """Python 3 minor versions this release has a wheel for, whatever the
    platform; None when it has no wheel at all."""
    names = [f["filename"] for f in release.files if f.get("packagetype") == "bdist_wheel"]
    if not names:
        return None
    found: set[int] = set()
    for name in names:
        tags, abi = name.removesuffix(".whl").split("-")[-3:-1]
        for tag in tags.split("."):
            match = re.fullmatch(r"(?:cp|py)3(\d*)", tag)
            if match is None:
                continue
            first = int(match[1] or 0)
            found |= {first} if tag[:2] == "cp" and "abi3" not in abi else set(range(first, 40))
    return found


class _Supplier:
    """Builds wheels, inside the sandbox, for dependencies that ship none.

    Only the newest release of the time is tried; when that one does not fit the
    requirements, the resolution fails with uv's own explanation.
    """

    def __init__(self, resolver: _Resolver, sandbox: Sandbox, notes: _Notes):
        self._resolver, self._sandbox, self._notes = resolver, sandbox, notes
        self._answers: dict[str, bool] = {}
        self._lock = threading.Lock()

    def __call__(self, name: str) -> bool:
        """True when asking uv again makes sense."""
        name = _normal(name)
        with self._lock:
            if name not in self._answers:
                try:
                    self._answers[name] = self._make(name)
                except CheckError as exc:
                    self._answers[name] = False
                    self._notes.add(f"{name} has no wheel and could not be built: {exc}")
                return self._answers[name]
            return self._answers[name]

    def _make(self, name: str) -> bool:
        if name == self._resolver.exempt:
            return False
        try:
            listed = json.loads(_fetch(f"https://pypi.org/pypi/{name}/json"))["releases"]
        except (urllib.error.HTTPError, ValueError, KeyError) as exc:
            raise CheckError(f"PyPI does not describe it ({exc})") from exc
        before = self._resolver.before
        limit = dt.datetime.fromisoformat(before) if before else None
        fitting = []
        for version, files in listed.items():
            release = _Release(name, version, files, [], "", None)
            when = release.first_upload
            if (
                when is None or (limit and when > limit) or not release.file("sdist")
                or re.search(r"[a-z]", version.replace(".post", "")) or files[0].get("yanked")
            ):
                continue
            fitting.append((_numbers(version), release))
        if not fitting:
            raise CheckError("no source release of the time")
        release = max(fitting, key=lambda item: item[0])[1]
        minors = _wheel_minors(release)
        if minors is not None and sys.version_info[1] in minors:
            return False  # it has wheels: another package is in the way
        work = self._resolver.root / ".work" / f"dep-{name}"
        item = release.file("sdist")
        extract_archive(_download(item), item["filename"], work / "src")
        wheel = _build_dated(
            work / "src", work, replace(self._resolver, supply=None), self._sandbox
        )
        self._resolver.wheels.mkdir(exist_ok=True)
        shutil.copyfile(wheel, self._resolver.wheels / wheel.name)
        self._notes.add(f"{name} {release.version} has no wheel; it was built here.")
        return True


# -- requirements ----------------------------------------------------------------

_EXTRA_RE = re.compile(r"extra\s*==\s*(['\"])([^'\"]+)\1")


def _with_extras(requires: Iterable[str], extras: set[str]) -> list[str]:
    """Requirements that apply with ``extras``, their extra conditions resolved."""
    kept = []
    for line in requires:
        body, mark, condition = line.partition(";")
        if mark and "extra" in condition:
            condition = _EXTRA_RE.sub(
                lambda match: 'python_version >= "0"' if _normal(match[2]) in extras
                else 'python_version < "0"', condition,
            )
            if 'python_version >= "0"' not in condition:
                continue
            if condition.strip() == 'python_version >= "0"':
                condition = ""
        kept.append(f"{body.strip()} {mark} {condition.strip()}".strip(" ;"))
    return kept


def _only_extras(requires: Iterable[str], extras: set[str]) -> list[str]:
    return _with_extras(
        [line for line in requires if "extra" in line.partition(";")[2]], extras
    )


# Simple named requirements only. Options, paths and addresses in a file from a
# stranger's tree must not reach uv.
_PLAIN_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*(\s*\[[\w.,\s-]*\])?\s*"
    r"(\(?\s*(~=|[=!<>]=?=?)[\w\s.*+!,=<>~()-]*)?(\s*;[^@/\\$#]*)?"
)


def _is_plain(line: str) -> bool:
    """One line, one name, no option after it."""
    return (
        line.isprintable() and re.search(r"\s-", line) is None
        and _PLAIN_RE.fullmatch(line) is not None
    )


def _plain(lines: Iterable[object]) -> list[str]:
    cleaned = (
        re.sub(r"(^|\s)#.*|\s--hash.*|\\$", "", line).strip()
        for line in lines if isinstance(line, str)
    )
    return [line for line in cleaned if _is_plain(line)]


def _applying(requires: Iterable[str], extras: set[str]) -> list[str]:
    """``_with_extras`` for metadata the compared code wrote itself.

    uv reads the same metadata from the wheel, so an address or an option in it
    must end the check here. Left out quietly are only those of an extra nobody
    asked for, which uv does not follow either.
    """
    requires = list(requires)
    for line in requires:
        if _is_plain(line):
            continue
        extra = _EXTRA_RE.fullmatch(line.rpartition(";")[2].strip())
        if not line.isprintable() or extra is None or _normal(extra[2]) in extras:
            raise CheckError(
                f"The package asks for something other than a named release: {line[:200]!r}"
            )
    return [line for line in _with_extras(requires, extras) if _is_plain(line)]


def _toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}


def _table(data: object, *keys: str) -> dict[str, Any]:
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def _items(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


_TEST_GROUPS = ("test", "tests", "testing", "unittest", "test-base", "pytest")
_TEST_FILES = (
    "requirements-test.txt", "requirements-tests.txt", "test-requirements.txt",
    "requirements_test.txt", "test_requirements.txt", "requirements/test.txt",
    "requirements/tests.txt", "requirements/testing.txt", "requirements/pytest.txt",
    "tests/requirements.txt", "test/requirements.txt", "requirements/test.in",
    "requirements-dev.txt",
)
# Test helpers many projects list only in a tool's own config; used when a test
# file imports them.
_TEST_IMPORTS = {
    "hypothesis": "hypothesis", "pytest_asyncio": "pytest-asyncio", "pretend": "pretend",
    "pytest_mock": "pytest-mock", "trustme": "trustme", "freezegun": "freezegun",
    "parameterized": "parameterized", "objgraph": "objgraph", "psutil": "psutil",
    "testpath": "testpath", "mock": "mock", "attr": "attrs", "dateutil": "python-dateutil",
}


def _group(groups: dict[str, Any], name: str, seen: frozenset[str] = frozenset()) -> list[str]:
    """A dependency group with the groups it includes."""
    found: list[str] = []
    for item in _items(next((v for k, v in groups.items() if _normal(k) == name), None)):
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict) and isinstance(item.get("include-group"), str):
            inner = _normal(item["include-group"])
            if inner not in seen:
                found += _group(groups, inner, seen | {name})
    return found


def requirements_of_tests(source: Path, requires: Sequence[str]) -> list[str]:
    """What the tests in ``source`` seem to need, from every usual place."""
    project = _toml(source / "pyproject.toml")
    found = _only_extras(requires, set(_TEST_GROUPS))
    for name in _TEST_GROUPS:
        found += _group(_table(project, "dependency-groups"), name)
    for name in _TEST_FILES:
        path = source / name
        if path.is_file():
            found += path.read_text(encoding="utf-8", errors="replace").splitlines()
    imported: set[str] = set()
    for path in _python_tests(source):
        text = path.read_text(encoding="utf-8", errors="replace")
        imported |= set(re.findall(r"^\s*(?:import|from)\s+(\w+)", text, re.M))
        if "pytest.mark.asyncio" in text or "asyncio_mode" in text:
            imported.add("pytest_asyncio")
    found += [package for name, package in _TEST_IMPORTS.items() if name in imported]
    return list(dict.fromkeys(_plain(found)))


# Extras that serve the project's developers, not its users.
_NOT_FOR_USERS = re.compile(
    r"all|full|complete|(.*[-_.])?(tests?|testing|dev|develop|development|docs?|documentation|"
    r"lint|linting|typing|types|mypy|style|build|release|ci|coverage|benchmarks?|examples?)"
)
# Gigabytes, or of no use without special hardware.
_TOO_HEAVY = re.compile(
    r"torch.*|tensorflow.*|jax.*|nvidia.*|cu(py|da).*|vllm|triton|paddle.*|mxnet|xformers|"
    r"bitsandbytes|deepspeed|pyspark|apache-airflow.*|ray|opencv.*|pyqt.*|pyside.*|vtk"
)


def requirements_of_extras(source: Path, requires: Sequence[str]) -> list[str]:
    """What the package can use when a user has it: its optional dependencies."""
    names = {_normal(match[2]) for line in requires for match in _EXTRA_RE.finditer(line)}
    declared = _table(_toml(source / "pyproject.toml"), "project", "optional-dependencies")
    wanted = {name for name in names if not _NOT_FOR_USERS.fullmatch(name)}
    found = _only_extras(requires, wanted)
    for name, lines in declared.items():
        if not _NOT_FOR_USERS.fullmatch(_normal(name)):
            found += [line for line in _items(lines) if isinstance(line, str)]
    return [
        line for line in dict.fromkeys(_plain(found))
        if not _TOO_HEAVY.fullmatch(_normal(re.match(r"[\w.-]+", line)[0]))
    ]


def _python_tests(source: Path) -> Iterator[Path]:
    for path in sorted(source.rglob("*.py")):
        if path.is_file() and kind_of(path.relative_to(source).as_posix()) == "test":
            yield path


# -- building, inside the sandbox ------------------------------------------------

_BUILD_CODE = """\
import importlib, json, os, sys
job = json.loads(sys.argv[1])
os.chdir(job["source"])
sys.path[:0] = [os.path.join(job["source"], item) for item in job["path"]]
name, _, attributes = job["backend"].partition(":")
backend = importlib.import_module(name)
for item in filter(None, attributes.split(".")):
    backend = getattr(backend, item)
if job["step"] == "requires":
    hook = getattr(backend, "get_requires_for_build_wheel", None)
    answer = list(hook(None)) if hook else []
else:
    answer = backend.build_wheel(job["out"], None, None)
with open(os.path.join(job["out"], "answer.json"), "w") as handle:
    json.dump(answer, handle)
"""


def build_wheel(
    source: Path, work: Path, resolver: _Resolver, sandbox: Sandbox,
    also: Sequence[str] = (),
) -> Path:
    """Build ``source`` without network inside the sandbox; returns the wheel."""
    system = _table(_toml(source / "pyproject.toml"), "build-system")
    if not system and not (source / "setup.py").is_file():
        raise CheckError("no build configuration (pyproject.toml or setup.py)")
    requires = _plain(_items(system.get("requires"))) or ["setuptools"]
    backend = system.get("build-backend")
    if not isinstance(backend, str):
        backend = "setuptools.build_meta:__legacy__"
    path = [item for item in _items(system.get("backend-path")) if isinstance(item, str)]
    place = work / "tree"
    shutil.copytree(source, place / "source")
    (place / "out").mkdir()
    roomy = sandbox.with_limits(processes=512, memory_mb=6144, scratch_mb=4096)

    def step(name: str, python: Path) -> object:
        job = {
            "step": name, "source": str(place / "source"), "out": str(place / "out"),
            "backend": backend, "path": path,
        }
        done = roomy.run(
            [str(python), "-c", _BUILD_CODE, json.dumps(job)],
            read=[python.parent.parent], write=place, timeout=900,
            env={
                "PYTHONDONTWRITEBYTECODE": "0", "SOURCE_DATE_EPOCH": "1577836800",
                # The tree has no Git history; tools that read the version from
                # it get the same made-up one on both sides.
                "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.1", "PDM_BUILD_SCM_VERSION": "0.0.1",
                "POETRY_DYNAMIC_VERSIONING_BYPASS": "0.0.1", "PBR_VERSION": "0.0.1",
            },
        )
        if done.exit_code != 0:
            why = done.stopped or ("time ran out" if done.timed_out else "")
            raise CheckError(why or _last_lines(done.stderr or done.stdout, 4))
        answer = place / "out" / "answer.json"
        if answer.is_symlink() or not answer.is_file():
            raise CheckError("the build gave no answer")
        return json.loads(answer.read_text())

    try:
        wanted = [*requires, *also]
        lock = resolver.lock(wanted, f"b-{work.name}")
        python = resolver.install(lock, work / "env")
        more = _plain(_items(step("requires", python)))
        if more:
            python = resolver.install(
                resolver.lock([*wanted, *more], f"b-{work.name}"), work / "env2"
            )
        name = step("wheel", python)
    except (ValueError, RecursionError) as exc:
        raise CheckError(f"the build gave a broken answer: {exc}") from exc
    # The name comes from the build: one plain file of the output directory.
    if not isinstance(name, str) or not re.fullmatch(r"[\w.+!-]+\.whl", name):
        raise CheckError("the build gave no wheel")
    built, kept = place / "out" / name, work / name
    if built.is_symlink() or not built.is_file():
        raise CheckError("the build gave no wheel")
    shutil.copyfile(built, kept, follow_symlinks=False)
    return kept


def _build_dated(
    source: Path, work: Path, resolver: _Resolver, sandbox: Sandbox
) -> Path:
    """Build with the tools of the release's time, then with today's: an old
    release may need old tools, or an interpreter those tools never knew."""
    try:
        return build_wheel(source, work / "then", resolver, sandbox)
    except CheckError:
        if not resolver.before:
            raise
    return build_wheel(source, work / "now", replace(resolver, before=""), sandbox)


def _wheel_metadata(wheel: Path) -> tuple[str, list[str], str]:
    """(name, Requires-Dist, Requires-Python) of a wheel file."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            # Exactly one: with two, uv could read the other one.
            (name,) = (
                item for item in archive.namelist()
                if re.fullmatch(r"[^/]+\.dist-info/METADATA", item)
            )
            found = BytesParser().parsebytes(archive.read(name), headersonly=True)
    except (ValueError, zipfile.BadZipFile, OSError, KeyError) as exc:
        raise CheckError(f"{wheel.name} is not a readable wheel") from exc
    title = str(found.get("Name", ""))
    if not _NAME_RE.fullmatch(title) or "[" in title:
        raise CheckError(f"{wheel.name} has no usable package name")
    return (
        title, [str(i) for i in found.get_all("Requires-Dist") or []],
        str(found.get("Requires-Python") or ""),
    )


# -- reading what got installed ----------------------------------------------------


def _site_packages(python: Path) -> Path:
    found = sorted((python.parent.parent / "lib").glob("python3*/site-packages"))
    if not found:
        raise CheckError("The environment has no site-packages directory.")
    return found[0]


def _dist_info(python: Path, name: str) -> Path | None:
    for path in _site_packages(python).glob("*.dist-info"):
        if _normal(path.name.removesuffix(".dist-info").rsplit("-", 1)[0]) == _normal(name):
            return path
    return None


_MODULE_FILE = re.compile(r"([A-Za-z_]\w*)\.(?:py|pyc|(?:[\w.-]+\.)?so)")


def modules_of(paths: Iterable[str]) -> list[str]:
    """Import names among installed files; a namespace package gives the first
    names below it that hold code."""
    files = [tuple(path.split("/")) for path in paths]
    files = [
        parts for parts in files
        if _MODULE_FILE.fullmatch(parts[-1])
        and all(part.isidentifier() for part in parts[:-1]) and "__pycache__" not in parts
    ]
    found: set[str] = set()

    def look(level: tuple[str, ...]) -> None:
        depth = len(level)
        inside = [parts for parts in files if parts[:depth] == level]
        direct = {
            _MODULE_FILE.fullmatch(parts[-1])[1] for parts in inside if len(parts) == depth + 1
        }
        if level and "__init__" in direct:
            found.add(".".join(level))
            return
        found.update(".".join((*level, name)) for name in direct)
        for name in {parts[depth] for parts in inside if len(parts) > depth + 1}:
            look((*level, name))

    look(())
    return sorted(found, key=lambda name: (name.startswith("_"), name))


def _installed_modules(python: Path, name: str) -> list[str]:
    info = _dist_info(python, name)
    record = info / "RECORD" if info else None
    if record is None or record.is_symlink() or not record.is_file():
        return []
    lines = record.read_text(encoding="utf-8", errors="replace").splitlines()
    return modules_of(line.rsplit(",", 2)[0].strip('"') for line in lines)


def _description(python: Path, name: str) -> str:
    info = _dist_info(python, name)
    path = info / "METADATA" if info else None
    if path is None or path.is_symlink() or not path.is_file():
        return ""
    found = HeaderParser().parsestr(path.read_text(encoding="utf-8", errors="replace"))
    body = found.get_payload()
    return body if isinstance(body, str) else ""


# -- what changed --------------------------------------------------------------------

_CODE = {
    ".py", ".pyi", ".pyx", ".pxd", ".pxi", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
    ".hh", ".rs", ".go", ".js", ".ts", ".tsx", ".jsx", ".java", ".rb", ".sh",
}
_PACKAGING = {".toml", ".cfg", ".ini", ".in", ".lock", ".json", ".yaml", ".yml", ".typed"}
_TEXT = {".md", ".rst", ".txt", ".html", ".css", ".ipynb", ""}
_NEWS_RE = re.compile(
    r"(news|changes?|change-?_?logs?|(version[-_]?|release[-_]?)?history|releases?([-_]?notes?)?|what-?s-?_?new)"
    r"(\.d)?([-_.]?v?\d.*)?", re.I,
)


def kind_of(path: str) -> str:
    """"code", "packaging", "test" or "docs" for a source-relative path."""
    pure = PurePosixPath(path)
    folders = {part.lower() for part in pure.parts[:-1]}
    name = pure.name.lower()
    if folders & {"test", "tests", "_tests", "test_data", "testdata"} or re.fullmatch(
        r"(test_.*|.*_tests?|conftest|tests?)\.pyi?", name
    ):
        return "test"
    if folders & {"doc", "docs", "example", "examples", "benchmark", "benchmarks"}:
        return "docs"
    if name in {"setup.py", "noxfile.py", "tasks.py"} or pure.suffix in _PACKAGING:
        return "packaging"
    return "code" if pure.suffix.lower() in _CODE else "docs"


def _generated(path: Path) -> bool:
    try:
        if path.stat().st_size > _MAX_DIFF_FILE:
            return True
        with path.open("rb") as handle:
            head = handle.read(600)
    except OSError:
        return False
    return b"Generated by Cython" in head or b"@generated" in head


def _files(tree: Path) -> dict[str, Path]:
    found = {}
    for folder, folders, names in os.walk(tree):
        folders[:] = [f for f in folders if f != "__pycache__" and not f.endswith(".egg-info")]
        for name in names:
            path = Path(folder, name)
            if not path.is_symlink() and name != "PKG-INFO":
                found[path.relative_to(tree).as_posix()] = path
    return found


def _git_diff(root: Path, old: str, new: str, context: int) -> str:
    """One file's diff, free of anyone's Git settings and attributes."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(root.parent),
        "LC_ALL": "C",
    }
    argv = [
        "git", "diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-color",
        "--no-prefix", "--no-renames", f"-U{context}", "--", old, new,
    ]
    try:
        done = _sync_run(argv, timeout=60, cwd=root, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"Cannot compare the two sources: {exc}") from exc
    return done.stdout.decode("utf-8", "replace")


def _compare(root: Path, modules: Sequence[str], notes: _Notes) -> tuple[list[str], str]:
    """(changed paths, code first; unified diff of the code)."""
    trees = {side: _files(root / side / "src") for side in _SIDES}
    changed = [
        path for path in sorted({*trees["old"], *trees["new"]})
        if not _same_file(trees["old"].get(path), trees["new"].get(path))
    ]
    made = {
        path for path in changed
        if any(path in trees[side] and _generated(trees[side][path]) for side in _SIDES)
    }
    tops = {name.split(".")[0] for name in modules}

    def order(path: str) -> tuple[int, int, str]:
        kind = ("code", "packaging", "test", "docs").index(kind_of(path))
        parts = PurePosixPath(path).with_suffix("").parts
        return (4 if path in made else kind, 0 if tops & set(parts) else 1, path)

    changed.sort(key=order)
    code = [path for path in changed if kind_of(path) == "code" and path not in made]
    if made:
        notes.add(f"{len(made)} generated or very large changed files are not in the diff.")

    def one(path: str) -> str:
        sides = [
            f"{side}/src/{path}" if path in trees[side] else os.devnull for side in _SIDES
        ]
        return _git_diff(root, *sides, context=5)

    with worker_pool(8) as pool:
        return changed, "".join(pool.map(one, code))


def _same_file(old: Path | None, new: Path | None) -> bool:
    if old is None or new is None:
        return False
    return old.stat().st_size == new.stat().st_size and old.read_bytes() == new.read_bytes()


def _news_rank(path: str) -> int | None:
    """0 for a changelog itself, 1 for a file of a changelog directory."""
    pure = PurePosixPath(path)
    if pure.suffix.lower() not in {".md", ".rst", ".txt", ".html", ""}:
        return None
    if _NEWS_RE.fullmatch(pure.stem if pure.suffix else pure.name):
        return 0
    return 1 if any(_NEWS_RE.fullmatch(part) for part in pure.parts[:-1]) else None


def announcement(root: Path, descriptions: tuple[str, ...] = ()) -> str:
    """What the author wrote about the change: lines added to changelogs, or to
    the package description when there is no changelog. "" when there is nothing.
    """
    old, new = root / "old" / "src", root / "new" / "src"
    ranked = sorted(
        (rank, path) for path in _files(new) if (rank := _news_rank(path)) is not None
    )
    parts = []
    for _, path in ranked:
        if (new / path).stat().st_size > _MAX_DIFF_FILE:
            continue
        before = f"old/src/{path}" if (old / path).is_file() else os.devnull
        if before != os.devnull and _same_file(old / path, new / path):
            continue
        added = _added(_git_diff(root, before, f"new/src/{path}", context=0))
        if added:
            parts.append(f"From {path}:\n\n{added}")
    if not parts and len(descriptions) == 2 and all(descriptions):
        names = ("old", "new")
        for name, text in zip(names, descriptions, strict=True):
            (root / f".description-{name}").write_text(text)
        added = _added(_git_diff(root, ".description-old", ".description-new", context=0))
        for name in names:
            (root / f".description-{name}").unlink()
        if added:
            parts.append(f"From the package description:\n\n{added}")
    text = "\n\n".join(parts)
    if len(text) > _MAX_ANNOUNCEMENT:
        text = text[:_MAX_ANNOUNCEMENT] + "\n[cut here: the announcement is longer]"
    return text


def _added(diff: str) -> str:
    lines = [
        line[1:] for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++ ")
    ]
    return "\n".join(lines).strip()


# -- the check directory ---------------------------------------------------------------


def _open_root(root: Path) -> Path:
    """An absolute check directory without remains of an earlier attempt."""
    root = Path(os.path.realpath(root))
    parts = [root / name for name in (*_SIDES, "tools", "optional", ".work")]
    if not (root / _MARKER).is_file() and root.exists() and any(root.iterdir()):
        raise CheckError(f"{root} already holds other files; choose an empty directory.")
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / _MARKER).write_text("made by syncmill check\n")
        # Its content is neither the person's project nor worth committing.
        (root / ".gitignore").write_text("*\n")
        for part in parts:
            if part.exists():
                shutil.rmtree(part)
        (root / PAIR_FILE).unlink(missing_ok=True)
        (root / ".work").mkdir()
        for side in _SIDES:
            (root / side).mkdir()
    except OSError as exc:
        raise CheckError(f"Cannot prepare {root}: {exc}") from exc
    return root


def tools_path(pair: Pair) -> Path:
    """Directory with pytest and the old version's test requirements.

    Kept out of both environments so it cannot hide a dependency the package
    forgot to declare. Put it on PYTHONPATH to run tests, and in ``read``.
    """
    return pair.root / "tools"


def _install_tools(
    resolver: _Resolver, wanted: list[str], locks: Sequence[str], name: str,
    sandbox: Sandbox, notes: _Notes,
) -> None:
    pins = [_pins(lock) for lock in locks]
    prefer = _without(locks[0], {_normal(name)})
    wanted = [item for item in wanted if _normal(re.match(r"[\w.-]+", item)[0]) != _normal(name)]

    # Test tools need not be of the release's time: an old pytest may not know
    # this Python. They are when that works, since the tests were written for it.
    resolver = replace(resolver, supply=None)
    today = replace(resolver, before="")

    def attempt(items: Sequence[str], label: str) -> str | None:
        for source in dict.fromkeys((resolver, today)):
            try:
                return source.lock(["pytest", *items], label, prefer)
            except CheckError:
                continue
        return None

    lock = attempt(wanted, "tools")
    if lock is None:  # one bad requirement must not cost the others
        with worker_pool(8) as pool:
            answers = list(pool.map(
                lambda pair: attempt([pair[1]], f"tools-{pair[0]}"), enumerate(wanted)
            ))
        good = [item for item, answer in zip(wanted, answers, strict=True) if answer]
        bad = [item for item in wanted if item not in good]
        lock = attempt(good, "tools") or attempt([], "tools")
        notes.add(f"Test requirements that could not be installed: {', '.join(bad or wanted)}.")
    if lock is None:
        notes.add("pytest could not be installed; the old tests cannot run.")
        (resolver.root / "tools").mkdir(exist_ok=True)
        return
    tools = resolver.root / "tools"

    def install(lock: str) -> int:
        """Whatever both environments already have, in the same version, stays theirs."""
        shared = {
            item for item, pin in _pins(lock).items()
            if all(own.get(item) == pin for own in pins)
        }
        needed = _without(lock, {*shared, _normal(name)})
        if len(_pins(needed)) > _MAX_TOOLS:
            return len(_pins(needed))
        today.install_into(needed, tools)
        return 0

    # Some projects test against every framework there is: gigabytes that say
    # nothing about the change. Then the tests run with pytest alone.
    try:
        too_many = install(lock)
        why = f"they need {too_many} more packages"
    except CheckError as exc:
        too_many, why = -1, str(exc)
    if too_many:
        notes.add(f"The test requirements were left out ({why}); tests that need them do not run.")
        shutil.rmtree(tools, ignore_errors=True)
        plain = attempt([], "tools")
        if plain is None:
            tools.mkdir(exist_ok=True)
            return
        install(plain)
    _compile(sandbox, Path(resolver.python), tools)


def optional_path(pair: Pair) -> Path:
    """Directory with the package's optional dependencies and a type checker.

    Apart from both environments, because a package may act differently when an
    optional dependency is there; a script asks for it (``check_replay``)."""
    return pair.root / "optional"


def optional_packages(pair: Pair) -> tuple[str, ...]:
    """Names of what is in ``optional_path``."""
    folder = optional_path(pair)
    if not folder.is_dir():
        return ()
    return tuple(sorted(
        path.name.removesuffix(".dist-info").rpartition("-")[0].replace("_", "-").lower()
        for path in folder.glob("*.dist-info")
    ))


def _install_optional(
    resolver: _Resolver, wanted: Sequence[str], locks: Sequence[str], name: str,
    sandbox: Sandbox, notes: _Notes,
) -> None:
    """A convenience for the hunters: whatever goes wrong here is a note."""
    present = {_normal(name), *(item for lock in locks for item in _pins(lock))}
    resolver = replace(resolver, supply=None)
    prefer = _without(locks[1], {_normal(name)})
    wanted = [
        item for item in wanted if _normal(re.match(r"[\w.-]+", item)[0]) not in present
    ][:40]

    def lock(number_item: tuple[int, str]) -> dict[str, str] | None:
        try:
            pins = _pins(resolver.lock([number_item[1]], f"optional-{number_item[0]}", prefer))
        except CheckError:
            return None
        return {item: pin for item, pin in pins.items() if item not in present}

    items = [*_CHECKERS, *wanted]
    with worker_pool(8) as pool:
        found = list(pool.map(lock, enumerate(items)))
    # The cheapest first, so that one big one does not cost the others.
    chosen: list[str] = []
    size: set[str] = set()
    left_out = []
    first = len(_CHECKERS)
    order = sorted(range(first, len(items)), key=lambda i: len(found[i] or ()))
    for index in [*range(first), *order]:
        pins, item = found[index], items[index]
        if pins is None or len(size | set(pins)) > _MAX_OPTIONAL:
            left_out.append(item)
            continue
        size |= set(pins)
        chosen.append(item)
    if left_out:
        notes.add(f"Optional packages that were not installed: {', '.join(left_out[:12])}.")
    target = resolver.root / "optional"
    for some in (chosen, ["mypy"]):
        try:
            whole = _without(resolver.lock(some, "optional", prefer), present)
            resolver.install_into(whole, target)
        except CheckError as exc:
            notes.add(f"The optional packages could not be installed together ({exc}).")
            shutil.rmtree(target, ignore_errors=True)
            continue
        _compile(sandbox, Path(resolver.python), target)
        return


def _compile(sandbox: Sandbox, python: Path, tree: Path) -> None:
    """Byte-compile once, so that not every probe pays for it. ``-S`` and the
    compiler itself run none of the installed code."""
    sandbox.with_limits(scratch_mb=4096).run(
        [str(python), "-I", "-S", "-m", "compileall", "-q", "-j", "2", str(tree)],
        read=[python.parent.parent], write=tree, timeout=300,
    )


def _compare_locks(locks: Sequence[str], name: str, notes: _Notes) -> None:
    old, new = (_pins(lock) for lock in locks)
    for pins in (old, new):
        pins.pop(_normal(name), None)
    for item in sorted({*old, *new}):
        if item not in new:
            notes.add(f"Only the old version installs {item} ({old[item]}).")
        elif item not in old:
            notes.add(f"Only the new version installs {item} ({new[item]}).")
        elif old[item] != new[item]:
            notes.add(
                f"The versions do not accept the same {item}: "
                f"old uses {old[item]}, new uses {new[item]}."
            )


def _lock_sides(
    resolver: _Resolver, name: str, targets: Sequence[str], requires: Sequence[Sequence[str]],
    notes: _Notes,
) -> list[str]:
    """Exact versions for both sides, equal wherever both accept them.

    ``targets`` pin the package itself, ``requires`` are its dependencies.
    """
    try:
        together = resolver.lock([*requires[0], *requires[1]], "both")
    except CheckError:
        # No single set suits both: the new side chooses, the old side follows
        # as far as it can.
        notes.add("The two versions cannot share one set of dependencies.")
        together = resolver.lock([targets[1]], "new")
    together = _without(together, {_normal(name)})
    with worker_pool(2) as pool:
        locks = list(pool.map(
            lambda i: resolver.lock([targets[i]], _SIDES[i], together), range(2)
        ))
    _compare_locks(locks, name, notes)
    return locks


def _finish(
    root: Path, name: str, versions: Sequence[str], pythons: Sequence[Path],
    modules: Sequence[str], notes: _Notes, *, messages: str = "", released: bool = False,
) -> Pair:
    changed, diff = _compare(root, modules, notes)
    described = () if messages else tuple(_description(item, name) for item in pythons)
    text = announcement(root, described)
    if not text and messages:
        notes.add("No changelog entry about this change was found, only its commit messages.")
    elif not text:
        notes.add("No changelog entry or commit message about this change was found.")
    if messages:
        text = "\n\n".join(filter(None, [text, f"From the commit messages:\n\n{messages}"]))
    (root / "change.diff").write_text(diff)
    (root / "announcement.md").write_text(text)
    sides = [
        Side(side, version, root / side, python, root / side / "src")
        for side, version, python in zip(_SIDES, versions, pythons, strict=True)
    ]
    pair = Pair(
        name, root, *sides, tuple(modules), tuple(changed), text, root / "change.diff",
        released,
    )
    shutil.rmtree(root / ".work", ignore_errors=True)
    write_runner(root)
    _save_pair(pair, notes.lines)
    return pair


def _save_pair(pair: Pair, notes: Sequence[str]) -> None:
    record = {
        "schema_version": 1, "name": pair.name, "modules": list(pair.modules),
        "changed": list(pair.changed), "notes": list(notes),
        "versions": {side: pair.side(side).version for side in _SIDES},
        "released": pair.released,
    }
    pending = pair.root / f"{PAIR_FILE}.tmp"
    pending.write_text(json.dumps(record, indent=1) + "\n")
    os.replace(pending, pair.root / PAIR_FILE)


def _read_record(root: Path) -> dict[str, Any]:
    try:
        record = json.loads((root / PAIR_FILE).read_text())
        if record["schema_version"] != 1:
            raise ValueError("written by another version")
        return record
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CheckError(f"{root} holds no prepared check: {exc}") from exc


def load_pair(root: Path) -> Pair:
    """The pair a finished ``prepare_*`` call left in ``root``."""
    root = Path(os.path.realpath(root))
    record = _read_record(root)
    sides = [
        Side(
            side, record["versions"][side], root / side,
            root / side / "venv" / "bin" / "python", root / side / "src",
        )
        for side in _SIDES
    ]
    return Pair(
        record["name"], root, *sides, tuple(record["modules"]), tuple(record["changed"]),
        (root / "announcement.md").read_text(), root / "change.diff",
        bool(record.get("released", False)),
    )


def pair_notes(pair: Pair) -> tuple[str, ...]:
    """What the preparation had to choose or leave out, one line each."""
    try:
        return tuple(_read_record(pair.root)["notes"])
    except CheckError:
        return ()


def write_runner(root: Path) -> Path:
    """Write ``<root>/run``, the way to try a script by hand on one side."""
    package = str(Path(__file__).resolve().parent.parent)
    code = (
        f"import sys; sys.path.insert(0, {package!r}); "
        "from syncmill.check_replay import run_command; "
        f"sys.exit(run_command({str(root)!r}, sys.argv[1:]))"
    )
    path = root / "run"
    path.write_text(
        "#!/bin/sh\n"
        "# ./run old script.py    run it on the old version, in the sandbox\n"
        "# ./run new script.py    the same on the new version\n"
        "# ./run both script.py   replay it on both and say whether they differ\n"
        f"exec {shlex.quote(sys.executable)} -I -c {shlex.quote(code)} \"$@\"\n"
    )
    path.chmod(0o755)
    return path


# -- two releases --------------------------------------------------------------------------


def prepare_packages(
    name: str, old: str, new: str, root: Path, *, sandbox: Sandbox
) -> Pair:
    """Install ``name==old`` and ``name==new`` from PyPI under ``root``.

    ``name`` may carry extras (``ipython[matplotlib]``).
    """
    _uv_program()
    match = _NAME_RE.fullmatch(name.strip())
    if match is None:
        raise CheckError(f"Not a package name: {name!r}")
    for version in (old, new):
        if not _VERSION_RE.fullmatch(version):
            raise CheckError(f"Not a version: {version!r}")
    extras = sorted({_normal(item.strip()) for item in (match[2] or "").split(",")} - {""})
    notes = _Notes()
    with worker_pool(2) as pool:
        releases = list(pool.map(lambda version: _release(match[1], version), (old, new)))
    if releases[0].version == releases[1].version:
        raise CheckError(f"Both versions are {releases[0].version}.")
    minors = _suited_minors(releases)
    both = f"{releases[0].name} {releases[0].version} and {releases[1].version}"
    if not minors:
        raise CheckError(f"No single Python version runs both {both}.")
    root = _open_root(root)
    label = f"{releases[1].name}[{','.join(extras)}]" if extras else releases[1].name
    for release in releases:
        if release.yanked is not None:
            reason = f": {release.yanked}" if release.yanked else ""
            notes.add(f"{release.name} {release.version} was withdrawn from PyPI{reason}.")

    with worker_pool(2) as pool:
        list(pool.map(
            lambda pair: _package_source(pair[1], root / pair[0] / "src", notes),
            zip(_SIDES, releases, strict=True),
        ))
    dates = [release.first_upload for release in releases]
    before = ""
    if all(dates):
        # A day later, so that packages released together with this one count.
        before = (max(dates) + dt.timedelta(days=1)).isoformat()
    needs = [
        _with_extras(release.requires, set(extras)) for release in releases
    ]
    # Metadata alone does not list requirements for very old source releases.
    problem: CheckError | None = None
    specs = [release.requires_python for release in releases]
    for python in _interpreters(specs, root, minors):
        resolver = _Resolver(root, python, before, _normal(match[1]))
        resolver = replace(resolver, supply=_Supplier(resolver, sandbox, notes))
        try:
            targets = [f"{label}=={release.version}" for release in releases]
            built_needs = list(needs)
            for index, release in enumerate(releases):
                if release.file("bdist_wheel") is None:
                    targets[index], built_needs[index] = _built_target(
                        label, root / _SIDES[index] / "src",
                        root / ".work" / f"{_SIDES[index]}-{Path(python).name}",
                        resolver, sandbox, set(extras), notes,
                    )
            locks = _lock_sides(resolver, match[1], targets, built_needs, notes)
            break
        except CheckError as exc:
            problem = problem or exc
    else:
        raise problem or CheckError(
            f"{both} need another Python than those found here. "
            f"Add one with: uv python install 3.{max(m for m in minors if m < 15 or m == min(minors))}"
        )
    tests = requirements_of_tests(root / "old" / "src", releases[0].requires)
    pythons = _install_all(
        resolver, locks, tests, match[1], sandbox, notes,
        optional=requirements_of_extras(root / "new" / "src", releases[1].requires),
    )
    modules = list(dict.fromkeys(
        item for python in reversed(pythons) for item in _installed_modules(python, match[1])
    ))
    modules.sort(key=lambda item: item.split(".")[-1].startswith("_"))
    return _finish(
        root, label, [release.version for release in releases], pythons, modules, notes, released=True,
    )


def _suited_minors(releases: Sequence[_Release]) -> set[int]:
    """Python 3 minor versions both releases say they install on."""
    minors = set(range(8, 40))
    for release in releases:
        minors &= _wheel_minors(release) or minors
        minors = {m for m in minors if _accepts(release.requires_python, (3, m, 99))}
    return minors


def _package_source(release: _Release, target: Path, notes: _Notes) -> None:
    item = release.file("sdist")
    if item is None:
        item = release.file("bdist_wheel")
        notes.add(f"{release.version} has no source release; its wheel is read instead.")
    if item is None:
        raise CheckError(f"{release.name} {release.version} has no usable file on PyPI.")
    extract_archive(_download(item), item["filename"], target)


def _built_target(
    label: str, source: Path, work: Path, resolver: _Resolver, sandbox: Sandbox,
    extras: set[str], notes: _Notes,
) -> tuple[str, list[str]]:
    """Requirement line and dependencies of a version that only has a source."""
    try:
        wheel = _build_dated(source, work, resolver, sandbox)
    except CheckError as exc:
        raise CheckError(
            f"{source.parent.name} version has no wheel on PyPI and does not build "
            f"without network: {exc}"
        ) from exc
    name, requires, _ = _wheel_metadata(wheel)
    if _normal(name) != _normal(label.split("[")[0]):
        raise CheckError(f"The build gave another package: {name}")
    notes.add(f"The {source.parent.name} version has no wheel; it was built here.")
    return f"{label} @ {wheel.as_uri()}", _applying(requires, extras)


def _install_all(
    resolver: _Resolver, locks: Sequence[str], tests: list[str], name: str,
    sandbox: Sandbox, notes: _Notes, prepared: Callable[[int, Path], None] | None = None,
    optional: Sequence[str] = (),
) -> list[Path]:
    root = resolver.root

    def side(index: int) -> Path:
        python = resolver.install(locks[index], root / _SIDES[index] / "venv")
        if prepared is not None:
            prepared(index, python)
        link = _link_target(python)
        _compile(sandbox, python, _site_packages(python))
        _same_interpreter(python, link)
        return python

    with worker_pool(4) as pool:
        tools = pool.submit(_install_tools, resolver, tests, locks, name, sandbox, notes)
        more = pool.submit(_install_optional, resolver, optional, locks, name, sandbox, notes)
        pythons = list(pool.map(side, range(2)))
        tools.result()
        more.result()
    return pythons


# -- two states of a repository -------------------------------------------------------------


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """Read-only Git: no hooks, no lock on the person's index, no pager."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), "-c", "core.fsmonitor=false", *args],
            capture_output=True, timeout=300, env=env, check=False,
            **({"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"Git did not answer: {exc}") from exc
    if done.returncode != 0:
        raise CheckError(_last_lines(done.stderr.decode("utf-8", "replace"), 2) or "Git failed.")
    return done.stdout


def _commit(repo: Path, name: str) -> str:
    try:
        found = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
                     f"{name}^{{commit}}")
    except CheckError:
        raise CheckError(f"{repo} has no commit named {name!r}.") from None
    return found.decode().strip()


def _commit_entries(repo: Path, commit: str) -> Iterator[_Entry]:
    """The files of a commit as stored: no filters, no attributes."""
    rows = []
    for row in _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if row:
            info, _, path = row.partition(b"\t")
            mode, kind, digest = info.split()
            if kind == b"blob":
                rows.append((mode, digest, os.fsdecode(path)))
    if len(rows) > _MAX_TREE_FILES:
        raise CheckError(f"The repository has more than {_MAX_TREE_FILES} files.")
    for start in range(0, len(rows), 500):
        part = rows[start : start + 500]
        data = _git(repo, "cat-file", "--batch", stdin=b"\n".join(r[1] for r in part) + b"\n")
        at = 0
        for mode, digest, path in part:
            end = data.index(b"\n", at)
            header = data[at:end].split()
            if len(header) != 3 or header[0] != digest:
                raise CheckError(f"Git cannot read {path} (a partial clone?).")
            size = int(header[2])
            body = data[end + 1 : end + 1 + size]
            at = end + size + 2
            if mode == b"120000":
                yield _Entry(path, link=os.fsdecode(body))
            else:
                yield _Entry(path, lambda body=body: body, size, mode == b"100755")


def _working_entries(repo: Path) -> Iterator[_Entry]:
    """The working tree as it is: tracked and untracked, ignored files left out."""
    names = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for raw in dict.fromkeys(names.split(b"\0")):
        path = os.fsdecode(raw)
        # Git still lists the files of a tracked directory that is a link now,
        # and reading them would read wherever it leads.
        if any((repo / parent).is_symlink() for parent in PurePosixPath(path).parents):
            continue
        full = repo / path
        try:
            info = full.lstat() if path else None
        except OSError:
            continue  # deleted in the working tree
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode):
            yield _Entry(path, link=os.readlink(full))
        elif stat.S_ISREG(info.st_mode):
            yield _Entry(path, full.read_bytes, info.st_size, bool(info.st_mode & 0o100))


def _setup_steps(setup: Sequence[str]) -> tuple[list[str], list[list[str]]]:
    """Split setup lines into packages to fetch and commands to run.

    ``pip install A B`` (or ``uv pip install``) is done by us, from wheels, since
    commands have no network. Everything else runs in the sandbox.
    """
    packages, commands = [], []
    for line in setup:
        try:
            words = shlex.split(line)
        except ValueError as exc:
            raise CheckError(f"Cannot read the setup command {line!r}: {exc}") from exc
        if not words:
            continue
        plain = words[1:] if words[0] == "uv" else words
        if plain[:2] == ["pip", "install"]:
            wanted = plain[2:]
            if not wanted or len(_plain(wanted)) != len(wanted):
                raise CheckError(f"Only package names can be installed in setup: {line!r}")
            packages += wanted
        else:
            commands.append(words)
    return packages, commands


def _project_name(source: Path, repo: Path) -> str:
    name = _table(_toml(source / "pyproject.toml"), "project").get("name")
    if isinstance(name, str) and _NAME_RE.fullmatch(name):
        return name
    return repo.name or "project"


def _source_modules(source: Path) -> tuple[Path, list[str]]:
    """Import root and import names of a tree used without installing it."""
    inner = source / "src"
    base = inner if inner.is_dir() and not (inner / "__init__.py").exists() else source
    names = [
        path for path in _files(base)
        if kind_of(path) == "code" and path.count("/") <= 3
        and (path.count("/") == 0 or (base / path.split("/")[0] / "__init__.py").is_file())
    ]
    return base, modules_of(names)


def prepare_change(
    repo: Path, base: str, head: str | None, root: Path, *,
    sandbox: Sandbox, setup: list[str],
) -> Pair:
    """Export and install two states of a Git repository under ``root``.

    ``head=None`` is the working tree with its untracked files. The person's
    checkout, index and object store are only read. The old state is the point
    where the change left ``base``, so newer commits on ``base`` do not show up
    as things the change undid.
    """
    _uv_program()
    repo = Path(os.path.realpath(repo))
    repo = Path(os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    first, last = _commit(repo, base), _commit(repo, head or "HEAD")
    notes = _Notes()
    try:
        forked = _git(repo, "merge-base", first, last).decode().strip()
    except CheckError:
        forked = first
    if forked != first:
        notes.add(f"Compared with {forked[:12]}, where this change left {base}.")
    if forked == last and head is not None:
        raise CheckError(f"{head} has nothing that {base} does not have.")
    packages, commands = _setup_steps(setup)
    root = _open_root(root)
    trees = [
        write_tree(_commit_entries(repo, forked), root / "old" / "src"),
        write_tree(
            _commit_entries(repo, last) if head else _working_entries(repo),
            root / "new" / "src",
        ),
    ]
    if any(skipped for _, skipped in trees):
        notes.add("Links out of the tree and agent instruction files were left out.")
    if (root / "new" / "src" / ".gitattributes").is_file() and "filter=lfs" in (
        root / "new" / "src" / ".gitattributes"
    ).read_text(errors="replace"):
        notes.add("Files kept in Git LFS are present as pointers only.")
    sources = [root / side / "src" for side in _SIDES]
    name = _project_name(sources[1], repo)
    specs = [
        str(_table(_toml(source / "pyproject.toml"), "project").get("requires-python") or "")
        for source in sources
    ]
    python = next(_interpreters(specs, root), None)
    if python is None:
        raise CheckError(f"No installed Python suits this project ({' and '.join(specs)}).")
    resolver = _Resolver(root, python)
    resolver = replace(resolver, supply=_Supplier(resolver, sandbox, notes))
    if commands:
        _run_setup(commands, packages, sources, resolver, sandbox)
    if all(_same_tree(*sources)):
        raise CheckError("The two states have the same files.")

    def build(index: int) -> Path | CheckError:
        try:
            work = root / ".work" / _SIDES[index]
            work.mkdir()
            return build_wheel(sources[index], work, resolver, sandbox, packages)
        except CheckError as exc:
            return exc

    with worker_pool(2) as pool:
        wheels = list(pool.map(build, range(2)))
    failed = [wheel for wheel in wheels if isinstance(wheel, CheckError)]
    prepared: Callable[[int, Path], None] | None = None
    if failed:
        # Both sides then use their source directory: installing just one of
        # them would compare two ways of installing.
        notes.add(f"The project was not installed but used from its source: {failed[0]}.")
        requires = [_declared(source) for source in sources]
        listed = []
        targets = [[*needs, *packages] for needs in requires]

        def prepared(index: int, installed: Path) -> None:
            folder, _ = _source_modules(sources[index])
            (_site_packages(installed) / "_syncmill_check.pth").write_text(f"{folder}\n")
    else:
        found = [_wheel_metadata(wheel) for wheel in wheels]
        name = found[1][0] or name
        requires = [_applying(item[1], set()) for item in found]
        listed = found[0][1]
        targets = [
            [f"{item[0]} @ {wheel.as_uri()}", *packages]
            for item, wheel in zip(found, wheels, strict=True)
        ]
    together = ""
    try:
        together = resolver.lock([*requires[0], *requires[1], *packages], "both")
    except CheckError:
        notes.add("The two states cannot share one set of dependencies.")
        together = resolver.lock(targets[1], "new")
    together = _without(together, {_normal(name)})
    locks = [
        resolver.lock(target, side, together)
        for side, target in zip(_SIDES, targets, strict=True)
    ]
    _compare_locks(locks, name, notes)
    tests = requirements_of_tests(sources[0], listed)
    pythons = _install_all(
        resolver, locks, tests, name, sandbox, notes, prepared,
        optional=requirements_of_extras(sources[1], [] if failed else found[1][1]),
    )
    if failed:
        modules = [item for source in sources for item in _source_modules(source)[1]]
    else:
        modules = [item for python in pythons for item in _installed_modules(python, name)]
    versions = [forked[:12], last[:12] if head else "working tree"]
    return _finish(
        root, name, versions, pythons, list(dict.fromkeys(modules)),
        notes, messages=_messages(repo, forked, last),
    )


def _same_tree(old: Path, new: Path) -> Iterator[bool]:
    before, after = _files(old), _files(new)
    yield before.keys() == after.keys()
    for path in before:
        yield _same_file(before[path], after.get(path))


def _declared(source: Path) -> list[str]:
    """Dependencies a tree states without being built."""
    listed = _items(_table(_toml(source / "pyproject.toml"), "project").get("dependencies"))
    path = source / "requirements.txt"
    if not listed and path.is_file():
        listed = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return _plain(listed)


def _run_setup(
    commands: Sequence[Sequence[str]], packages: Sequence[str], sources: Sequence[Path],
    resolver: _Resolver, sandbox: Sandbox,
) -> None:
    work = resolver.root / ".work" / "setup"
    lock = resolver.lock([*(packages or ["setuptools"])], "setup")
    python = resolver.install(lock, work)
    roomy = sandbox.with_limits(processes=512, memory_mb=6144, scratch_mb=4096)
    for source in sources:
        for words in commands:
            program = shutil.which(words[0], path=f"{python.parent}:/usr/local/bin:/usr/bin:/bin")
            path = f"{python.parent}:/usr/local/bin:/usr/bin:/bin"
            done = roomy.run(
                [program or words[0], *words[1:]], read=[work], write=source, timeout=900,
                env={"PATH": path},
            )
            if done.exit_code != 0:
                why = done.stopped or _last_lines(done.stderr or done.stdout, 3)
                raise CheckError(
                    f"Setup command {shlex.join(words)!r} failed on the "
                    f"{source.parent.name} side (it has no network): {why}"
                )
        _drop_links(source)


def _messages(repo: Path, old: str, new: str) -> str:
    text = _git(repo, "log", "--no-merges", "--format=%s%n%n%b", f"{old}..{new}", "--")
    return text.decode("utf-8", "replace").strip()[:_MAX_ANNOUNCEMENT]
