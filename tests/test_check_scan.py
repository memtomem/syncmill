"""The model-free scanners, run on two tiny packages written to ``tmp_path``.

``PlainSandbox`` starts the drivers with this interpreter and no box: the code
under test is the few lines below, so the suite needs neither bubblewrap nor
the network.
"""

from __future__ import annotations

import ast
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from syncmill import check_scan
from syncmill.check_model import Pair, Side
from syncmill.check_sandbox import SandboxResult

OLD = '''
import copy


LIMIT = 3
__version__ = "1.0"


class Box:
    """Holds a list of items."""

    def __init__(self, items=()):
        self.items = [i for i in items]

    def total(self, scale=1):
        return sum(self.items) * scale


def join(parts, sep="-"):
    return sep.join(parts)


def legacy():
    return 1


def helper():
    return 2
'''

NEW = '''
import copy


LIMIT = 3
__version__ = "2.0"


class Box:
    """Holds a list of items."""

    def __init__(self, items=()):
        if not isinstance(items, (list, tuple)):
            raise TypeError("items must be a list")
        self.items = list(items)

    def __reduce__(self):
        raise TypeError("cannot pickle Box")

    def total(self, *, scale=1):
        return sum(self.items) * scale


def join(parts, separator="-"):
    return separator.join(parts)
'''

TESTS = '''
from toy.core import Box, join


def test_total():
    box = Box([1, 2])
    assert box.total() == 3


def test_total_scaled():
    box = Box([1, 2])
    assert box.total(2) == 6


def test_join():
    assert join(["a", "b"]) == "a-b"
'''


class PlainSandbox:
    def available(self):
        return None

    def run(self, cmd, *, read, write=None, cwd=None, env=None, timeout=60):
        side = next(str(p / "site") for p in read if (p / "site").is_dir())
        path = ":".join(p for p in (side, (env or {}).get("PYTHONPATH", "")) if p)
        done = subprocess.run(
            list(cmd), cwd=cwd, env={"PATH": "/usr/bin:/bin", **(env or {}), "PYTHONPATH": path},
            capture_output=True, text=True, timeout=timeout,
        )
        return SandboxResult(done.returncode, done.stdout, done.stderr)


@pytest.fixture
def make_pair(tmp_path):
    def make(old: str, new: str, *, announcement: str = "", tests: str = TESTS,
             new_tests: str | None = None) -> Pair:
        sides = []
        for name, code, test in (("old", old, tests), ("new", new, new_tests or tests)):
            root = tmp_path / name
            for base in (root / "site" / "toy", root / "src" / "toy"):
                base.mkdir(parents=True)
                (base / "__init__.py").write_text("")
                (base / "core.py").write_text(code)
            (root / "src" / "tests").mkdir()
            (root / "src" / "tests" / "test_core.py").write_text(test)
            sides.append(Side(name, "1", root, Path(sys.executable), root / "src"))
        return Pair("toy", tmp_path, *sides, ("toy",), ("toy/core.py",), announcement)

    return make


def titles(probes):
    return " | ".join(p.title for p in probes)


def test_surface_probes_find_what_was_lost(make_pair):
    pair = make_pair(OLD, NEW, announcement="- Removed the deprecated `legacy` function.\n")
    probes = check_scan.surface_probes(pair, PlainSandbox())
    found = titles(probes)
    assert "import helper fails" in found
    assert "total() no longer takes scale by position" in found
    assert "join() no longer accepts sep=" in found
    assert "iterator instead of a list" in found
    assert "Box" in found and any("cannot pickle" in p.claim for p in probes)
    # Announced: kept, quoted, and far down the list.
    announced = next(p for p in probes if "legacy" in p.title)
    assert "Removed the deprecated" in announced.claim
    assert announced.confidence <= 0.1
    assert announced.confidence < next(p for p in probes if "helper" in p.title).confidence
    assert "__version__" not in found
    assert len({p.id for p in probes}) == len(probes)
    for probe in probes:
        ast.parse(probe.code)
        assert probe.origin == "surface"


def test_no_probe_when_nothing_changed(make_pair):
    pair = make_pair(OLD, OLD.replace('"1.0"', '"1.1"'))
    assert check_scan.surface_probes(pair, PlainSandbox()) == []
    assert check_scan.old_test_probes(pair, PlainSandbox()) == []


def test_old_tests_become_probes_unless_the_author_changed_them(make_pair):
    broken = OLD.replace("* scale", "* scale + 1")
    pair = make_pair(OLD, broken, new_tests=TESTS.replace("box.total() == 3", "box.total() == 4"))
    probes = check_scan.old_test_probes(pair, PlainSandbox())
    assert [p.title.split(" fails")[0] for p in probes] == ["The old test test_total_scaled"]
    assert "kept this test unchanged" in probes[0].claim
    assert "pytest" not in probes[0].code
    assert probes[0].origin == "old-tests"


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        ([["a", 1, None]], [["a", 1, None], ["b", 1, None]], "now requires b"),
        ([["a", 1, None], ["b", 1, "1"]], [["a", 1, None]], "no longer accepts b="),
        ([["a", 1, None], ["b", 1, "1"]], [["a", 1, None], ["b", 3, "1"]],
         "no longer takes b by position"),
        ([["a", 1, None]], [["a", 1, None], ["b", 1, "1"]], None),
        ([["a", 1, None], ["b", 1, "1"]], [["a", 1, None], ["k", 4, None], ["r", 2, None]], None),
        ([["a", 1, None], ["b", 1, "1"], ["c", 1, "1"]],
         [["a", 1, None], ["c", 1, "1"], ["b", 1, "1"]], "moved b to another position"),
    ],
)
def test_narrowing(old, new, why):
    found = [w for w, _, _ in check_scan._narrowing(old, new)]
    assert (why in found) if why else found == []


def test_announcement_needs_the_name_as_code_when_it_is_an_ordinary_word():
    news = check_scan._Announcement("- Get rid of the old copy.\n- Removed ``Box.copy()``; use dup.\n")
    assert news.about("copy") == ("- Removed ``Box.copy()``; use dup.", True)
    assert news.about("rid") == ("", False)


def test_errors_with_other_values_have_one_cause():
    kind = check_scan._error_kind
    assert kind("TypeError: expected LRUCache, not 'a'") == kind("TypeError: expected TTLCache, not 'b'")
    assert kind("AttributeError: 'A' object has no attribute 'x'") != kind(
        "AttributeError: 'A' object has no attribute 'y'")


def compared(old, new, *, versions=("1.2.3", "1.2.4"), code="print(repr(lib.f()))\n"):
    runs = [
        check_scan._Run(0, False, text, "", shown=check_scan._own_version(
            text, version, ("lib", "my-lib"), code))
        for text, version in zip((old, new), versions, strict=True)
    ]
    return check_scan._difference(*runs)


def test_an_opaque_repr_or_the_own_version_is_not_a_difference():
    assert compared("<A at 0x7f0000000001>", "<B at 0x7f0000000001>") is None
    assert compared("lib 1.2.3", "lib 1.2.4") is None
    assert compared("<my_lib/1.2.3>", "<my_lib/1.2.4>") is None
    assert compared("{'version': '1.2.3'}", "{'version': '1.2.4'}") is None
    assert compared("'1.2.3'\n", "'1.2.4'\n", code="print(repr(lib.__version__))\n") is None


@pytest.mark.parametrize(
    ("old", "new", "versions"),
    [
        ("1.5", "2.5", ("1.2.3", "1.2.4")),
        ("'192.168.0.0'", "'192.168.0.255'", ("1.2.3", "1.2.4")),
        ("version 9: 1.5", "version 9: 2.5", ("1.2.3", "1.2.4")),
        ("version: 1.5", "version: 2.5", ("1.2.3", "1.2.4")),
        ("lib 1.2.3 made 1.5.0", "lib 1.2.4 made 1.6.0", ("1.2.3", "1.2.4")),
        ("1.0", "2.0", ("1.0", "2.0")),
        ("total 1.0", "total 2.0", ("1.0", "2.0")),
        ("'2.1.0 3 Jan 2024'", "'2.1.0 4 Jan 2024'", ("1.2.3", "1.2.4")),
        ("'5d41402abc4b2a76b9719d911017c592'", "'7d793037a0760186574b0282f2f435e7'", ("1.0", "2.0")),
    ],
)
def test_a_result_that_looks_like_a_version_or_a_hash_is_a_difference(old, new, versions):
    assert compared(old, new, versions=versions) == "value"


class HostileSandbox:
    """Code under test that knows how the scanner works. ``act`` gets the
    writable directory and the directory its results are read from."""

    def __init__(self, act):
        self.act = act

    def run(self, cmd, *, read, write=None, cwd=None, env=None, timeout=60):
        self.read, self.write, self.driver = read, write, Path(cmd[1])
        self.driver_text = self.driver.read_text()
        self.act(write, Path(json.loads(Path(cmd[2]).read_text())["out"]).parent)
        return SandboxResult(0, "", "")


@pytest.mark.parametrize("name", ["driver.py", "spec.json", "scratch"])
def test_a_second_run_does_not_write_through_planted_links(make_pair, tmp_path, name):
    victim = tmp_path / "victim"
    victim.write_text("precious")

    def plant(write, out):
        for folder in {write, out}:
            path = folder / name
            if path.is_dir():
                path.rename(folder / "aside")
            path.unlink(missing_ok=True)
            path.symlink_to(victim)

    box = HostileSandbox(plant)
    lab = check_scan._Lab(make_pair(OLD, NEW), box, "surface")
    place = lab.place("tests")
    lab.drive(lab.pair.old, place, "first", {}, timeout=5)
    box.act = lambda *_: None
    lab.drive(lab.pair.old, place, "second", {}, timeout=5)
    assert victim.read_text() == "precious"
    assert box.driver_text == "second"
    # What the interpreter starts is shared read-only, outside the open place.
    assert box.driver.parent in box.read
    assert not box.driver.is_relative_to(box.write)


@pytest.mark.timeout(20)
@pytest.mark.parametrize("only", ["pipe", "link", "hard link", "all"])
def test_results_are_read_from_plain_files_only(make_pair, tmp_path, monkeypatch, only):
    secret = tmp_path / "secret"
    secret.write_text('["secret"]\n')
    monkeypatch.setattr(check_scan, "_MAX_OUTPUT", 1000, raising=False)

    def plant(write, out):
        if only in ("pipe", "all"):
            os.mkfifo(out / "out.0")
        if only in ("link", "all"):
            (out / "out.1").symlink_to(secret)
        if only in ("hard link", "all"):
            os.link(secret, out / "out.2")
        if only == "all":
            (out / "out.3").symlink_to("/dev/zero")
            (out / "out.4").mkdir()
            (out / "out.5").write_text("[" * 900 + '\n["good"]\n')
            (out / "out.6").write_text('["late"]\n' * 1000)

    lab = check_scan._Lab(make_pair(OLD, NEW), HostileSandbox(plant), "surface")
    rows = lab.drive(lab.pair.old, lab.place("x"), "", {}, timeout=5)
    assert ["secret"] not in rows
    if only == "all":
        assert rows[0] == ["good"]
        assert 1 < len(rows) < 20  # stopped at the size limit
    else:
        assert rows == []


def test_a_result_directory_swapped_for_a_link_is_not_followed(make_pair, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "out.0").write_text('["secret"]\n')

    def swap(write, out):
        if out != write:
            out.rename(write / "moved")
            out.symlink_to(outside)

    lab = check_scan._Lab(make_pair(OLD, NEW), HostileSandbox(swap), "surface")
    assert lab.drive(lab.pair.old, lab.place("x"), "", {}, timeout=5) == []
    assert (outside / "out.0").exists()


def test_forged_results_are_ignored(make_pair):
    def forge(write, out):
        (out / "out.0").write_text(
            '{"a": 1}\n[[], 0, false, "", "", false]\n[7, 0, false, "", "", false]\n'
            '[0, 0, false, "ok", "", false]\n[0]\n')

    lab = check_scan._Lab(make_pair(OLD, NEW), HostileSandbox(forge), "surface")
    runs = lab.batch(lab.pair.old, ["print('ok')"])
    assert {n: r.stdout for n, r in runs.items()} == {0: "ok"}


def test_modules_not_reached_in_time_are_named_and_not_called_gone(make_pair, monkeypatch):
    pair = make_pair(OLD, NEW)
    monkeypatch.setattr(check_scan, "_SURFACE_SECONDS", 0)
    found = titles(check_scan.surface_probes(pair, PlainSandbox()))
    assert "import" not in found
    assert "no longer" not in found
    assert check_scan.scan_notes(pair) == ("Not scanned, no time left: toy, toy.core.",)


def test_sandboxed_work_runs_in_the_pool_that_ctrl_c_can_stop():
    """A plain executor would wait for its sandboxed commands (minutes)."""
    source = Path(check_scan.__file__).read_text(encoding="utf-8")
    used = {n.id for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Name)}
    assert "worker_pool" in used
    assert "ThreadPoolExecutor" not in used


@pytest.mark.parametrize("name", ["{secret}::test_secret", "../../../secret.py::test_secret", "link.py::test_secret"])
def test_a_forged_test_name_does_not_read_outside_the_sources(make_pair, tmp_path, name):
    secret = tmp_path / "secret.py"
    secret.write_text("def test_secret():\n    assert 'token-42' and False\n")
    pair = make_pair(OLD, NEW)
    for side in (pair.old, pair.new):
        (side.source / "link.py").symlink_to(secret)
    row = {name.format(secret=secret): {"line": 2, "ok": True, "how": "failed", "error": "E"}}
    assert check_scan._test_scripts(pair, row) == []


def test_only_regular_files_are_read(tmp_path):
    assert check_scan._read(Path("/dev/zero")) == ""


def test_a_test_directory_is_copied_once_however_many_files_it_has(make_pair, monkeypatch):
    pair = make_pair(OLD, NEW)
    inside = pair.old.source / "toy" / "tests"
    inside.mkdir()
    for number in range(5):
        (inside / f"test_{number}.py").write_text("def test_x():\n    pass\n")
    monkeypatch.setattr(check_scan, "_site_packages", lambda side: side.root / "site")
    copies = []
    copytree = check_scan.shutil.copytree
    monkeypatch.setattr(check_scan.shutil, "copytree",
                        lambda source, *a, **k: copies.append(Path(source)) or copytree(source, *a, **k))
    _, tree, names = check_scan._lay_out(check_scan._Lab(pair, PlainSandbox(), "x"), pair.old, "t")
    # Once with the whole source tree and once into the installed package.
    assert copies.count(inside) == 2
    assert sum((tree / name).is_file() for name in names) >= 5


def test_a_huge_number_in_an_example_does_not_end_the_scan():
    def kinds(number):
        call = ast.parse(f"total([{number}])", mode="eval").body
        example = check_scan._Example("toy.core:total", (), call, "tests")
        return {row[0] for row in check_scan._edits(
            example, {"str": [], "bytes": []}, {}, random.Random(1))}

    assert "type" in kinds(3)  # 3.0 instead of 3
    assert kinds(10 ** 400)
