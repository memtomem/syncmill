"""Preparing the two sides. uv, PyPI and the sandbox are fakes; archives, trees
and Git are real."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from syncmill import check_env
from syncmill.check_env import (
    extract_archive,
    kind_of,
    load_pair,
    modules_of,
    pair_notes,
    prepare_change,
    prepare_packages,
    requirements_of_tests,
    tools_path,
)
from syncmill.check_model import CheckError
from syncmill.check_sandbox import Sandbox, SandboxResult

# -- archives ------------------------------------------------------------------------


def _tar(members) -> bytes:
    """``{name: text}``, or ``{name: ("sym"|"hard", target)}``."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name, value in members.items():
            item = tarfile.TarInfo(name)
            if isinstance(value, tuple):
                item.type = {
                    "sym": tarfile.SYMTYPE, "hard": tarfile.LNKTYPE, "fifo": tarfile.FIFOTYPE,
                }[value[0]]
                item.linkname = value[1]
                archive.addfile(item)
            else:
                item.size = len(value.encode())
                archive.addfile(item, io.BytesIO(value.encode()))
    return out.getvalue()


def _tree(path: Path) -> dict[str, str]:
    return {
        p.relative_to(path).as_posix(): p.read_text() for p in path.rglob("*") if p.is_file()
    }


def test_extract_strips_the_top_directory(tmp_path):
    extract_archive(_tar({"d-1/a.py": "a", "d-1/p/b.py": "b"}), "d-1.tar.gz", tmp_path / "t")
    assert _tree(tmp_path / "t") == {"a.py": "a", "p/b.py": "b"}


@pytest.mark.parametrize(
    "name", ["d/../../out", "../out", "/abs/out", "d/x/../../../out", "d/a\\..\\out", "d/a\0b"]
)
def test_no_path_leaves_the_tree(tmp_path, name):
    members = {"d/ok": "1"}
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for item in (*members, name):
            info = zipfile.ZipInfo("d/ok")
            info.filename = item
            archive.writestr(info, "1")
    extract_archive(data.getvalue(), "d.zip", tmp_path / "zip" / "t")
    if "\0" not in name:
        extract_archive(_tar({**members, name: "x"}), "d.tar.gz", tmp_path / "tar" / "t")
    everything = {p.name for p in tmp_path.rglob("*") if p.is_file()}
    assert everything <= {"ok", "a"}  # zipfile itself cuts a name at NUL
    assert not Path("/abs/out").exists()


def test_links_become_copies_or_nothing(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    extract_archive(
        _tar({
            "d/real.py": "code", "d/p/near.py": ("sym", "../real.py"),
            "d/far": ("sym", str(secret)), "d/up": ("sym", "../../secret"),
            "d/folder": ("sym", ".."), "d/hard.py": ("hard", "d/real.py"),
            "d/hardout": ("hard", str(secret)), "d/pipe": ("fifo", ""),
        }),
        "d.tar.gz", tmp_path / "t",
    )
    assert _tree(tmp_path / "t") == {
        "real.py": "code", "p/near.py": "code", "hard.py": "code",
    }
    assert not any(p.is_symlink() for p in (tmp_path / "t").rglob("*"))


def test_a_file_cannot_be_written_through_a_link(tmp_path):
    (tmp_path / "outside").mkdir()
    extract_archive(
        _tar({"d/x": ("sym", "../outside"), "d/x/evil": "1"}), "d.tar.gz", tmp_path / "t"
    )
    assert not list((tmp_path / "outside").iterdir())


def test_files_that_act_on_a_reader_are_left_out(tmp_path):
    names = [
        "CLAUDE.md", "docs/AGENTS.md", ".claude/settings.json", ".git/config", ".GIT/config",
        ".mcp.json", ".git./config", ".vscode/tasks.json",
    ]
    extract_archive(
        _tar({"d/a.py": "1", **{f"d/{n}": "x" for n in names}}), "d.tar.gz", tmp_path / "t"
    )
    assert _tree(tmp_path / "t") == {"a.py": "1"}


def test_an_archive_bomb_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(check_env, "_MAX_TREE_BYTES", 1000)
    with pytest.raises(CheckError, match="1 GB"):
        extract_archive(_tar({"d/a": "x" * 5000}), "d.tar.gz", tmp_path / "a")
    monkeypatch.setattr(check_env, "_MAX_TREE_FILES", 3)
    with pytest.raises(CheckError, match="more than 3 files"):
        extract_archive(_tar({f"d/{i}": "" for i in range(5)}), "d.tar.gz", tmp_path / "b")


def test_a_broken_archive_is_a_check_error(tmp_path):
    for name in ("d.tar.gz", "d.zip"):
        with pytest.raises(CheckError, match="Cannot unpack"):
            extract_archive(b"nonsense", name, tmp_path / name)


# -- small decisions --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "version", "expected"),
    [
        (">=3.9", (3, 12, 1), True), (">=3.13", (3, 12, 9), False), ("<4,>=3.7", (3, 12, 0), True),
        (">=2.7, !=3.0.*, !=3.1.*", (3, 12, 0), True), ("!=3.12.*", (3, 12, 4), False),
        ("~=3.10", (3, 12, 0), True), ("~=3.10", (4, 0, 0), False), ("<3.12", (3, 12, 0), False),
        ("==3.12.*", (3, 12, 4), True), ("", (3, 12, 0), True), ("oddness", (3, 12, 0), True),
    ],
)
def test_requires_python(spec, version, expected):
    assert check_env._accepts(spec, version) is expected


def test_extras_are_resolved():
    listed = [
        "a>=1", 'b; extra == "x"', 'c; python_version < "3" and extra == \'X\'', 'd; extra == "y"',
        'e; sys_platform == "win32"',
    ]
    assert check_env._with_extras(listed, set()) == ["a>=1", 'e ; sys_platform == "win32"']
    assert check_env._with_extras(listed, {"x"}) == [
        "a>=1", "b", 'c ; python_version < "3" and python_version >= "0"',
        'e ; sys_platform == "win32"',
    ]


def test_only_plain_requirements_pass():
    listed = [
        "a", "b[x]>=1,<2 ; python_version > '3'", "c==1  # why", "d (>=5.0.2)", "e==1 --hash=sha256:0",
        "-r other.txt", "--index-url https://evil", "-e .", "./local", "f @ https://evil/f.whl",
        "git+https://evil/x", "https://evil/x.whl", "../x", "", {"include-group": "x"},
        "a>=1\n-e /evil", "a\n-r /secret", "a>=1\x0c-e .", "a>=1 --config-settings x=y", "a>=${SECRET}",
        "a ; x == '\\1'", "-e",
    ]
    assert check_env._plain(listed) == [
        "a", "b[x]>=1,<2 ; python_version > '3'", "c==1", "d (>=5.0.2)", "e==1",
    ]


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("src/a/b.py", "code"), ("a/_c.pyx", "code"), ("src/lib.rs", "code"),
        ("tornado/testing.py", "code"), ("tests/test_a.py", "test"), ("a/test/x.py", "test"),
        ("a/conftest.py", "test"), ("setup.py", "packaging"), ("pyproject.toml", "packaging"),
        ("docs/conf.py", "docs"), ("README.md", "docs"), ("LICENSE", "docs"),
    ],
)
def test_kind_of(path, kind):
    assert kind_of(path) == kind


def test_modules_of():
    assert modules_of([
        "yaml/__init__.py", "yaml/reader.py", "_yaml/__init__.py", "six.py", "../../bin/x",
        "fast.cpython-312-x86_64-linux-gnu.so", "a-1.dist-info/METADATA", "six/py.typed",
        "google/cloud/core/__init__.py", "google/cloud/core/deep.py", "google/cloud/one.py",
    ]) == ["fast", "google.cloud.core", "google.cloud.one", "six", "yaml", "_yaml"]


def test_requirements_of_tests(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("import hypothesis\nimport os\n")
    (tmp_path / "requirements-test.txt").write_text("-e .\nflaky>=1  # x\n")
    (tmp_path / "pyproject.toml").write_text(
        '[dependency-groups]\ntests = ["pytest-cov", {include-group = "base"}]\n'
        'base = ["trustme", {include-group = "tests"}]\n'
    )
    assert requirements_of_tests(tmp_path, ["a", 'pretend; extra == "test"']) == [
        "pretend", "pytest-cov", "trustme", "flaky>=1", "hypothesis",
    ]


def test_setup_lines():
    split = check_env._setup_steps
    assert split(["pip install a b>=2", "uv pip install c", "make x", ""]) == (
        ["a", "b>=2", "c"], [["make", "x"]],
    )
    for line in ("pip install -r x.txt", "pip install git+https://e/x", "pip install", 'a "b'):
        with pytest.raises(CheckError):
            split([line])


@pytest.fixture
def host_uv(monkeypatch):
    """Stands where uv starts: whatever reaches it is used outside the sandbox."""
    seen: list[str] = []

    def run(command, **how):
        seen.append(how["stdin"].read().decode())
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(check_env, "_sync_run", run)
    monkeypatch.setattr(check_env.shutil, "which", lambda name: f"/bin/{name}")
    return seen


@pytest.mark.parametrize(
    "line",
    [
        "-e /evil/tree", "-r /etc/passwd", "--index-url https://evil", "ok>=1\n-e /evil/tree",
        "ok\r-r /etc/passwd", "/evil/tree", "./tree", "x @ file:///evil/tree",
        "x @ https://evil/x.whl", "file:///evil/x.whl", "x @ {work}/../../evil/x.whl",
        "x @ {work}/a.whl -e /evil", "x @ {work}/tree", "",
    ],
)
def test_only_names_and_our_own_wheels_reach_uv(host_uv, tmp_path, line):
    (tmp_path / ".work").mkdir()
    work = (tmp_path / ".work").as_uri()
    resolver = check_env._Resolver(tmp_path, sys.executable)
    line = line.replace("{work}", work)
    with pytest.raises(CheckError, match="Refusing to install"):
        resolver.lock(["fine>=1", line], "both")
    if line and "\n" not in line:
        with pytest.raises(CheckError, match="Refusing to install"):
            resolver.install_into(f"fine==1\n{line}\n", tmp_path / "t")
    assert host_uv == []
    resolver.lock(["fine[x]>=1 ; python_version > '3'", f"demo[y] @ {work}/old/demo-1.whl"], "both")
    assert len(host_uv) == 1


def _wheel(path: Path, metadata: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("demo-1.0.dist-info/METADATA", metadata)
    return path


@pytest.mark.parametrize(
    "header",
    [
        "Requires-Dist: -e /evil/tree", "Requires-Dist: ok\n -e /evil/tree",
        "Requires-Dist: ok @ file:///evil/tree",
        "Requires-Dist: ok @ file:///evil/tree ; extra == 'a' or python_version > '3'",
        "Requires-Dist: -r /etc/passwd ; extra == 'a' or extra == 'b'",
    ],
)
def test_requirements_a_build_made_up_do_not_reach_uv(
    host_uv, tmp_path, monkeypatch, repo, header
):
    """The review's attack: setup.py writes any metadata it likes."""
    path, _ = repo

    def build(source, work, *rest):
        return _wheel(work / "demo-1.0-py3-none-any.whl", f"Name: demo\n{header}\n\n")

    monkeypatch.setattr(check_env, "build_wheel", build)
    with pytest.raises(CheckError, match="other than a named release"):
        prepare_change(
            path, "main", None, tmp_path / "c", sandbox=RecordingSandbox(), setup=[]
        )
    assert host_uv == []


def test_an_address_in_an_extra_nobody_asked_for_is_harmless():
    listed = ["ok>=1", "tool @ git+https://example.org/tool ; extra == 'dev'"]
    assert check_env._applying(listed, set()) == ["ok>=1"]
    with pytest.raises(CheckError):
        check_env._applying(listed, {"dev"})


def test_a_wheel_must_name_itself(tmp_path):
    for name in ("-e /evil #", "", "x @ file:///evil"):
        with pytest.raises(CheckError, match="usable package name"):
            check_env._wheel_metadata(_wheel(tmp_path / "w.whl", f"Name: {name}\n\n"))


def test_a_wheel_describes_itself_once(tmp_path):
    path = _wheel(tmp_path / "w.whl", "Name: demo\nRequires-Dist: x @ file:///evil\n\n")
    with zipfile.ZipFile(path, "a") as archive, pytest.warns(UserWarning, match="Duplicate"):
        archive.writestr("demo-1.0.dist-info/METADATA", "Name: demo\n\n")
    with pytest.raises(CheckError, match="not a readable wheel"):
        check_env._wheel_metadata(path)


def test_missing_uv_is_said_first(pypi, repo, sandbox, tmp_path, monkeypatch):
    which = check_env.shutil.which
    monkeypatch.setattr(check_env.shutil, "which", lambda n, **k: None if n == "uv" else which(n))
    with pytest.raises(CheckError, match="uv is not installed"):
        prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)
    with pytest.raises(CheckError, match="uv is not installed"):
        prepare_change(repo[0], "main", None, tmp_path / "c", sandbox=sandbox, setup=[])
    assert not (tmp_path / "c").exists()


def test_uv_gets_index_settings_but_not_resolution_ones(tmp_path, monkeypatch):
    seen = {}

    def run(command, **how):
        seen.update(command=command, env=how["env"], input=how["stdin"].read())
        return subprocess.CompletedProcess(command, 0, b"ok", b"")

    monkeypatch.setattr(check_env, "_sync_run", run)
    monkeypatch.setattr(check_env.shutil, "which", lambda name: "/bin/uv")
    for key in ("UV_INDEX_URL", "UV_PRERELEASE", "VIRTUAL_ENV", "PYTHONPATH", "UV_OVERRIDE"):
        monkeypatch.setenv(key, "x")
    assert check_env._uv(["pip", "compile"], tmp_path, stdin="a\n") == "ok"
    assert "UV_INDEX_URL" in seen["env"] and seen["input"] == b"a\n"
    assert not {"UV_PRERELEASE", "VIRTUAL_ENV", "PYTHONPATH", "UV_OVERRIDE"} & set(seen["env"])
    assert not list(tmp_path.glob(".uv-input*"))


# -- two releases ----------------------------------------------------------------------------


class RecordingSandbox(Sandbox):
    """Runs nothing; remembers what it was asked."""

    calls: list = []

    def run(self, cmd, *, read, write=None, cwd=None, env=None, timeout=60):
        self.calls.append((list(cmd), list(read), write))
        return SandboxResult(0, "", "")


class FakeUv:
    """Answers the uv calls ``check_env`` makes, unpacking made-up packages."""

    def __init__(self, conflicts: bool = False, evil: bool = False):
        self.calls: list[list[str]] = []
        self.conflicts, self.evil = conflicts, evil

    def __call__(self, args, root, *, timeout=300, stdin=""):
        self.calls.append(list(args))
        if args[0] == "venv":
            (Path(args[-1]) / "bin").mkdir(parents=True)
            (Path(args[-1]) / "bin" / "python").symlink_to(sys.executable)
            (Path(args[-1]) / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
        elif args[:2] == ["pip", "compile"]:
            output = Path(args[args.index("-o") + 1])
            preferred = dict(re.findall(r"^([\w-]+)==(\S+)", output.read_text(), re.M))
            wanted = [line for line in stdin.splitlines() if line]
            if self.conflicts and {"dep<2", "dep>=2"} <= set(wanted):
                raise CheckError("no solution")
            lock = {}
            for line in wanted:
                name = re.match(r"[\w-]+", line)[0]
                pinned = re.search(r"==(\S+)", line)
                newest = "1" if line == "dep<2" else "2"
                lock[name] = pinned[1] if pinned else preferred.get(name, newest)
                if name == "demo":  # brings what its release requires
                    lock["dep"] = "1" if lock[name] == "1.0" and self.conflicts else (
                        preferred.get("dep", "2")
                    )
            output.write_text("".join(f"{k}=={v}\n" for k, v in sorted(lock.items())))
        elif args[:2] == ["pip", "install"]:
            if "--target" in args:
                site = Path(args[args.index("--target") + 1])
                site.mkdir()
            else:
                python = Path(args[args.index("--python") + 1])
                site = python.parent.parent / "lib" / "python3.12" / "site-packages"
                if self.evil:
                    python.unlink()
                    python.symlink_to(Path.home() / ".ssh" / "a" / "b")
            for name, version in re.findall(r"^([\w-]+)==(\S+)", stdin, re.M):
                info = site / f"{name}-{version}.dist-info"
                info.mkdir()
                (info / "METADATA").write_text(f"Name: {name}\n\nAbout {name}\nNotes {version}\n")
                (info / "RECORD").write_text(f"{name}/__init__.py,,\n{name}/core.py,,\n")
        return ""

    def compiles(self):
        return [call for call in self.calls if call[:2] == ["pip", "compile"]]


@pytest.fixture
def pypi(monkeypatch):
    """Two releases of ``demo``; returns a function to change what is served."""
    served: dict[str, bytes] = {}

    def add(version, files, *, news="", yanked=None, requires=(), day=1, wheel=True):
        data = _tar({
            **{f"demo-{version}/{k}": v for k, v in files.items()},
            f"demo-{version}/CHANGES.rst": news,
        })
        urls = [("sdist", f"demo-{version}.tar.gz", data)]
        if wheel:
            urls.append(("bdist_wheel", f"demo-{version}-py3-none-any.whl", b""))
        served[f"https://pypi.org/pypi/demo/{version}/json"] = json.dumps({
            "info": {
                "name": "demo", "version": version, "requires_dist": list(requires),
                "requires_python": ">=3.8", "yanked": yanked is not None, "yanked_reason": yanked,
            },
            "urls": [
                {
                    "packagetype": kind, "filename": name, "url": f"https://files/{name}",
                    "digests": {"sha256": hashlib.sha256(body).hexdigest()},
                    "upload_time_iso_8601": f"2024-03-{day:02}T10:00:00.000000Z",
                }
                for kind, name, body in urls
            ],
        }).encode()
        served[f"https://files/demo-{version}.tar.gz"] = data

    def fetch(url, limit=0):
        if url not in served:
            raise check_env.urllib.error.HTTPError(url, 404, "no", None, None)
        return served[url]

    monkeypatch.setattr(check_env, "_fetch", fetch)
    add("1.0", {"demo/core.py": "x = 1\n", "tests/test_x.py": "import mock\n"},
        news="1.0\n---\nFirst\n", requires=["dep"])
    add("1.1", {"demo/core.py": "x = 2\n", "demo/new.py": "y = 1\n"},
        news="1.1\n---\nFaster x\n\n1.0\n---\nFirst\n", requires=["dep"], day=9)
    add.served = served
    return add


@pytest.fixture
def uv(monkeypatch):
    def use(**how):
        fake = FakeUv(**how)
        monkeypatch.setattr(check_env, "_uv", fake)
        monkeypatch.setattr(check_env, "_uv_program", lambda: "/bin/uv")
        return fake

    return use


@pytest.fixture
def sandbox():
    RecordingSandbox.calls = []
    return RecordingSandbox()


def test_huge_test_requirements_are_left_out(pypi, uv, sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(check_env, "_MAX_TOOLS", 0)
    uv()
    pair = prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)
    assert not (tools_path(pair) / "mock-2.dist-info").exists()
    assert any("test requirements were left out" in note for note in pair_notes(pair))


def test_prepare_packages(pypi, uv, sandbox, tmp_path):
    fake = uv()
    pair = prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)
    assert (pair.old.version, pair.new.version, pair.modules) == ("1.0", "1.1", ("demo",))
    assert pair.changed == ("demo/core.py", "demo/new.py", "tests/test_x.py", "CHANGES.rst")
    assert "Faster x" in pair.announcement and "First" not in pair.announcement
    diff = pair.diff.read_text()
    assert "-x = 1\n+x = 2" in diff and "+++ new/src/demo/core.py" in diff
    assert "test_x" not in diff and "Faster" not in diff
    assert pair_notes(pair) == ()
    assert (tools_path(pair) / "mock-2.dist-info").is_dir()
    assert not (tools_path(pair) / "dep-2.dist-info").exists()
    assert not (tmp_path / "c" / ".work").exists()
    assert load_pair(tmp_path / "c") == pair
    # Nothing is built outside, and everything is as of the newer release.
    for call in fake.calls:
        if call[0] == "pip":
            assert "--no-build" in call
    for call in fake.compiles():
        assert call[call.index("--exclude-newer") + 1].startswith("2024-03-10T10:00")
        assert "demo=2100" in call[call.index("--exclude-newer-package") + 1]
    # One install per environment, and only the compiler ran on what is in it.
    installs = [c[c.index("--python") + 1] for c in fake.calls if c[:2] == ["pip", "install"]]
    venvs = [item for item in installs if "venv" in item]
    assert len(venvs) == len(set(venvs)) == 2
    assert {tuple(cmd[1:5]) for cmd, _, _ in sandbox.calls} == {("-I", "-S", "-m", "compileall")}


def test_dependencies_differ_only_when_they_must(pypi, uv, sandbox, tmp_path):
    pypi("1.0", {"a.py": ""}, requires=["dep<2"])
    pypi("1.1", {"a.py": "1"}, requires=["dep>=2"])
    uv(conflicts=True)
    pair = prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)
    notes = " ".join(pair_notes(pair))
    assert "cannot share one set of dependencies" in notes
    assert "do not accept the same dep: old uses 1, new uses 2" in notes


def test_a_withdrawn_release_is_checked_and_named(pypi, uv, sandbox, tmp_path):
    pypi("1.1", {"a.py": "1"}, yanked="breaks y")
    uv()
    pair = prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)
    assert "demo 1.1 was withdrawn from PyPI: breaks y." in pair_notes(pair)


def test_a_replaced_interpreter_is_refused(pypi, uv, sandbox, tmp_path):
    uv(evil=True)
    with pytest.raises(CheckError, match="replaced the environment's Python"):
        prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)
    assert not [cmd for cmd, _, _ in sandbox.calls if "venv" in cmd[0]]


def test_a_source_only_release_is_built_in_the_sandbox(pypi, uv, tmp_path):
    pypi("1.0", {"setup.py": "import os; os.system('evil')"}, wheel=False)
    uv()

    class Builder(RecordingSandbox):
        calls: list = []

        def run(self, cmd, *, read, write=None, **how):
            super().run(cmd, read=read, write=write)
            job = json.loads(cmd[-1]) if cmd[-1].startswith("{") else {}
            if job:
                out = Path(job["out"])
                assert out.is_relative_to(write)
                answer = []
                if job["step"] == "wheel":
                    answer = "demo-1.0-py3-none-any.whl"
                    with zipfile.ZipFile(out / answer, "w") as archive:
                        archive.writestr("demo-1.0.dist-info/METADATA", "Name: demo\nVersion: 1.0\n")
                (out / "answer.json").write_text(json.dumps(answer))
            return SandboxResult(0, "", "")

    # The fake resolver knows no addresses; the pin line is what matters here.
    pair_target = check_env._built_target(
        "demo", _unpacked(pypi, tmp_path), tmp_path / "w",
        check_env._Resolver(tmp_path, sys.executable), Builder(), set(), check_env._Notes(),
    )
    assert pair_target[0].startswith("demo @ file://") and pair_target[0].endswith(".whl")
    assert [json.loads(c[0][-1])["step"] for c in Builder.calls] == ["requires", "wheel"]


def _unpacked(pypi, tmp_path) -> Path:
    target = tmp_path / "old" / "src"
    extract_archive(pypi.served["https://files/demo-1.0.tar.gz"], "demo-1.0.tar.gz", target)
    return target


@pytest.mark.parametrize("answer", ["../../evil.whl", "/etc/x.whl", ["a"], "link-1-py3-none-any.whl"])
def test_a_build_cannot_name_a_file_elsewhere(uv, tmp_path, answer):
    uv()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "setup.py").write_text("")

    class Builder(RecordingSandbox):
        def run(self, cmd, *, write=None, **how):
            job = json.loads(cmd[-1])
            out = Path(job["out"])
            if job["step"] == "wheel" and not (out / "link-1-py3-none-any.whl").is_symlink():
                (out / "link-1-py3-none-any.whl").symlink_to("/etc/hostname")
            (out / "answer.json").write_text(json.dumps([] if job["step"] == "requires" else answer))
            return SandboxResult(0, "", "")

    with pytest.raises(CheckError, match="no wheel"):
        check_env.build_wheel(
            tmp_path / "src", tmp_path / "w", check_env._Resolver(tmp_path, sys.executable), Builder()
        )


def test_download_must_match_its_digest(pypi, uv, sandbox, tmp_path):
    pypi.served["https://files/demo-1.1.tar.gz"] = _tar({"demo-1.1/evil.py": "1"})
    uv()
    with pytest.raises(CheckError, match="does not match the digest"):
        prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)


@pytest.mark.parametrize(
    ("name", "old", "new", "message"),
    [
        ("--index-url", "1.0", "1.1", "Not a package name"),
        ("../x", "1.0", "1.1", "Not a package name"),
        ("demo", "1.0/../x", "1.1", "Not a version"),
        ("demo", "-r", "1.1", "Not a version"),
        ("demo", "1.0", "9", "PyPI has no demo 9"),
        ("demo", "1.0", "1.0", "Both versions are 1.0"),
    ],
)
def test_bad_arguments(pypi, uv, sandbox, tmp_path, name, old, new, message):
    uv()
    with pytest.raises(CheckError, match=re.escape(message)):
        prepare_packages(name, old, new, tmp_path / "c", sandbox=sandbox)


def test_other_peoples_files_are_not_replaced(pypi, uv, sandbox, tmp_path):
    uv()
    root = tmp_path / "c"
    root.mkdir()
    (root / "notes.txt").write_text("mine")
    with pytest.raises(CheckError, match="already holds other files"):
        prepare_packages("demo", "1.0", "1.1", root, sandbox=sandbox)
    assert os.listdir(root) == ["notes.txt"]
    (root / "notes.txt").unlink()
    for _ in range(2):  # a check directory of ours can be prepared again
        prepare_packages("demo", "1.0", "1.1", root, sandbox=sandbox)


def test_no_python_for_both(pypi, uv, sandbox, tmp_path):
    uv()
    key = "https://pypi.org/pypi/demo/1.0/json"
    pypi.served[key] = pypi.served[key].replace(b"py3-none-any", b"cp38-cp38-linux_x86_64")
    key = "https://pypi.org/pypi/demo/1.1/json"
    pypi.served[key] = pypi.served[key].replace(b">=3.8", b">=3.10")
    with pytest.raises(CheckError, match="No single Python version"):
        prepare_packages("demo", "1.0", "1.1", tmp_path / "c", sandbox=sandbox)


# -- two states of a repository -----------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "work"
    path.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(path), "-c", "user.name=a", "-c", "user.email=a@example.com", *args],
            check=True, capture_output=True, text=True,
        ).stdout

    git("init", "-q", "-b", "main")
    (path / "mod.py").write_text("def f(): return 1\n")
    (path / ".gitignore").write_text("*.log\n")
    (path / "out").symlink_to("/etc/hostname")
    git("add", "-A")
    git("commit", "-qm", "one")
    git("checkout", "-qb", "feature")
    (path / "mod.py").write_text("def f(): return 2\n")
    git("commit", "-qam", "Return two")
    git("checkout", "-q", "main")
    (path / "later.py").write_text("")
    git("add", "-A")
    git("commit", "-qm", "main moved on")
    git("checkout", "-q", "feature")
    return path, git


def test_prepare_change_uses_the_fork_point_and_the_working_tree(repo, uv, sandbox, tmp_path):
    path, git = repo
    (path / "extra.py").write_text("z = 1\n")
    (path / "noise.log").write_text("x")
    before = git("status", "--porcelain"), git("rev-parse", "HEAD"), git("count-objects")
    index = (path / ".git" / "index").read_bytes()
    uv()
    pair = prepare_change(path, "main", None, tmp_path / "c", sandbox=sandbox, setup=[])
    assert (git("status", "--porcelain"), git("rev-parse", "HEAD"), git("count-objects")) == before
    assert (path / ".git" / "index").read_bytes() == index
    assert _tree(pair.old.source) == {"mod.py": "def f(): return 1\n", ".gitignore": "*.log\n"}
    assert set(_tree(pair.new.source)) == {"mod.py", "extra.py", ".gitignore"}
    assert pair.new.version == "working tree" and pair.announcement == (
        "From the commit messages:\n\nReturn two"
    )
    assert pair.changed == ("extra.py", "mod.py") and set(pair.modules) == {"extra", "mod"}
    site = check_env._site_packages(pair.new.python)
    assert (site / "_syncmill_check.pth").read_text() == f"{pair.new.source}\n"
    notes = " ".join(pair_notes(pair))
    assert "where this change left main" in notes and "used from its source" in notes
    assert "No changelog entry about this change was found, only its commit messages." in notes


def test_prepare_change_reads_the_changelog_too(repo, uv, sandbox, tmp_path):
    path, _ = repo
    (path / "CHANGELOG.md").write_text("## Next\n\nf() now returns two.\n")
    uv()
    pair = prepare_change(path, "main", None, tmp_path / "c", sandbox=sandbox, setup=[])
    assert "f() now returns two." in pair.announcement and "Return two" in pair.announcement
    assert not [note for note in pair_notes(pair) if "changelog" in note]


def test_a_tracked_directory_turned_link_is_not_followed(repo, uv, sandbox, tmp_path):
    path, git = repo
    (path / "conf" / "deep").mkdir(parents=True)
    (path / "conf" / "deep" / "key").write_text("placeholder")
    git("add", "-A")
    git("commit", "-qm", "conf")
    outside = tmp_path / "private" / "deep"
    outside.mkdir(parents=True)
    (outside / "key").write_text("hunter2")
    subprocess.run(["rm", "-r", str(path / "conf")], check=True)
    (path / "conf").symlink_to(outside.parent)
    uv()
    pair = prepare_change(path, "main", None, tmp_path / "c", sandbox=sandbox, setup=[])
    assert "hunter2" not in "".join(_tree(pair.new.source).values())
    assert not (pair.new.source / "conf").exists()


def test_prepare_change_between_commits(repo, uv, sandbox, tmp_path):
    path, git = repo
    (path / "mod.py").write_text("broken in the working tree")
    uv()
    pair = prepare_change(path, "main", "feature", tmp_path / "c", sandbox=sandbox, setup=[])
    assert _tree(pair.new.source)["mod.py"] == "def f(): return 2\n"
    assert pair.new.version == git("rev-parse", "feature")[:12]


def test_prepare_change_refuses_what_it_cannot_compare(repo, uv, sandbox, tmp_path):
    path, _ = repo
    uv()
    for base, head, message in (
        ("nope", None, "no commit named"), ("--all", None, "no commit named"),
        ("feature", "main~1", "nothing that"), ("feature", None, "same files"),
    ):
        with pytest.raises(CheckError, match=message):
            prepare_change(path, base, head, tmp_path / "c", sandbox=sandbox, setup=[])


def test_setup_runs_in_the_sandbox_and_leaves_no_links(repo, uv, tmp_path):
    path, _ = repo
    uv()

    class Setup(RecordingSandbox):
        calls: list = []

        def run(self, cmd, *, read, write=None, **how):
            super().run(cmd, read=read, write=write)
            if cmd[-1] == "x":
                (write / "made.py").write_text("1")
                (write / "escape").symlink_to("/etc")
            return SandboxResult(0, "", "")

    pair = prepare_change(path, "main", None, tmp_path / "c", sandbox=Setup(), setup=["make x"])
    wrote = [write for cmd, _, write in Setup.calls if cmd[-1] == "x"]
    assert wrote == [pair.old.source, pair.new.source]
    assert (pair.new.source / "made.py").is_file()
    assert not any(p.is_symlink() for p in pair.new.source.rglob("*"))


@pytest.mark.parametrize("path, rank", [
    ("CHANGES.rst", 0), ("docs/versionhistory.rst", 0), ("docs/release-history.md", 0),
    ("changes/123.fix.md", 1), ("docs/histogram.rst", None), ("demo/history.py", None),
])
def test_where_authors_announce_changes(path, rank):
    assert check_env._news_rank(path) == rank


def test_optional_dependencies_are_those_for_users(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project.optional-dependencies]\ns3 = ["boto3"]\ntest = ["pytest"]\ngpu = ["torch>=2"]\n'
    )
    requires = ['fastapi; extra == "router"', 'sphinx; extra == "docs"', "six"]
    assert check_env.requirements_of_extras(tmp_path, requires) == ["fastapi", "boto3"]


def test_a_folder_named_like_a_test_file_is_not_read(tmp_path):
    folder = tmp_path / "tests" / "snapshots" / "latex_test.py"
    folder.mkdir(parents=True)
    (tmp_path / "tests" / "test_a.py").write_text("")
    assert list(check_env._python_tests(tmp_path)) == [tmp_path / "tests" / "test_a.py"]
