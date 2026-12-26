"""The model-free scanners, run on two tiny packages written to ``tmp_path``.

``PlainSandbox`` starts the drivers with this interpreter and no box: the code
under test is the few lines below, so the suite needs neither bubblewrap nor
the network.
"""

from __future__ import annotations

import ast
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


def test_an_opaque_repr_or_a_version_is_not_a_difference():
    def run(text):
        return check_scan._Run(0, False, text, "")

    assert check_scan._difference(run("<A at 0x7f0000000001>"), run("<B at 0x7f0000000001>")) is None
    assert check_scan._difference(run("lib 1.2.3"), run("lib 1.2.4")) is None
    assert check_scan._difference(run("1.5"), run("2.5")) == "value"
