"""Scanners of the change checker: find accidental breaks without a model.

Every scanner works the same way: it writes many small scripts, runs each of
them on both installed versions, and keeps the ones that work on the old
version and behave differently on the new one. The scripts come from

- the public surface: names, modules, signatures and base classes of the old
  version, compared with the new one (``_surface_scripts``);
- the author's own examples: calls recorded while the OLD test suite runs on
  the OLD version, plus code in the docs. Each example is replayed with one
  small variation a user would make: a generator instead of a list, a keyword
  instead of a position, a subclass with its own ``__init__``, a copy, a
  slightly different string (``_example_scripts``);
- the old test suite itself, run on the new version (``old_test_probes``).

Nothing here decides what is a break. A returned ``Probe`` was seen to differ,
twice, in fresh processes, and ``check_replay`` replays it again. What the
author announced about the difference is quoted in ``Probe.claim`` and lowers
the confidence; announced removals of one module share one probe.

All code of the packages under test runs inside the sandbox. The driver
scripts below run there under each side's own interpreter, so they use the
standard library only and import nothing from syncmill.
"""

from __future__ import annotations

import ast
import builtins
import copy
import functools
import hashlib
import json
import os
import random
import re
import shutil
import stat
import sys
import tempfile
import textwrap
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic

from .check_env import tools_path
from .check_model import CheckError, Pair, Probe, Side
from .check_sandbox import Sandbox, worker_pool

_WORKERS = 4
_MODULE_LIMIT = 700
_SCRIPT_SECONDS = 2  # one small script
_BATCH_SECONDS = 14  # one round of small scripts
_TEST_SECONDS = 12  # one pass over the old test files
_SCAN_SECONDS = 90  # a whole scan; what it has not reached by then stays unknown
_SURFACE_SECONDS = 60  # listing the names of one side
_MAX_OUTPUT = 32_000_000  # bytes read back from one sandboxed run
_SCRIPT_LIMIT = 3_000  # variations tried per check
_MAX_SURFACE = 20
_MAX_EXAMPLES = 15
_MAX_TESTS = 8

# Module name parts that are not offered to users.
_SKIP_MODULES = (
    r"(^|\.)(_[^.]*|tests?|testsuite|conftest|setup|vendor|vendored|extern|externals"
    r"|third_party|benchmarks?|examples?|__main__)(\.|$)|(^|\.)test_|_test$"
)

# --------------------------------------------------------------------------
# Drivers: run inside the sandbox by the interpreter of one side
# --------------------------------------------------------------------------

# Describes every importable module. Each one is imported alone in a forked
# child, so a module that only works after another was imported is noticed and
# a crash loses one module.
_SURFACE_DRIVER = r'''
import ast, importlib, importlib.util, inspect, json, os, re, signal, sys, time, types, typing, warnings

spec = json.load(open(sys.argv[1]))
TOPS = tuple(spec["modules"])
SIMPLE = (bool, int, float, str, bytes, type(None))
PROTOCOL = ("__call__", "__enter__", "__aenter__", "__iter__", "__next__", "__aiter__",
            "__await__", "__len__", "__contains__", "__getitem__", "__setitem__",
            "__delitem__", "__hash__", "__lt__", "__bool__", "__int__", "__float__",
            "__index__", "__fspath__", "__bytes__", "__add__", "__or__")
STALE = (DeprecationWarning, FutureWarning, PendingDeprecationWarning)


def own(module):
    return isinstance(module, str) and module.split(".")[0] in TOPS


def simple(value):
    if type(value) in (tuple, frozenset):
        return len(value) < 9 and all(simple(v) for v in value)
    return type(value) in SIMPLE


def signature(func):
    try:
        parameters = inspect.signature(func).parameters.values()
    except Exception:
        return None
    rows = []
    for p in parameters:
        default = None
        if p.default is not p.empty:
            default = repr(p.default)[:80] if simple(p.default) else "<object>"
        rows.append([p.name, int(p.kind), default])
    return rows


def says_deprecated(obj):
    text = getattr(obj, "__doc__", None)
    text = text if isinstance(text, str) else ""
    if getattr(obj, "__deprecated__", None):
        return True
    try:
        if inspect.isroutine(obj):
            text += inspect.getsource(obj)[:1500]
    except Exception:
        pass
    return "deprecat" in text.lower()


def origins(module):
    """How the module's own source binds each name: own, pkg:... or ext:..."""
    found, path = {}, getattr(module, "__file__", None) or ""
    if not path.endswith(".py"):
        return found
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            tree = ast.parse(f.read())
    except Exception:
        return found
    outside, todo = {}, list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found[node.name] = "own"
        elif isinstance(node, ast.Import):
            for a in node.names:
                into = found if own(a.name) else outside
                into[a.asname or a.name.split(".")[0]] = (
                    "pkg:" if into is found else "ext:") + a.name
        elif isinstance(node, ast.ImportFrom):
            into = found if node.level or own(node.module or "") else outside
            for a in node.names:
                into[a.asname or a.name] = (
                    "pkg:" if into is found else "ext:") + (node.module or "")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        found[n.id] = "own"
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            for part in ("body", "orelse", "finalbody"):
                todo.extend(getattr(node, part, ()) or ())
            for handler in getattr(node, "handlers", ()) or ():
                todo.extend(handler.body)
    found.update(outside)  # a fallback for a missing import is not the module's own
    return found


def is_typing(obj):
    module = getattr(type(obj), "__module__", "")
    return module in ("typing", "_typing", "typing_extensions") or isinstance(
        obj, (types.GenericAlias, getattr(types, "UnionType", types.GenericAlias)))


def describe_class(cls):
    rows = {}
    for name in dir(cls):
        if name.startswith("_") and name not in PROTOCOL:
            continue
        home = next((k for k in cls.__mro__ if name in vars(k)), None)
        if home is None or not own(home.__module__):
            continue
        raw = vars(home)[name]
        if raw is None:
            continue
        row = {"home": home.__module__ + "." + home.__qualname__}
        func = raw.__func__ if isinstance(raw, (classmethod, staticmethod)) else raw
        if inspect.isroutine(func):
            row["kind"] = "method"
            row["bound"] = isinstance(raw, (classmethod, staticmethod))
            try:
                row["sig"] = signature(getattr(cls, name))
            except Exception:
                row["sig"] = None
        else:
            row["kind"] = "attribute"
        if says_deprecated(getattr(func, "fget", None) or func):
            row["dep"] = True
        rows[name] = row
    return {"members": rows,
            "bases": [[k.__module__, k.__qualname__] for k in cls.__mro__[1:]],
            "sealed": not cls.__flags__ & (1 << 10),
            "exc": issubclass(cls, BaseException),
            "abstract": sorted(getattr(cls, "__abstractmethods__", ()) or ()),
            "typeonly": bool(getattr(cls, "_is_protocol", False))
            or hasattr(cls, "__required_keys__")}


def describe(name):
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        module = importlib.import_module(name)
    stale = any(issubclass(w.category, STALE) and name.split(".")[-1] in str(w.message)
                for w in seen)
    where = origins(module)
    exported = getattr(module, "__all__", None)
    exported = [str(n) for n in exported] if isinstance(exported, (list, tuple, set)) else None
    names = {}
    for n in sorted(set(map(str, dir(module))) | set(exported or ())):
        if n.startswith("_"):
            continue
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            try:
                obj = getattr(module, n)
            except BaseException:
                continue
            row = {"origin": where.get(n, "")}
            if any(issubclass(w.category, STALE) for w in seen):
                row["dep"] = True
        home = getattr(obj, "__module__", None)
        row["home"] = home if isinstance(home, str) else ""
        row["qual"] = str(getattr(obj, "__qualname__", n))
        if inspect.ismodule(obj):
            row["kind"], row["home"], row["qual"] = "module", obj.__name__, ""
        elif is_typing(obj):
            row["kind"] = "typing"
        elif inspect.isclass(obj):
            row["kind"] = "class"
            row["sig"] = signature(obj)
            if own(home):
                row.update(describe_class(obj))
        elif callable(obj):
            row["kind"] = "function"
            row["sig"] = signature(obj)
        else:
            row["kind"], row["home"] = "value", ""
            if type(obj) is int:
                row["int"] = obj
        if row["kind"] in ("class", "function") and own(home) and says_deprecated(obj):
            row["dep"] = True
        names[n] = row
    attached = sorted(k[len(name) + 1:] for k in list(sys.modules)
                      if k.startswith(name + ".") and "." not in k[len(name) + 1:]
                      and hasattr(module, k[len(name) + 1:]))
    return {"ok": True, "names": names, "all": exported, "attached": attached,
            "package": hasattr(module, "__path__"),
            "dep": stale or "deprecated" in (module.__doc__ or "")[:600].lower()}


def listing():
    found = []
    for top in TOPS:
        try:
            s = importlib.util.find_spec(top)
        except Exception:
            continue
        if s is None:
            continue
        found.append(top)
        for base in s.submodule_search_locations or ():
            for here, dirs, files in os.walk(base):
                dirs[:] = sorted(d for d in dirs if d.isidentifier() and d != "__pycache__")
                rel = os.path.relpath(here, base)
                prefix = top if rel == "." else top + "." + rel.replace(os.sep, ".")
                if rel != "." and "__init__.py" in files:
                    found.append(prefix)
                for f in sorted(files):
                    stem, _, ext = f.partition(".")
                    if stem.isidentifier() and stem not in ("__init__", "__main__") and (
                            ext == "py" or ext.endswith(("so", "pyd"))):
                        found.append(prefix + "." + stem)
    return sorted(set(found), key=lambda m: (m.count("."), m))


def main():
    skip = re.compile(spec["skip"])
    began = time.monotonic()
    names = [m for m in listing() if not skip.search(m)]
    if len(names) > 80:  # a large package: what changed and what re-exports it
        near = set(spec["stems"])
        names = [m for m in names if m.count(".") < 2
                 or near & {p.strip("_").lower() for p in m.split(".")}]
    names = names[: spec["limit"]]
    running, out = {}, {}

    def reap():
        pid, status = os.wait()
        name, path = running.pop(pid)
        try:
            with open(path) as f:
                out[name] = json.load(f)
        except Exception:
            late = os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGALRM
            out[name] = {"ok": False, "late": True} if late else {"ok": False, "error": "the interpreter stopped while importing it"}
        if os.path.exists(path):
            os.unlink(path)

    for i, name in enumerate(names):
        while len(running) >= spec["workers"]:
            reap()
        left = began + spec["budget"] - time.monotonic()
        if left <= 0:
            out[name] = {"ok": False, "late": True}
            continue
        path = os.path.join(spec["scratch"], "m%d.json" % i)
        pid = os.fork()
        if pid == 0:
            signal.setitimer(signal.ITIMER_REAL, min(30, left + 1))
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            sys.argv = ["python"]
            try:
                row = describe(name)
            except BaseException as error:
                row = {"ok": False, "error": type(error).__name__ + ": " + str(error)[:300]}
            with open(path, "w") as f:
                json.dump(row, f)
            os._exit(0)
        running[pid] = (name, path)
    while running:
        reap()
    with open(spec["out"], "w") as f:
        json.dump(out, f)


main()
'''

# Runs many scripts, each in its own forked child (or a fresh interpreter for
# the final confirmation), and writes one JSON line per script.
_BATCH_DRIVER = r'''
import importlib, json, os, shutil, signal, sys, time, traceback, types

spec = json.load(open(sys.argv[1]))
START = time.monotonic()


def child(code, home, fresh):
    os.setsid()
    signal.setitimer(signal.ITIMER_REAL, spec["seconds"])
    os.chdir(home)
    null = os.open(os.devnull, os.O_RDONLY)
    out = os.open(os.path.join(home, ".out"), os.O_WRONLY | os.O_CREAT, 0o600)
    err = os.open(os.path.join(home, ".err"), os.O_WRONLY | os.O_CREAT, 0o600)
    os.dup2(null, 0)
    os.dup2(out, 1)
    os.dup2(err, 2)
    if fresh:
        with open("probe.py", "w", encoding="utf-8") as f:
            f.write(code)
        os.execv(sys.executable, [sys.executable, "probe.py"])
    import warnings
    def warned(message, category, *_, **__):
        if issubclass(category, (DeprecationWarning, FutureWarning, PendingDeprecationWarning)):
            open(os.path.join(home, ".stale"), "w").close()
    warnings.simplefilter("always")
    warnings.showwarning = warned
    status, last = 0, ""
    main = types.ModuleType("__main__")
    sys.modules["__main__"] = main
    sys.argv = ["probe.py"]
    try:
        exec(compile(code, "probe.py", "exec"), main.__dict__)
    except SystemExit as e:
        status = e.code if isinstance(e.code, int) else int(e.code is not None)
        last = "SystemExit: %s" % e.code if status else ""
    except BaseException as e:
        status = 1
        last = "".join(traceback.format_exception_only(type(e), e))
    try:
        sys.stdout.flush()
    except Exception:
        pass
    if last:
        os.write(2, last.encode("utf-8", "replace"))
    os._exit(status & 255)


def last_line(text):
    """The exception line of a traceback, without the notes below it."""
    lines = [x for x in text.strip().splitlines() if x.strip()]
    for line in reversed(lines):
        head = line.split(":")[0]
        if not line[0].isspace() and head.replace(".", "").replace("_", "").isalnum() and (
                head.split(".")[-1][:1].isupper()):
            return line
    return lines[-1] if lines else ""


def one(job, home):
    os.makedirs(home)
    began = time.monotonic()
    pid = os.fork()
    if pid == 0:
        try:
            child(job[1], home, spec["fresh"])
        finally:
            os._exit(120)
    _, status = os.waitpid(pid, 0)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass

    def read(name, tail=False, size=6000):
        try:
            with open(os.path.join(home, name), "rb") as f:
                if tail and os.fstat(f.fileno()).st_size > 6000:
                    f.seek(-6000, 2)
                return f.read(size).decode("utf-8", "replace")
        except OSError:
            return ""
    timed = os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGALRM
    code = -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)
    err = last_line(read(".err", True)) if code else ""
    out = read(".out", size=40000)
    stale = os.path.exists(os.path.join(home, ".stale"))
    shutil.rmtree(home, ignore_errors=True)
    return [job[0], code, timed, out.replace(home, "<dir>"), err.replace(home, "<dir>"),
            stale]


def main():
    if not spec["fresh"]:
        for name in spec["preload"]:
            try:
                importlib.import_module(name)
            except BaseException:
                pass
    pids = []
    for w in range(spec["workers"]):
        pid = os.fork()
        if pid == 0:
            with open(spec["out"] + ".%d" % w, "w") as f:
                for i, job in enumerate(spec["jobs"][w :: spec["workers"]]):
                    if time.monotonic() - START > spec["budget"]:
                        break
                    row = one(job, os.path.join(spec["scratch"], "w%d-%d" % (w, i)))
                    f.write(json.dumps(row) + "\n")
                    f.flush()
            os._exit(0)
        pids.append(pid)
    for pid in pids:
        os.waitpid(pid, 0)


main()
'''

# Runs test files with pytest, one forked child per file. With ``record`` set,
# every call the tests make into the package is written down as source text.
_TEST_DRIVER = r'''
import ast, builtins, enum, functools, json, os, pathlib, random, signal, sys, time, types

spec = json.load(open(sys.argv[1]))
sys.path[:0] = spec["path"]
import pytest

START = time.monotonic()
CANON = spec["record"] or {}
FLAGS = spec["flags"]
SKIP_CALLS = {"super", "locals", "globals", "vars", "dir", "eval", "exec"}
known, calls, counts = {}, {}, {}
rng = random.Random(7)


class NotPlain(Exception):
    pass


class Mark(ast.NodeTransformer):
    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id in SKIP_CALLS:
            return node
        node.func = ast.copy_location(
            ast.Call(ast.Name("__scan_seen__", ast.Load()), [node.func], []), node.func)
        return node


def public(obj):
    try:
        return CANON.get(obj.__module__ + "." + obj.__qualname__)
    except Exception:
        return None


def use(path, need):
    """``module:Name`` -> the name, noting the import it needs."""
    need.add(path)
    return path.partition(":")[2]


def text(value, need, depth=0):
    """Source text that rebuilds ``value``, or NotPlain."""
    if depth > 6:
        raise NotPlain
    t = type(value)
    if value is None or t in (bool, int, float, str, bytes, complex):
        r = repr(value)
        if len(r) > 400 or r in ("nan", "inf", "-inf"):
            raise NotPlain
        return r
    if t in (list, tuple, set, frozenset, dict) and len(value) > 40:
        raise NotPlain
    if t is dict:
        return "{" + ", ".join(text(k, need, depth + 1) + ": " + text(v, need, depth + 1)
                               for k, v in value.items()) + "}"
    if t in (list, tuple, set, frozenset):
        parts = [text(v, need, depth + 1) for v in value]
        if t is list:
            return "[" + ", ".join(parts) + "]"
        if t is tuple:
            return "(" + ", ".join(parts) + ("," if len(parts) == 1 else "") + ")"
        return t.__name__ + "([" + ", ".join(sorted(parts)) + "])"
    if isinstance(value, enum.Enum) and public(t):
        return use(public(t), need) + "." + value.name
    if isinstance(value, pathlib.PurePath):
        need.add("pathlib:Path")
        return "Path(%r)" % str(value)
    if isinstance(value, (type, types.FunctionType, types.BuiltinFunctionType)):
        name = getattr(value, "__name__", "")
        if getattr(builtins, name, None) is value:
            return name
        if public(value):
            return use(public(value), need)
        raise NotPlain
    row = known.get(id(value))
    if row and row[0] is value and not row[2]:
        need.update(row[3])
        return row[1]
    raise NotPlain


def spelled(name, value, path, need):
    if type(value) is int and value > 1 and "flag" in str(name).lower():
        module = path.partition(":")[0]
        bits, left = [], value
        for flag, bit in FLAGS.get(module, {}).items():
            if bit & left:
                bits.append(flag)
                left &= ~bit
        if not left:
            need.update(module + ":" + b for b in bits)
            return " | ".join(bits)
    return text(value, need)


def arguments(func, path, a, k, need):
    try:
        names = list(func.__code__.co_varnames[: func.__code__.co_argcount])
    except AttributeError:
        names = []
    names += [""] * len(a)
    parts = [spelled(names[i], v, path, need) for i, v in enumerate(a)]
    parts += [n + "=" + spelled(n, v, path, need) for n, v in k.items()]
    return ", ".join(parts)


def note(path, lines, expr, need):
    whole = "\n".join(lines + [expr])
    if len(whole) > 1200 or os.sep + "pytest-" in whole or spec["scratch"] in whole:
        return
    bucket = calls.setdefault(path, {})
    counts[path] = counts.get(path, 0) + 1
    if whole in bucket:
        return
    if len(bucket) >= spec["keep"]:
        if rng.random() > spec["keep"] / counts[path]:
            return
        bucket.pop(rng.choice(list(bucket)))
    bucket[whole] = {"path": path, "lines": list(lines), "expr": expr, "need": sorted(need)}


def seen(func):
    if type(func) in (types.MethodType, types.BuiltinMethodType, types.MethodWrapperType):
        owner = getattr(func, "__self__", None)
        row = known.get(id(owner))
        if row and row[0] is owner:
            return functools.partial(on_object, func, row)
        if isinstance(owner, type) and public(owner) and func.__name__.isidentifier():
            need = set()
            base = use(public(owner), need) + "." + func.__name__
            return functools.partial(on_name, func, public(owner) + "." + func.__name__, base, need)
    path = public(func) if callable(func) else None
    if path is None:
        return func
    need = set()
    return functools.partial(on_name, func, path, use(path, need), need)


def on_name(func, path, base, need, /, *a, **k):
    need = set(need)
    try:
        expr = base + "(" + arguments(func, path, a, k, need) + ")"
    except Exception:
        expr = None
    result = func(*a, **k)
    if expr is not None:
        note(path, [], expr, need)
        remember(result, expr, need)
    return result


def on_object(func, row, /, *a, **k):
    need = set(row[3])
    path = (public(type(row[0])) or row[1].split("(")[0]) + "." + func.__name__
    try:
        call = "obj." + func.__name__ + "(" + arguments(func, path, a, k, need) + ")"
    except Exception:
        call = None
    lines = ["obj = " + row[1]] + row[2]
    result = func(*a, **k)
    if call is not None and len(row[2]) < 10:
        note(path, lines, call, need)
        row[2].append(call)
        row[3].update(need)
    return result


def remember(result, expr, need):
    kind = type(result)
    if kind.__module__ != "builtins" and not isinstance(
            result, (type, enum.Enum, pathlib.PurePath)):
        known[id(result)] = [result, expr, [], set(need)]


class Plugin:
    def __init__(self, sink):
        self.sink, self.rows, self.lines = sink, {}, {}

    def pytest_runtest_logreport(self, report):
        row = self.rows.setdefault(report.nodeid, {"ok": True})
        if report.outcome != "passed" or hasattr(report, "wasxfail"):
            row["ok"] = False
            row["how"] = report.outcome
            crash = getattr(report.longrepr, "reprcrash", None)
            row["message"] = (getattr(crash, "message", "") or str(report.longrepr))[:600]
            row["line"] = self.lines.get(report.nodeid, 0)
        if report.when == "teardown":
            known.clear()
            self.sink.write(json.dumps([report.nodeid, row]) + "\n")
            self.sink.flush()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        if call.excinfo is not None:
            for entry in call.excinfo.traceback:
                if str(entry.path) == str(item.path):
                    self.lines[item.nodeid] = entry.lineno + 1
        yield

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item):
        def stop(*_):
            raise TimeoutError("the test took longer than %d seconds" % spec["seconds"])
        signal.signal(signal.SIGALRM, stop)
        signal.setitimer(signal.ITIMER_REAL, spec["seconds"])
        yield
        signal.setitimer(signal.ITIMER_REAL, 0)


def one(index, name):
    os.setsid()
    os.chdir(spec["root"])
    null = os.open(os.devnull, os.O_RDWR)
    log = os.open(os.path.join(spec["scratch"], "log%d" % index), os.O_WRONLY | os.O_CREAT, 0o600)
    os.dup2(null, 0)
    os.dup2(log, 1)
    os.dup2(log, 2)
    builtins.__scan_seen__ = seen if CANON else (lambda f: f)
    sink = open(spec["out"] + ".%d" % index, "w")
    args = [name, "-q", "-p", "no:cacheprovider", "--continue-on-collection-errors",
            "-o", "addopts=", "-o", "required_plugins=", "-o", "filterwarnings=default",
            "-o", "xfail_strict=false",
            "--basetemp", os.path.join(spec["scratch"], "t%d" % index)]
    sys.argv = ["pytest"] + args
    pytest.main(args, plugins=[Plugin(sink)])
    if CANON:
        rows = [r for bucket in calls.values() for r in bucket.values()]
        sink.write(json.dumps(["", rows]) + "\n")
    sink.close()
    os._exit(0)


def main():
    for name in spec["rewrite"] if CANON else ():
        path = os.path.join(spec["root"], name)
        try:
            with open(path, encoding="utf-8") as f:
                tree = Mark().visit(ast.parse(f.read()))
            body = ast.unparse(ast.fix_missing_locations(tree))
        except Exception:
            continue
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
    running, todo = {}, list(enumerate(spec["files"]))
    while todo or running:
        now = time.monotonic()
        while todo and len(running) < spec["workers"] and now - START < spec["budget"]:
            index, name = todo.pop(0)
            pid = os.fork()
            if pid == 0:
                try:
                    one(index, name)
                finally:
                    os._exit(1)
            running[pid] = now
        if not running:
            break
        pid, _ = os.waitpid(-1, os.WNOHANG)
        if pid:
            running.pop(pid, None)
            continue
        for pid, began in list(running.items()):
            if now - began > spec["file_seconds"] or now - START > spec["budget"]:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
        time.sleep(0.02)


main()
'''


# --------------------------------------------------------------------------
# Running things: one lab per scan
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Run:
    """What one script did on one side."""

    exit_code: int
    timed_out: bool
    stdout: str
    error: str
    stale: bool = False  # a deprecation warning was shown
    shown: str | None = None  # stdout without the side's own version number

    @property
    def compared(self) -> str:
        return _plain(self.stdout if self.shown is None else self.shown)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True)
class _Script:
    """A candidate probe: ``fold`` groups scripts that show the same thing."""

    code: str
    title: str
    area: str
    fold: str
    claim: str = ""
    confidence: float = 0.4
    names: tuple[str, ...] = ()  # what a changelog would call it, specific first


_ADDRESS = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")
_SITE = re.compile(r"/[^\s'\"]*/site-packages/")


def _plain(text: str) -> str:
    text = _SITE.sub("<site>/", _ADDRESS.sub("<address>", text))
    return re.sub(r"(\.py:)\d+", r"\1#", text)


def _own_version(text: str, version: str, names: Iterable[str], code: str) -> str:
    """``text`` with this side's own version taken out where it is certain to
    be that: after the package's name or the word version, or as the whole
    answer to ``package.__version__``. Any other number is a result."""
    number = re.escape(version) + r"(?!\w|\.\d)"
    if re.search(r"\b__version__\)*\s*$", code) and re.fullmatch(
            rf"['\"]?{number}['\"]?\s*", text):
        return "<version>"
    words = "|".join(re.escape(n).replace("_", "[-_.]").replace(r"\-", "[-_.]")
                     for n in names if n)
    return re.sub(rf"(?i)(\b(?:{words}|\w*version)[^\w\n]{{1,4}}v?){number}",
                  r"\1<version>", text)


def _error_kind(error: str) -> str:
    """The error without the values in it: two inputs, one cause."""
    kind, _, text = _plain(error).partition(":")
    # The missing name is the cause; every other quoted text is a value.
    text = re.sub(r"(attribute|argument|name|module|key) '(\w+)'", r"\1 \2", text)
    text = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`", "*", text)
    text = re.sub(r"\b[A-Z][A-Za-z]*[a-z][A-Z]?\w*\b(?!:)", "*", text)
    return f"{kind}:{re.sub(r'[0-9]+', '#', text)}"[:120]


def _difference(old: _Run | None, new: _Run | None) -> str | None:
    """What kind of difference this is, None when it is not a regression."""
    if old is None or new is None or not old.ok:
        return None
    if new.timed_out:
        return "hangs"
    if new.exit_code < 0:
        return "crashes"
    if new.exit_code:
        return _error_kind(new.error)
    if "<address>" in _plain(old.stdout) + _plain(new.stdout):
        return None  # how an opaque object presents itself
    return "value" if old.compared != new.compared else None


def _written_rows(folder: int) -> list[object]:
    """The JSON lines in the ``out*`` files of an open directory.

    Sandboxed code wrote them and may have put anything there: only regular
    files are opened, never through a link or waiting for a writer, and only
    ``_MAX_OUTPUT`` bytes are read in all. What is cut off counts as not run.
    """
    rows: list[object] = []
    left = _MAX_OUTPUT
    for name in sorted(n for n in os.listdir(folder) if n.startswith("out"))[:5000]:
        try:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        except OSError:
            continue
        facts = os.fstat(fd)
        if not stat.S_ISREG(facts.st_mode) or facts.st_nlink != 1:
            os.close(fd)
            continue
        with os.fdopen(fd, "rb") as file:
            data = file.read(left)
        left -= len(data)
        for line in data.decode("utf-8", "replace").splitlines():
            try:
                rows.append(json.loads(line))
            except (ValueError, RecursionError):
                continue
    return rows


class _Lab:
    """The two sides plus a scratch directory; every run goes through here."""

    def __init__(self, pair: Pair, sandbox: Sandbox, kind: str) -> None:
        self.pair, self.sandbox = pair, sandbox
        self.home = pair.root / "scan" / kind
        shutil.rmtree(self.home, ignore_errors=True)
        self.home.mkdir(parents=True, exist_ok=True)
        self.count = 0
        self.scripts_run = 0
        self.deadline = monotonic() + _SCAN_SECONDS
        self.late: set[str] = set()  # modules not looked at in time

    def leave_notes(self) -> None:
        """For ``scan_notes``; next to the scratch directories, where the
        sandbox cannot write."""
        path = self.home.parent / f"{self.home.name}-not-reached.json"
        path.write_text(json.dumps(sorted(self.late)), encoding="utf-8")

    def place(self, label: str) -> Path:
        self.count += 1
        path = self.home / f"{self.count:02d}-{label}"
        path.mkdir(exist_ok=True)
        return path

    def drive(
        self, side: Side, place: Path, driver: str, spec: dict[str, object], *,
        timeout: int, seed: int = 0, tests: bool = False,
    ) -> list[object]:
        """Run ``driver`` on ``side``; the JSON lines it wrote.

        ``place`` may hold what sandboxed code left there in an earlier call,
        so the host creates nothing in it under a name that code could know.
        The driver and its settings live outside it and are read-only there.
        """
        control = Path(tempfile.mkdtemp(prefix="driver-", dir=self.home))
        work = Path(tempfile.mkdtemp(prefix="run-", dir=place))
        # Held open from before the run: replacing the directory by a link
        # afterwards does not move it.
        folder = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            (work / "scratch").mkdir()
            (control / "driver.py").write_text(driver, encoding="utf-8")
            spec = {**spec, "workers": _WORKERS, "scratch": str(work / "scratch"),
                    "out": str(work / "out")}
            (control / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            read = [side.root, control]
            env = {"PYTHONHASHSEED": str(seed), "PYTHONDONTWRITEBYTECODE": "1"}
            tools = tools_path(self.pair)
            if tests and tools.is_dir():
                read.append(tools)
                env["PYTHONPATH"] = str(tools)
            self.sandbox.run(
                [str(side.python), str(control / "driver.py"), str(control / "spec.json")],
                read=read, write=place, cwd=place, env=env, timeout=timeout,
            )
            return _written_rows(folder)
        finally:
            os.close(folder)
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(control, ignore_errors=True)

    def surface(self, side: Side) -> dict[str, dict]:
        rows = self.drive(
            side, self.place(f"surface-{side.name}"), _SURFACE_DRIVER,
            {"modules": self.pair.modules, "skip": _SKIP_MODULES, "limit": _MODULE_LIMIT,
             "stems": sorted(_changed_stems(self.pair)), "budget": _SURFACE_SECONDS},
            timeout=_SCAN_SECONDS,
        )
        return rows[0] if rows and isinstance(rows[0], dict) else {}

    def batch(
        self, side: Side, codes: Sequence[str], preload: Iterable[str] = (), *,
        fresh: bool = False, seed: int = 1, budget: int = _BATCH_SECONDS,
    ) -> dict[int, _Run]:
        if not codes:
            return {}
        if not fresh:  # confirming a difference already seen is never cut short
            budget = min(budget, int(self.deadline - monotonic()))
            if budget < 1:
                return {}  # not run on this side: unknown, never a difference
        self.scripts_run += len(codes)
        rows = self.drive(
            side, self.place(f"batch-{side.name}"), _BATCH_DRIVER,
            {"jobs": list(enumerate(codes)), "preload": sorted(preload), "fresh": fresh,
             "seconds": 10 if fresh else _SCRIPT_SECONDS, "budget": budget},
            timeout=budget + 60, seed=seed,
        )
        names = (self.pair.name, *self.pair.modules)
        runs = {}
        for row in rows:
            if not isinstance(row, list) or [type(v) for v in row] != [int, int, bool, str, str, bool]:
                continue
            number, *result = row
            if 0 <= number < len(codes):
                runs[number] = _Run(*result, shown=_own_version(
                    result[2], side.version, names, codes[number]))
        return runs

    def both(
        self, codes: Sequence[str], preload: Iterable[str] = (), *,
        fresh: bool = False, seed: int = 1, old_first: bool = False,
        budget: int = _BATCH_SECONDS,
    ) -> list[tuple[_Run | None, _Run | None]]:
        """Each script on both sides, same order. ``old_first`` skips the new
        side for scripts the old version refuses."""
        preload = list(preload)
        if old_first:
            old = self.batch(self.pair.old, codes, preload, fresh=fresh, seed=seed, budget=budget)
            kept = [i for i, run in sorted(old.items()) if run.ok]
            part = self.batch(
                self.pair.new, [codes[i] for i in kept], preload, fresh=fresh, seed=seed,
                budget=budget,
            )
            new = {i: part[n] for n, i in enumerate(kept) if n in part}
        else:
            with worker_pool(2) as pool:
                left = pool.submit(self.batch, self.pair.old, codes, preload, fresh=fresh, seed=seed, budget=budget)
                right = pool.submit(self.batch, self.pair.new, codes, preload, fresh=fresh, seed=seed, budget=budget)
                old, new = left.result(), right.result()
        return [(old.get(i), new.get(i)) for i in range(len(codes))]

    def confirm(self, scripts: Sequence[_Script]) -> list[tuple[_Script, _Run, _Run]]:
        """The scripts that differ in both of two rounds of fresh processes."""
        rounds = [
            self.both([s.code for s in scripts], fresh=True, seed=seed) for seed in (2, 3)
        ]
        kept = []
        for script, *runs in zip(scripts, *rounds, strict=True):
            old, new = runs[0]
            shown = {
                (_plain(a.stdout), a.ok, _plain(b.stdout), _difference(a, b))
                for a, b in runs if a is not None and b is not None
            }
            if old and new and len(shown) == 1 and _difference(old, new) is not None and all(
                    a is not None and b is not None for a, b in runs):
                kept.append((script, old, new))
        return kept


def _short(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _seen(old: _Run, new: _Run) -> str:
    """The observed difference in one sentence."""
    after = "hangs" if new.timed_out else (
        f"fails with {_short(_plain(new.error))}" if not new.ok
        else f"prints {_short(_plain(new.stdout), 100) or 'nothing'}"
    )
    return f"Old prints {_short(_plain(old.stdout), 100) or 'nothing'}; new {after}."


def _probe(script: _Script, origin: str, extra: str = "") -> Probe:
    digest = hashlib.sha256(script.code.encode()).hexdigest()[:10]
    return Probe(
        id=f"{origin}-{digest}", title=script.title, code=script.code, origin=origin,
        area=script.area, claim=" ".join(p for p in (script.claim, extra) if p),
        confidence=round(max(0.05, min(0.95, script.confidence)), 2),
    )


# --------------------------------------------------------------------------
# What the author announced
# --------------------------------------------------------------------------

_LEAVING = re.compile(
    r"\b(remov|drop|delet|renam|deprecat|no longer|replac|moved|gone|now requires?"
    r"|keyword-only|positional-only|breaking|incompatib|backwards?|raises?|disallow|reject|"
    r"stricter|refus|instead of|chang)", re.I,
)


class _Announcement:
    """Looks up what the changelog delta says about a name."""

    def __init__(self, text: str) -> None:
        items: list[str] = []
        current: list[str] = []
        for line in text.splitlines():
            if not line.strip() or re.match(r"\s*([-*+\u2022]|\d+[.)])\s+", line):
                items.append(" ".join(current))
                current = []
            current.append(line.strip())
        items.append(" ".join(current))
        self.sentences = [
            part.strip() for item in items for part in re.split(r"(?<=[.;:])\s+(?=[A-Z`])", item)
            if len(part.strip()) > 8
        ]

    def about(self, *names: str) -> tuple[str, bool]:
        """The sentence naming one of ``names`` and whether it announces a
        loss. Earlier names are the more specific ones."""
        for name in names:
            short = name.rsplit(".", 1)[-1].rsplit(":", 1)[-1]
            if len(short) < 2:
                continue
            # An ordinary word ("get", "copy") counts only when marked as code.
            word = re.escape(short)
            pattern = (
                rf"[`'\".]{word}\b|\b{word}[(=]" if short.isalpha() and short.islower()
                else rf"(?<!\w){word}(?!\w)"
            )
            hits = [x for x in self.sentences if re.search(pattern, x)]
            if hits:
                leaving = next((x for x in hits if _LEAVING.search(x)), None)
                return _short(leaving or hits[0], 220), leaving is not None
        return "", False


def _weigh(script: _Script, news: _Announcement, *names: str) -> _Script:
    """Quote what was announced about ``names``, most specific first. A loss
    announced for the first of them is unlikely to be an accident."""
    quote, leaving = news.about(names[0])
    if not quote:
        quote, leaving = news.about(*names[1:])[0], False
    if not quote:
        return script
    said = "The changelog announces" if leaving else "The changelog mentions"
    return replace(
        script, claim=f'{script.claim} {said}: "{quote}"'.strip(),
        confidence=script.confidence * (0.35 if leaving else 0.8),
    )


_COMMON = set("the and for with now when that this from not are was has its which into will "
              "support change changes breaking error object objects value values".split())


def _judge(
    script: _Script, old: _Run, new: _Run, news: _Announcement, grew: Callable[[str], bool],
) -> _Script:
    """Lower the confidence of a behaviour difference that looks meant."""
    weight, claim = script.confidence, script.claim
    if old.stale:
        weight, claim = weight * 0.3, claim + " The old version already warned about this use."
    quote, leaving = news.about(script.area)
    if quote:
        # The entry must be about this difference, not only this function.
        name = script.area.rsplit(".", 1)[-1].lower()
        ours = set(re.findall(r"[a-z]{3,}", f"{script.title} {script.code} {new.error}".lower()))
        theirs = set(re.findall(r"[a-z]{3,}", quote.lower())) - _COMMON
        theirs -= set(re.findall(r"[a-z]{3,}", script.area.lower())) | {name}
        close = leaving and len(ours & theirs) >= 2
        weight *= 0.35 if close else 0.85
        claim += f' The changelog {"announces" if close else "mentions"}: "{quote}"'
    heads = [re.match(r"<?[A-Z]\w*[( ]", r.stdout) for r in (old, new)]
    if new.ok and all(heads) and heads[0][0] == heads[1][0]:  # type: ignore[index]
        weight, claim = weight * 0.5, claim + " Only the printed form of the object differs."
    if new.error and grew(new.error):
        weight, claim = weight * 0.8, claim + " The new version raises this error on purpose."
    return replace(script, confidence=weight, claim=claim.strip())


def _new_messages(pair: Pair) -> Callable[[str], bool]:
    """Whether an error text is written in the new code and not in the old."""

    def corpus(side: Side) -> str:
        paths = [side.source / c for c in pair.changed
                 if Path(c).suffix in (".py", ".pyx", ".pxi", ".c", ".rs", ".h", ".cpp")]
        return re.sub(r"[\"']\s*\n?\s*f?[\"']|\s+", " ", " ".join(_read(p) for p in paths[:400]))

    old, new = corpus(pair.old), corpus(pair.new)

    def grew(error: str) -> bool:
        parts = re.split(r"'[^']*'|\"[^\"]*\"|\d+|<[^>]*>", error.partition(": ")[2])
        longest = " ".join(max(parts, key=len, default="").split())
        return len(longest) > 11 and longest in new and longest not in old

    return grew


# --------------------------------------------------------------------------
# Public surface: old against new
# --------------------------------------------------------------------------

_VERSION_NAME = re.compile(r"^(version|ver|version_info|build|release|date|author|copyright)", re.I)
_POSITIONAL, _EITHER, _REST, _KEYWORD, _EXTRA = range(5)
_DUMMIES = {"object", "Generic", "Protocol", "ABC", "NamedTuple", "TypedDict"}


def _public(module: str) -> bool:
    return not re.search(_SKIP_MODULES, module)


def _by_name(modules: dict[str, dict]) -> dict[str, tuple[str, str]]:
    """Home of each class and function -> (module, name) a user imports it by.

    A name is offered by the module that defines it, by a package that
    re-exports it, or by any module that lists it in ``__all__``.
    """
    best: dict[str, tuple[tuple[int, int, int], tuple[str, str]]] = {}
    for module, row in modules.items():
        if not row.get("ok"):
            continue
        for name, item in row["names"].items():
            if item["kind"] not in ("class", "function") or not _offered(module, name, row):
                continue
            home = f"{item['home']}.{item['qual']}"
            rank = (name not in (row["all"] or ()), module.count("."), len(module))
            if home not in best or rank < best[home][0]:
                best[home] = (rank, (module, name))
    return {home: path for home, (_, path) in best.items()}


def _offered(module: str, name: str, row: dict) -> bool:
    item = row["names"][name]
    if name.startswith("_") or item["kind"] == "typing":
        return False
    top = module.split(".")[0]
    if row["all"] is not None and name in row["all"]:
        return True
    if item["kind"] == "module" or item["origin"].startswith("ext:"):
        return False
    if item["home"] and item["home"].split(".")[0] != top and item["home"] != "builtins":
        return False
    if item["origin"].startswith("pkg:"):
        # An import between two of the package's modules is not an offer,
        # unless it lifts the name out of a private module.
        return row["all"] is None and (
            row["package"] or any(p.startswith("_") for p in item["origin"][4:].split("."))
        )
    return row["all"] is None or item["kind"] == "class"


def _accepts(rows: list[list], positional: int, keywords: Iterable[str]) -> str | None:
    """Why ``rows`` (a signature) refuses this call shape, None when it fits."""
    slots = [r for r in rows if r[1] in (_POSITIONAL, _EITHER)]
    if positional > len(slots) and not any(r[1] == _REST for r in rows):
        return "takes fewer positional arguments"
    given = {r[0] for r in slots[:positional]}
    names = {r[0] for r in rows if r[1] in (_EITHER, _KEYWORD)}
    for name in keywords:
        if name in given:
            return f"gets {name} twice"
        if name not in names and not any(r[1] == _EXTRA for r in rows):
            return f"no longer accepts {name}="
        given.add(name)
    for r in rows:
        if r[1] in (_POSITIONAL, _EITHER, _KEYWORD) and r[2] is None and r[0] not in given:
            return f"now requires {r[0]}"
    return None


def _narrowing(old: list[list], new: list[list]) -> Iterator[tuple[str, int, list[str]]]:
    """Call shapes the old signature took and the new one refuses:
    (what changed, positional arguments, keyword arguments)."""
    slots = [r for r in old if r[1] in (_POSITIONAL, _EITHER)]
    needed = [r for r in slots if r[2] is None]
    must = [r[0] for r in old if r[1] == _KEYWORD and r[2] is None]
    base = len(needed)
    why = _accepts(new, base, must)
    if why:
        yield why, base, must
        return
    for r in old:
        if r[1] in (_EITHER, _KEYWORD) and r[2] is not None and not r[0].startswith("_"):
            why = _accepts(new, base, [*must, r[0]])
            if why:
                yield why, base, [*must, r[0]]
    for r in needed:
        # A required parameter usually goes by position; by name it is a
        # smaller loss, and only visible when its name went away.
        if r[1] == _EITHER and not r[0].startswith("_"):
            index = needed.index(r)
            rest = [q[0] for q in needed[index:]]
            if all(q[1] == _EITHER for q in needed[index:]):
                why = _accepts(new, index, [*must, *rest])
                if why and r[0] in why:
                    yield why, index, [*must, *rest]
    if len(slots) > base:
        for count in range(base + 1, len(slots) + 1):
            why = _accepts(new, count, must)
            if why:
                yield f"no longer takes {slots[count - 1][0]} by position", count, must
                return
        after = [r for r in new if r[1] in (_POSITIONAL, _EITHER)]
        names = [r[0] for r in after]
        for index, r in enumerate(slots):
            if r[0] in names and names.index(r[0]) != index and index < len(after):
                yield f"moved {r[0]} to another position", -1, []
                return


def _call_name(module: str, dotted: str) -> tuple[str, str]:
    return f"from {module} import {dotted.split('.')[0]}", dotted


def _signature_scripts(
    module: str, dotted: str, old: list[list] | None, new: list[list] | None, bound: bool,
) -> Iterator[_Script]:
    if not old or not new or old == new:
        return
    if bound:
        old = old[1:] if old and old[0][1] in (_POSITIONAL, _EITHER) else old
        new = new[1:] if new and new[0][1] in (_POSITIONAL, _EITHER) else new
    load, name = _call_name(module, dotted)
    seen = 0
    for why, count, keywords in _narrowing(old, new):
        if seen == 2:
            return
        seen += 1
        slots = [r[0] for r in old if r[1] in (_POSITIONAL, _EITHER)]
        if count < 0:
            body = f"print([p for p in inspect.signature({name}).parameters][:{len(slots) + bound}])"
            text = "# the order positional arguments are read in"
        else:
            values = ["None"] * bound + [f'"{s}"' for s in slots[:count]]
            values += [f'{k}="{k}"' for k in keywords]
            body = f"inspect.signature({name}).bind({', '.join(values)})\nprint('accepted')"
            text = "# checks the call against the signature without making it"
        yield _Script(
            code=f"import inspect\n{load}\n\n{text}\n{body}\n",
            title=f"{dotted}() {why}", area=f"{module}.{dotted}", fold=f"signature:{why}",
            claim=f"A call the old {dotted}() accepted is refused by the new one."
            if count >= 0 else f"Positional calls of {dotted}() now mean something else.",
            confidence=0.45, names=tuple(keywords[-1:]),
        )
    before = {r[0]: r[2] for r in old if r[2] not in (None, "<object>")}
    for r in new:
        was = before.get(r[0])
        if was is None or r[2] in (None, "<object>", was) or "None" in (was, r[2]):
            continue
        yield _Script(
            code=f"import inspect\n{load}\n\n"
            f"print(inspect.signature({name}).parameters[{r[0]!r}].default)\n",
            title=f"{dotted}() uses {r[0]}={r[2]} when it is not given; it was {was}",
            area=f"{module}.{dotted}", fold=f"default:{r[0]}:{was}:{r[2]}",
            claim=f"The default of {r[0]} changed.", confidence=0.3, names=(r[0],),
        )


def _surface_scripts(
    old: dict[str, dict], new: dict[str, dict], news: _Announcement, words: set[str],
) -> list[_Script]:
    """Candidates from comparing the two public surfaces. ``words`` are the
    names the old documentation and tests use."""
    found: list[_Script] = []
    offered = _by_name(old)
    lost_modules: dict[str, str] = {}
    gone: dict[str, list[tuple[str, bool]]] = defaultdict(list)
    done: set[str] = set()

    for module, row in old.items():
        if not row.get("ok") or not _public(module):
            continue
        other = new.get(module)
        if other is None or not other.get("ok"):
            if any(module.startswith(lost + ".") for lost in lost_modules):
                continue
            lost_modules[module] = ""
            why = "does not exist any more" if other is None else "no longer imports"
            weight = 0.15 if row["dep"] else 0.3 + 0.3 * (module.split(".")[-1] in words)
            if other is not None:
                weight = 0.6
            found.append(_weigh(_Script(
                code=f"import {module}\n\nprint('imported')\n", title=f"import {module} fails: it {why}",
                area=module, fold=f"module:{module}",
                claim=("The module was marked deprecated." if row["dep"] else
                       f"The new version {why.replace('it ', '')}: {module}."),
                confidence=weight,
            ), news, module))
            continue
        for name, item in row["names"].items():
            if not _offered(module, name, row):
                continue
            home = f"{item['home']}.{item['qual']}"
            known = item["kind"] in ("class", "function")
            if name not in other["names"]:
                if known and offered.get(home) not in (None, (module, name)):
                    best = offered[home]
                    if best[1] not in new.get(best[0], {}).get("names", {}):
                        continue  # reported where users import it from
                if not _VERSION_NAME.match(name):
                    gone[module].append((name, bool(item.get("dep"))))
                continue
            if known and offered.get(home) == (module, name) and home not in done:
                done.add(home)
                found.extend(
                    _weigh(s, news, *s.names, s.area, name) if not item.get("dep")
                    else replace(s, confidence=0.1, claim=s.claim + " It was marked deprecated.")
                    for s in _compare(module, name, item, other["names"][name], done)
                )
        if row["package"] and "." not in module:
            for name in row["attached"]:
                if (name in other["attached"] or not _public(f"{module}.{name}")
                        or not new.get(f"{module}.{name}", {}).get("ok")):
                    continue
                found.append(_weigh(_Script(
                    code=f"import {module}\n\nprint({module}.{name}.__name__)\n",
                    title=f"{module}.{name} is not there after a plain `import {module}`",
                    area=f"{module}.{name}", fold=f"attached:{module}",
                    claim=f"Code that never wrote `import {module}.{name}` stops working.",
                    confidence=0.3,
                ), news, name))
    # A signature nobody documented or tested is most likely internal.
    found = [
        replace(s, confidence=s.confidence * 0.5, claim=s.claim + " The old docs do not mention it.")
        if s.fold.startswith(("signature:", "default:", "members:"))
        and s.area.rsplit(".", 1)[-1] not in words else s
        for s in found
    ]
    for module, names in gone.items():
        found.extend(_gone_scripts(module, names, old, new, news, words))
    return found


def _gone_scripts(
    module: str, names: list[tuple[str, bool]], old: dict[str, dict], new: dict[str, dict],
    news: _Announcement, words: set[str],
) -> Iterator[_Script]:
    """One probe for the announced removals of a module, one per other name
    (one for all of them when there are many)."""
    announced, silent = [], []
    for name, stale in names:
        quote, leaving = news.about(name)
        (announced if leaving or stale else silent).append((name, quote, stale))
    listed = old[module]["all"]
    if announced:
        some = ", ".join(n for n, _, _ in announced[:12])
        quote = next((q for _, q, _ in announced if q), "")
        yield _Script(
            code=_missing_code(module, [n for n, _, _ in announced]),
            title=f"{module} no longer has {some} (announced or deprecated before)",
            area=module, fold=f"announced:{module}",
            claim="These removals were announced or the names were deprecated."
            + (f' The changelog says: "{quote}"' if quote else ""),
            confidence=0.1,
        )
    rows = []
    for name, _, _ in silent:
        known = name in words
        weight = 0.4 + 0.2 * known + 0.1 * (listed is not None) + 0.1 * (module.count(".") == 0)
        elsewhere = next(
            (m for m, r in new.items() if m != module and r.get("ok") and _public(m)
             and name in r["names"] and _offered(m, name, r)), "")
        hint = f" It now lives in {elsewhere}." if elsewhere else ""
        if f"_{name}" in new[module]["names"]:
            hint = f" Only _{name} is left."
        rows.append((name, weight, hint, known))
    if len(rows) > 3:
        rows.sort(key=lambda r: -r[1])
        some = ", ".join(r[0] for r in rows[:8]) + (" and more" if len(rows) > 8 else "")
        yield _Script(
            code=_missing_code(module, [r[0] for r in rows]),
            title=f"{module} no longer has {some}", area=module, fold=f"gone:{module}",
            claim=f"{len(rows)} public names disappeared and the changelog names none of them.",
            confidence=rows[0][1],
        )
        return
    for name, weight, hint, known in rows:
        yield _Script(
            code=f"from {module} import {name}\n\nprint('imported')\n",
            title=f"from {module} import {name} fails", area=f"{module}.{name}",
            fold=f"gone:{module}.{name}",
            claim=f"The name disappeared and the changelog does not say so.{hint}"
            + (" The old docs or tests use it." if known else ""),
            confidence=weight,
        )


def _missing_code(module: str, names: list[str]) -> str:
    listing = textwrap.fill(", ".join(repr(n) for n in names), 84,
                            initial_indent="    ", subsequent_indent="    ")
    return (f"import {module} as module\n\nnames = [\n{listing},\n]\n"
            "print('missing:', [n for n in names if not hasattr(module, n)])\n")


def _compare(module: str, name: str, old: dict, new: dict, done: set[str]) -> Iterator[_Script]:
    """What one class or function lost."""
    area = f"{module}.{name}"
    if old["kind"] == "class" and new["kind"] != "class":
        yield _Script(
            code=f"from {module} import {name}\n\nprint(isinstance(1, {name}))\n",
            title=f"{name} is no longer a class, so isinstance() and subclassing fail",
            area=area, fold=f"kind:{area}", claim="It is something else now.", confidence=0.4)
        return
    if old["kind"] == "class" and "sig" in old and not old.get("exc"):
        yield from _signature_scripts(module, name, old["sig"], new["sig"], False)
    elif old["kind"] == "function":
        yield from _signature_scripts(module, name, old["sig"], new["sig"], False)
    if "members" not in old or "members" not in new or old["typeonly"]:
        return
    top = module.split(".")[0]
    left = {b[1] for b in new["bases"]} | {new["qual"]}
    for home, base in old["bases"]:
        if base in left or base in _DUMMIES or base.startswith("_") or "." in base:
            continue
        if home.split(".")[0] == top and any(p.startswith("_") for p in home.split(".")):
            continue
        load = f"import {home}\n" if home != "builtins" else ""
        full = f"{home}.{base}" if home != "builtins" else base
        text = f"an `except {base}` no longer catches {name}" if old["exc"] else (
            f"{name} is no longer a {base}")
        yield _Script(
            code=f"{load}from {module} import {name}\n\nprint(issubclass({name}, {full}))\n",
            title=text[0].upper() + text[1:], area=area, fold=f"base:{base}",
            claim=f"{base} is not among its base classes any more.",
            confidence=0.55 if old["exc"] else 0.4)
    if new["sealed"] and not old["sealed"]:
        yield _Script(
            code=f"from {module} import {name}\n\n\nclass Child({name}):\n    pass\n\n\nprint('subclassed')\n",
            title=f"{name} can no longer be subclassed", area=area, fold="sealed",
            claim="Subclassing worked before.", confidence=0.5)
    fresh = sorted(set(new["abstract"]) - set(old["abstract"]))
    if fresh:
        yield _Script(
            code=f"from {module} import {name}\n\n"
            f"print(sorted(getattr({name}, '__abstractmethods__', ())))\n",
            title=f"Subclasses of {name} must now define {', '.join(fresh)}", area=area,
            fold="abstract", claim="Existing subclasses cannot be created any more.",
            confidence=0.45)
    lost = [n for n, m in old["members"].items()
            if n not in new["members"] and not m.get("dep") and f"{m['home']}.{n}" not in done]
    done.update(f"{old['members'][n]['home']}.{n}" for n in lost)
    if lost:
        some = ", ".join(lost[:6]) + (" and more" if len(lost) > 6 else "")
        code = (f"from {module} import {name}\n\n"
                f"print('missing:', [n for n in {lost!r} if not hasattr({name}, n)])\n")
        yield _Script(
            code=code, title=f"{name} no longer has {some}", area=area, fold=f"members:{area}",
            claim=f"Public on the old {name}, absent on the new one: {', '.join(lost[:12])}.",
            confidence=0.4, names=tuple(lost[:1]))
    for member, was in old["members"].items():
        now = new["members"].get(member)
        key = f"{was['home']}.{member}()"
        if key in done or now is None or was["kind"] != "method" or now["kind"] != "method":
            continue
        done.add(key)
        if was.get("dep") or member.startswith("__") and member != "__call__":
            continue
        yield from _signature_scripts(
            module, f"{name}.{member}", was["sig"], now["sig"], not was["bound"])


# --------------------------------------------------------------------------
# Examples: where the scripts get realistic calls from
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Example:
    """Statements that set things up, then one expression a user would write."""

    target: str  # "module:Name" or "module:Name.method"
    body: tuple[ast.stmt, ...]
    expr: ast.expr
    origin: str  # recorded, tests, docs or guess

    @property
    def setup(self) -> str:
        return "\n".join(ast.unparse(s) for s in self.body)


def _bound_names(node: ast.AST) -> set[str]:
    return {
        n.id for n in ast.walk(node)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    } | {a.arg for a in ast.walk(node) if isinstance(a, ast.arg)} | {
        n.name for n in ast.walk(node)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    } | {n.name for n in ast.walk(node) if isinstance(n, ast.ExceptHandler) and n.name}


def _free_names(node: ast.AST) -> set[str]:
    used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Load)}
    inner = _bound_names(node)
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        inner = _bound_names(node.value) if node.value is not None else set()
        if isinstance(node, ast.AugAssign):
            inner = set()
    return used - inner


def _stored(stmt: ast.stmt) -> set[str]:
    """Names a simple statement binds or changes in place."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {stmt.name}
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return {a.asname or a.name.split(".")[0] for a in stmt.names}
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, (ast.AugAssign, ast.AnnAssign)):
        targets = [stmt.target]
    elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        targets = [stmt.value.func]
    else:
        return set()
    names = set()
    for target in targets:
        for t in target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]:
            while isinstance(t, (ast.Attribute, ast.Subscript, ast.Starred)):
                t = t.value
            if isinstance(t, ast.Name):
                names.add(t.id)
    return names


_BUILTINS = set(dir(builtins))
_UNSAFE = {"input", "exit", "quit", "breakpoint"}


class _Slicer:
    """Cuts the statements one expression needs out of a test or a doc page."""

    def __init__(self, module: list[ast.stmt], tops: set[str], offered: dict[str, str],
                 package: str = "", folder: Path | None = None, depth: int = 0) -> None:
        self.module, self.tops, self.offered = module, tops, offered
        self.package, self.folder, self.depth = package, folder, depth

    def helper(self, stmt: ast.stmt, name: str) -> list[ast.stmt] | None:
        """What a name imported from a test helper file stands for."""
        if not isinstance(stmt, ast.ImportFrom) or self.folder is None or self.depth > 2:
            return None
        origin = next((a.name for a in stmt.names if (a.asname or a.name) == name), name)
        if origin != name:
            return None
        parts = (stmt.module or "").split(".") if stmt.module else []
        base = self.folder
        for _ in range(max(0, stmt.level - 1)):
            base = base.parent
        spots = [base] if stmt.level else [base, base.parent, base.parent.parent]
        if not stmt.level and parts and parts[0] in ("tests", "test"):
            parts = parts[1:]
            spots += [p for p in (base, *base.parents) if p.name in ("tests", "test")][:1]
        for spot in spots:
            for path in (spot.joinpath(*parts).with_suffix(".py") if parts else spot,
                         spot.joinpath(*parts) / "__init__.py"):
                tree = _parse(path) if path.is_file() else None
                if tree is None:
                    continue
                inner = _Slicer(tree.body, self.tops, {}, self.package, path.parent, self.depth + 1)
                return inner.cut(ast.Name(name, ast.Load()), [], own=False)
        return None

    def absolute(self, stmt: ast.stmt) -> ast.stmt | None:
        """An import a user could write too, else None (helpers, pytest)."""
        if isinstance(stmt, ast.Import):
            ok = all(self.usable(a.name) for a in stmt.names)
            return stmt if ok else None
        if isinstance(stmt, ast.ImportFrom):
            name = stmt.module or ""
            if stmt.level:
                parts = self.package.split(".") if self.package else []
                parts = parts[: len(parts) - stmt.level + 1]
                name = ".".join([*parts, *([stmt.module] if stmt.module else [])])
            if not name or not self.usable(name) or any(a.name == "*" for a in stmt.names):
                return None
            return ast.ImportFrom(name, stmt.names, 0)
        return stmt

    def usable(self, module: str) -> bool:
        top = module.split(".")[0]
        if top in self.tops:
            return not re.search(r"(^|\.)(tests?|testsuite|test_\w+)(\.|$)", module)
        return top in sys.stdlib_module_names and top not in {"unittest", "test"}

    def cut(
        self, expr: ast.expr, before: list[ast.stmt], *, own: bool = True
    ) -> list[ast.stmt] | None:
        needed = _free_names(expr) - _BUILTINS
        if needed & _UNSAFE:
            return None
        chosen: list[ast.stmt] = []
        borrowed: list[ast.stmt] = []
        for place in (before, self.module):
            for stmt in reversed(place):
                touched = _stored(stmt) & needed
                if not touched:
                    continue
                if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    usable = self.absolute(stmt)
                    if usable is None and isinstance(stmt, ast.ImportFrom):
                        for name in touched:
                            part = self.helper(stmt, name)
                            if part is None:
                                return None
                            borrowed += part
                        needed -= touched
                        continue
                    names = [a for a in stmt.names
                             if (a.asname or a.name.split(".")[0]) in needed]
                    trimmed = ast.Import(names) if isinstance(stmt, ast.Import) else (
                        ast.ImportFrom(stmt.module, names, stmt.level))
                    usable = self.absolute(trimmed)
                    if usable is None:
                        return None
                    chosen.append(usable)
                    needed -= touched
                    continue
                chosen.append(stmt)
                needed |= _free_names(stmt) - _BUILTINS
                if len(chosen) > 25:
                    return None
                if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.FunctionDef, ast.ClassDef)):
                    plain = {t.id for t in ast.walk(stmt) if isinstance(t, ast.Name)
                             and isinstance(t.ctx, ast.Store)} | (
                        {stmt.name} if isinstance(stmt, (ast.FunctionDef, ast.ClassDef)) else set())
                    if not isinstance(stmt, (ast.FunctionDef, ast.ClassDef)):
                        needed -= plain - _free_names(stmt)
                    else:
                        needed.discard(stmt.name)
        for name in sorted(needed):
            if name in self.offered:
                chosen.append(ast.ImportFrom(self.offered[name], [ast.alias(name)], 0))
            elif name in self.tops:
                chosen.append(ast.Import([ast.alias(name)]))
            else:
                return None
        chosen.reverse()
        chosen = list({ast.unparse(s): s for s in [*borrowed, *chosen]}.values()) if (
            borrowed) else chosen
        loads = [s for s in chosen if isinstance(s, (ast.Import, ast.ImportFrom))]
        rest = [s for s in chosen if not isinstance(s, (ast.Import, ast.ImportFrom))]
        if own and not any(self.ours(s) for s in loads):
            return None
        return [*loads, *rest]

    def ours(self, stmt: ast.stmt) -> bool:
        names = [stmt.module or ""] if isinstance(stmt, ast.ImportFrom) else [
            a.name for a in getattr(stmt, "names", ())]
        return any(n.split(".")[0] in self.tops for n in names)


def _expressions(body: list[ast.stmt]) -> Iterator[tuple[ast.expr, list[ast.stmt]]]:
    """Expressions worth replaying in a run of statements, with what is
    before each: call statements, both sides of assertions, assigned calls."""
    for index, stmt in enumerate(body):
        before = body[:index]
        if isinstance(stmt, ast.Assert):
            test = stmt.test
            if isinstance(test, ast.Compare):
                yield test.left, before
            else:
                yield test, before
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if isinstance(call.func, ast.Attribute) and call.func.attr.startswith("assert"):
                for arg in call.args[:2]:
                    if any(isinstance(n, ast.Call) for n in ast.walk(arg)):
                        yield arg, before
            else:
                yield call, before
        elif isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            yield stmt.value, before
        elif isinstance(stmt, (ast.With, ast.For)) and "raises" not in ast.unparse(
                stmt.items[0].context_expr if isinstance(stmt, ast.With) else stmt.iter):
            if isinstance(stmt, ast.With) and not stmt.items[0].optional_vars:
                for expr, inner in _expressions(stmt.body):
                    yield expr, [*before, *inner]


class _Rename(ast.NodeTransformer):
    """``self.name`` -> a plain variable."""

    def __init__(self, names: dict[str, str]) -> None:
        self.names = names

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if isinstance(node.value, ast.Name) and node.value.id == "self" and node.attr in self.names:
            return ast.copy_location(ast.Name(self.names[node.attr], node.ctx), node)
        return self.generic_visit(node)


def _test_bodies(tree: ast.Module) -> Iterator[list[ast.stmt]]:
    """The statements of every test. What a test class keeps on ``self``
    (class attributes, small helper methods, ``setUp``) becomes variables in
    front of them."""
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    taken = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | set(classes)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
            yield node.body
        if not isinstance(node, ast.ClassDef):
            continue
        members = list(node.body)
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id in classes:
                members = [*classes[base.id].body, *members]
        if not any(isinstance(m, ast.FunctionDef) and m.name.startswith("test") for m in members):
            continue
        shared: list[ast.stmt] = []
        prepared: list[ast.stmt] = []
        for member in members:
            if isinstance(member, ast.Assign):
                shared.append(member)
            elif isinstance(member, ast.FunctionDef) and member.name in ("setUp", "setup_method"):
                prepared = member.body
            elif isinstance(member, ast.FunctionDef) and not member.decorator_list and (
                    len(member.body) < 6 and not member.name.startswith("test")
                    and member.args.args and member.args.args[0].arg == "self"):
                shared.append(member)
        names = {n for m in shared for n in _stored(m)} | {
            t.attr for m in prepared for t in ast.walk(m) if isinstance(t, ast.Attribute)
            and isinstance(t.ctx, ast.Store) and isinstance(t.value, ast.Name)
            and t.value.id == "self"}
        rename = _Rename({n: f"{n}_" if n in taken else n for n in names})
        front: list[ast.stmt] = []
        for number, stmt in enumerate(copy.deepcopy([*shared, *prepared])):
            if isinstance(stmt, ast.FunctionDef) and number < len(shared):
                del stmt.args.args[:1]
                stmt.name = rename.names[stmt.name]
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name) and t.id in rename.names:
                        t.id = rename.names[t.id]
            front.append(rename.visit(stmt))
        for member in members:
            if isinstance(member, ast.FunctionDef) and member.name.startswith("test"):
                yield [*front, *(rename.visit(m) for m in copy.deepcopy(member.body))]


def _target(expr: ast.expr, body: list[ast.stmt], tops: set[str], modules: set[str]) -> str:
    """Name of the package's callable the example is about, ``module:Name``."""

    def spelled(dotted: str) -> str:
        parts = dotted.replace(":", ".").split(".")
        size = next((n for n in range(len(parts), 0, -1) if ".".join(parts[:n]) in modules), 1)
        return ".".join(parts[:size]) + ":" + ".".join(parts[size:])

    origins: dict[str, str] = {}
    for stmt in body:
        if isinstance(stmt, ast.ImportFrom) and (stmt.module or "").split(".")[0] in tops:
            origins.update({a.asname or a.name: f"{stmt.module}:{a.name}" for a in stmt.names})
        elif isinstance(stmt, ast.Import):
            origins.update({a.asname or a.name.split(".")[0]:
                            a.name if a.asname else a.name.split(".")[0] for a in stmt.names
                            if a.name.split(".")[0] in tops})
    for tree in (expr, *reversed(body)):
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                parts, func = [], node.func
                while isinstance(func, ast.Attribute):
                    parts.append(func.attr)
                    func = func.value
                if isinstance(func, ast.Name) and func.id in origins:
                    return spelled(".".join([origins[func.id], *reversed(parts)]))
    return spelled(next(iter(origins.values()))) if origins else ""


def _doc_blocks(text: str) -> Iterator[list[ast.stmt]]:
    """Python code in a README, a doc page or a docstring."""
    pieces: list[str] = re.findall(r"```(?:python|py|pycon)[^\n]*\n(.*?)```", text, re.S)
    pieces += [
        textwrap.dedent(m) for m in re.findall(
            r"(?:::|code-block:: *python3?|sourcecode:: *python|testcode::)[^\n]*\n"
            r"(?:[ \t]+:[^\n]*\n)*\n((?:[ \t]+[^\n]*\n|\n)+)", text + "\n\n")
    ]
    if ">>>" in text:
        pieces += [p for p in re.split(r"\n\s*\n(?!\s*>>>)", text) if ">>>" in p]
    for piece in pieces:
        if ">>>" in piece:
            lines = [re.sub(r"^\s*(>>>|\.\.\.) ?", "", x) for x in piece.splitlines()
                     if re.match(r"\s*(>>>|\.\.\.)", x)]
            piece = "\n".join(lines)
        try:
            yield ast.parse(textwrap.dedent(piece)).body
        except (SyntaxError, ValueError, RecursionError):
            continue


def _read(path: Path, limit: int = 1_500_000) -> str:
    try:
        seen = path.stat()
        if not stat.S_ISREG(seen.st_mode) or seen.st_size > limit:
            return ""
        return path.read_text("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def _below(base: Path, *parts: str) -> Path | None:
    """``base/parts`` when it really lies there. Test names come out of the
    sandbox, so an absolute one, ``..`` or a link must not lead elsewhere."""
    try:
        path = base.joinpath(*parts)
        return path if path.resolve().is_relative_to(base.resolve()) else None
    except (OSError, ValueError, RuntimeError):
        return None


@functools.lru_cache(maxsize=2000)
def _parse(path: Path) -> ast.Module | None:
    """Shared tree: callers copy before they change it."""
    try:
        return ast.parse(_read(path))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


_TEST_FILE = re.compile(r"^(test_?\w*|\w+_tests?)\.py$")


def _test_files(source: Path) -> list[Path]:
    """Relative paths of the test files a version ships."""
    return sorted(
        p.relative_to(source) for p in source.rglob("*.py")
        if _TEST_FILE.match(p.name) and p.name != "test.py" and p.is_file()
        and not {"node_modules", ".git", "vendor", "_vendor"} & set(p.relative_to(source).parts)
    )


def _doc_files(source: Path) -> list[Path]:
    return sorted(
        p for p in source.rglob("*") if p.suffix.lower() in (".rst", ".md", ".txt")
        and p.is_file() and not re.search(r"change|news|history|licen|whats", p.name, re.I)
    )[:400]


def _changed_stems(pair: Pair) -> set[str]:
    """Module names (no underscores) of the code files that changed."""
    stems = {Path(c).stem.strip("_").lower() for c in pair.changed
             if Path(c).suffix in (".py", ".pyx", ".c", ".rs", ".pyi", ".h", ".cpp")
             and "test" not in c.lower()}
    stems |= {Path(c).parent.name.strip("_").lower() for c in pair.changed
              if Path(c).stem == "__init__" and "test" not in c.lower()}
    return stems - {""}


def _nearness(pair: Pair) -> Callable[[str], int]:
    """How close a module or test file is to the code that changed (0 best)."""
    stems = _changed_stems(pair)

    def near(name: str) -> int:
        parts = {p.strip("_").lower() for p in re.split(r"[./:]", name)}
        parts |= {re.sub(r"^test_?|_?tests?$", "", p) for p in parts}
        if parts & stems:
            return 0
        return 1 if any(len(s) > 3 and any(s in p for p in parts) for s in stems) else 2

    return near


def _private(example: _Example, tops: set[str]) -> bool:
    """Whether the example uses something no user is meant to touch."""
    used = [n.attr for n in ast.walk(example.expr) if isinstance(n, ast.Attribute)]
    for stmt in example.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            names = [f"{getattr(stmt, 'module', None) or ''}.{a.name}".strip(".")
                     for a in stmt.names]
            used += [p for n in names if n.split(".")[0] in tops for p in n.split(".")]
    return any(n.startswith("_") and not n.endswith("__") for n in used)


def _written_examples(
    pair: Pair, offered: dict[str, str], modules: set[str]
) -> list[_Example]:
    """Examples cut out of the old tests, docs and docstrings."""
    tops, source = set(pair.modules), pair.old.source
    near = _nearness(pair)
    found: list[_Example] = []

    def take(body: list[ast.stmt], slicer: _Slicer, origin: str) -> None:
        for expr, before in _expressions(body):
            cut = slicer.cut(expr, before)
            if cut is None:
                continue
            example = _Example(_target(expr, cut, tops, modules), tuple(cut), expr, origin)
            if example.target and not _private(example, tops) and len(example.setup) < 2500:
                found.append(example)

    for name in sorted(_test_files(source), key=lambda p: (near(str(p)), str(p))):
        tree = _parse(source / name)
        if tree is None:
            continue
        parts = list(name.parts[:-1])
        while parts and parts[0] not in tops:
            parts.pop(0)
        slicer = _Slicer(tree.body, tops, {}, ".".join(parts), (source / name).parent)
        for body in _test_bodies(tree):
            take(body, slicer, "tests")
    for path in _doc_files(source):
        for body in _doc_blocks(_read(path)):
            take(body, _Slicer(body, tops, offered), "docs")
    return found


def _recorded_examples(rows: Iterable[dict]) -> list[_Example]:
    found = []
    for row in rows:
        try:
            body = [ast.ImportFrom(m, [ast.alias(n)], 0) for m, n in
                    (x.split(":", 1) for x in sorted(row["need"]))]
            if len({s.names[0].name for s in body}) != len(body):
                continue  # two modules offer the same name
            body += [ast.parse(line).body[0] for line in row["lines"]]
            expr = ast.parse(row["expr"], mode="eval").body
        except (SyntaxError, ValueError, KeyError, TypeError, RecursionError):
            continue
        found.append(_Example(row["path"], tuple(body), expr, "recorded"))
    return found


# --------------------------------------------------------------------------
# Variations of an example
# --------------------------------------------------------------------------


def _code(body: Iterable[ast.stmt], tail: str) -> str:
    """A script: imports, blank line, statements, tail."""
    loads, rest = [], []
    for stmt in body:
        (loads if isinstance(stmt, (ast.Import, ast.ImportFrom)) else rest).append(
            ast.unparse(ast.fix_missing_locations(stmt)))
    lines = tail.split("\n")
    loads += [x for x in lines if x.startswith("import ")]
    tail = "\n".join(x for x in lines if not x.startswith("import ")).strip("\n")
    gap = "\n" if tail.startswith(("class ", "def ")) else ""
    text = "\n".join([*dict.fromkeys(loads), "", *rest, gap + tail, ""])
    return re.sub(r"\n{4,}", "\n\n\n", text)


_CLASS_CHECKS: tuple[tuple[str, str, float], ...] = (
    # (title, script tail, confidence); {make} builds the object, {name} is
    # the class, {args} the arguments
    ("copy.copy() of a {name}", "import copy\n\nobj = {make}\nprint(type(copy.copy(obj)).__name__)", 0.6),
    ("copy.deepcopy() of a {name}", "import copy\n\nobj = {make}\nprint(type(copy.deepcopy(obj)).__name__)", 0.6),
    ("pickling a {name}",
     "import pickle\n\nobj = {make}\nprint(type(pickle.loads(pickle.dumps(obj))).__name__)", 0.6),
    ("a weak reference to a {name}", "import weakref\n\nobj = {make}\nprint(weakref.ref(obj)() is obj)", 0.55),
    ("hash() of a {name}", "obj = {make}\nprint(hash(obj) == hash(obj))", 0.5),
    ("comparing two equal {name} objects", "print({make} == {make})", 0.5),
    ("the truth value of a {name}", "print(bool({make}))", 0.5),
    ("len() of a {name}", "print(len({make}))", 0.45),
    ("looping over a {name}", "print(sum(1 for _ in {make}))", 0.45),
    ("using a {name} in a with statement", "with {make} as obj:\n    print('entered')", 0.5),
    ("setting an attribute on a {name}", "obj = {make}\nobj.note = 1\nprint(obj.note)", 0.4),
    ("creating a subclass of {name} that adds nothing",
     "class Child({name}):\n    pass\n\n\nprint(type(Child({args})).__name__)", 0.55),
    ("a subclass of {name} with its own __init__ arguments",
     "class Child({name}):\n    def __init__(self, label):\n        super().__init__({args})\n"
     "        self.label = label\n\n\nprint(Child('mine').label)", 0.55),
    ("a subclass of {name} with an extra keyword argument",
     "class Child({name}):\n    def __init__(self, *args, label, **kwargs):\n"
     "        super().__init__(*args, **kwargs)\n        self.label = label\n\n\n"
     "print(Child({args_comma}label='mine').label)", 0.5),
    ("copy.copy() of a subclass of {name}: attributes the subclass added",
     "import copy\n\n\nclass Child({name}):\n    pass\n\n\nobj = Child({args})\nobj.notes = []\n"
     "twin = copy.copy(obj)\nprint('same attribute object:', twin.notes is obj.notes)", 0.55),
    ("copy.deepcopy() of a subclass of {name}: attributes the subclass added",
     "import copy\n\n\nclass Child({name}):\n    pass\n\n\nobj = Child({args})\nobj.notes = [1]\n"
     "twin = copy.deepcopy(obj)\nprint(twin.notes, twin.notes is obj.notes)", 0.55),
    ("pickling a subclass of {name}: attributes the subclass added",
     "import pickle\n\n\nclass Child({name}):\n    pass\n\n\nobj = Child({args})\nobj.notes = [1]\n"
     "print(pickle.loads(pickle.dumps(obj)).notes)", 0.55),
)

_WRAPPED: tuple[tuple[str, str], ...] = (
    # Callables people hand to decorators and wrappers.
    ("a plain function", "def target(value, other=1):\n    return value + other"),
    ("a functools.partial", "import functools\n\n\ndef add(other, value):\n    return value + other\n\n\n"
     "target = functools.partial(add, 1)"),
    ("an object with __call__", "class Adder:\n    def __call__(self, value):\n        return value + 1\n\n\n"
     "target = Adder()"),
    ("a bound method", "class Adder:\n    def add(self, value):\n        return value + 1\n\n\n"
     "target = Adder().add"),
    ("a built-in", "target = abs"),
)
_WRAPPER_CHECKS: tuple[tuple[str, str, float], ...] = (
    ("calling the result", "print(wrapped(3), wrapped(3))", 0.55),
    ("copying the result", "import copy\n\nprint(copy.copy(wrapped)(3))", 0.5),
    ("deep-copying the result", "import copy\n\nprint(copy.deepcopy(wrapped)(3))", 0.5),
    ("a weak reference to the result", "import weakref\n\nprint(weakref.ref(wrapped)() is wrapped)", 0.45),
    ("the signature of the result", "import inspect\n\nprint(inspect.signature(wrapped))", 0.4),
    ("functools.wraps() on the result",
     "import functools\n\nprint(functools.wraps(wrapped)(lambda *a: wrapped(*a))(3))", 0.4),
    ("using the result as a method",
     "\n\nclass Holder:\n    method = wrapped\n\n\nprint(callable(Holder().method))", 0.4),
)


def _class_scripts(example: _Example, name: str) -> Iterator[_Script]:
    """What Python lets one do with any object, for an object made by the
    author's own example."""
    call = example.expr
    if not isinstance(call, ast.Call) or not isinstance(call.func, (ast.Name, ast.Attribute)):
        return
    make, spelled = ast.unparse(call), ast.unparse(call.func)
    args = make[len(spelled) + 1 : -1]
    if any(isinstance(a, ast.Starred) for a in call.args):
        return
    for title, tail, confidence in _CLASS_CHECKS:
        body = tail.format(make=make, name=spelled, args=args, args_comma=args + ", " if args else "")
        yield _Script(
            code=_code(example.body, body),
            title=title.format(name=name), area=example.target.replace(":", "."),
            fold=f"class:{title}", confidence=confidence,
        )


def _wrapper_scripts(example: _Example, name: str) -> Iterator[_Script]:
    make = ast.unparse(example.expr)
    for what, target in _WRAPPED:
        for title, tail, confidence in _WRAPPER_CHECKS:
            yield _Script(
                code=_code(example.body, f"\n{target}\n\n\nwrapped = {make}(target)\n{tail}"),
                title=f"{name} around {what}: {title}", area=example.target.replace(":", "."),
                fold=f"wrapper:{title}", confidence=confidence,
            )


class _Tree:
    """An example as one module, cheap to change in one place at a time."""

    def __init__(self, example: _Example) -> None:
        self.example = example
        self.root = ast.Module([*example.body, ast.Expr(example.expr)], [])
        self.nodes: list[ast.AST] = [self.root]
        self.above: list[tuple[int, str, int]] = [(-1, "", -1)]
        at = 0
        while at < len(self.nodes):
            for name, value in ast.iter_fields(self.nodes[at]):
                for spot, item in enumerate(value) if isinstance(value, list) else ((-1, value),):
                    if isinstance(item, ast.AST):
                        self.nodes.append(item)
                        self.above.append((at, name, spot))
            at += 1

    def index(self, node: ast.AST) -> int:
        return next(i for i, n in enumerate(self.nodes) if n is node)

    def changed(self, index: int, make: Callable[[ast.AST], ast.AST | None]) -> _Example | None:
        """The example with one node replaced. Only the nodes above it are
        copied; ``make`` gets a copy it may change (its own fields and lists)."""
        made = make(_clone(self.nodes[index]))
        while made is not None and index:
            index, name, spot = self.above[index]
            parent = _clone(self.nodes[index])
            if spot < 0:
                setattr(parent, name, made)
            else:
                getattr(parent, name)[spot] = made
            made = parent
        if made is None or not isinstance(made, ast.Module) or not isinstance(
                made.body[-1], ast.Expr):
            return None
        return replace(self.example, body=tuple(made.body[:-1]), expr=made.body[-1].value)


def _clone(node: ast.AST) -> ast.AST:
    twin = copy.copy(node)
    for name, value in ast.iter_fields(node):
        if isinstance(value, list):
            setattr(twin, name, list(value))
    return twin


def _strings(value: str, others: list[str], rng: random.Random) -> list[str]:
    """Strings close to ``value``: what a typo, a trailing newline or another
    valid input looks like."""
    out = [value + "\n", " " + value, value + " ", ""]
    if value:
        spots = rng.sample(range(len(value)), min(4, len(value)))
        out += [value[:i] + value[i + 1:] for i in spots]
        out += [value[:i] + value[i] + value[i:] for i in spots[:2]]
    tokens = re.findall(r"\w+|\s+|[^\w\s]", value)
    if len(tokens) > 1:
        i, j = rng.randrange(len(tokens)), rng.randrange(len(tokens))
        out += ["".join(tokens[:i] + tokens[i + 1:]), "".join(tokens[:i] + tokens[j:j + 1] + tokens[i:])]
        swapped = tokens[:]
        swapped[i], swapped[j] = swapped[j], swapped[i]
        out.append("".join(swapped))
    for other in rng.sample(others, min(4, len(others))):
        spot = rng.randint(0, len(value))
        out += [value[:spot] + other + value[spot:], other]
    return [s for s in dict.fromkeys(out) if s != value and len(s) < 400]


def _edits(
    example: _Example, pools: dict[str, list], params: dict[str, list[str]], rng: random.Random,
) -> Iterator[tuple[str, str, float, _Example]]:
    """(kind, what a user did differently, confidence, varied example)"""
    module = _Tree(example)
    nodes = module.nodes
    skip: set[int] = set()
    lists: set[str] = set()
    helpers: dict[str, ast.ClassDef] = {}
    for node in nodes:
        if isinstance(node, (ast.JoinedStr, ast.Import, ast.ImportFrom)):
            skip.update(id(n) for n in ast.walk(node))
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skip.add(id(node.value))
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)):
            lists.update(t.id for t in node.targets if isinstance(t, ast.Name))
        if isinstance(node, ast.ClassDef):
            helpers[node.name] = node

    def pack(twin: _Example | None, kind: str, said: str, weight: float):
        if twin is not None:
            yield kind, said, weight, twin

    def wrap(name: str) -> Callable[[ast.AST], ast.AST]:
        return lambda n: ast.Call(ast.Name(name, ast.Load()), [n], [])

    for index, node in enumerate(nodes):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Call):
            callee = ast.unparse(node.func)
            for arg in node.args + [k.value for k in node.keywords]:
                listy = isinstance(arg, (ast.List, ast.Tuple)) and arg.elts or (
                    isinstance(arg, ast.Name) and arg.id in lists)
                if listy and callee not in _BUILTINS:
                    where = module.index(arg)
                    yield from pack(module.changed(where, wrap("iter")), "iterator",
                                    f"{callee}() given an iterator instead of a list", 0.55)
            for arg in node.args:
                # What a value read from a file looks like, for arguments
                # that are computed and so not varied below.
                if isinstance(arg, (ast.Name, ast.Call)) and callee not in _BUILTINS:
                    where = module.index(arg)
                    for end in ("\n", b"\n"):
                        yield from pack(module.changed(where, lambda n, end=end: ast.BinOp(
                            n, ast.Add(), ast.Constant(end))), "newline",
                            f"{callee}() given a value that ends in a newline", 0.45)
            names = params.get(callee.split(".")[-1])
            if names and node.args and len(node.args) <= len(names) and not any(
                    isinstance(a, ast.Starred) for a in node.args):
                def by_name(n, names=names):
                    n.keywords = [ast.keyword(k, a) for k, a in zip(names, n.args, strict=False)
                                  ] + n.keywords
                    n.args = []
                    return n
                yield from pack(module.changed(index, by_name), "keyword",
                                f"{callee}() called with keyword arguments", 0.5)
            yield from _through_class(node, index, module, nodes, helpers, pack)
            if len(node.keywords) > 1:
                spot = rng.randrange(len(node.keywords))
                def shorter(n, spot=spot):
                    del n.keywords[spot]
                    return n
                yield from pack(module.changed(index, shorter), "argument",
                                f"{callee}() without {node.keywords[spot].arg}", 0.35)
        elif isinstance(node, ast.ClassDef) and len(node.body) > 1:
            methods = [i for i, m in enumerate(node.body) if isinstance(m, ast.FunctionDef)
                       and not m.name.startswith("__")]
            for spot in methods[:8] if len(methods) > 1 else ():
                def without(n, spot=spot):
                    del n.body[spot]
                    return n
                yield from pack(module.changed(index, without), "callback",
                                f"a {node.name} class that does not define "
                                f"{node.body[spot].name}()", 0.5)
        elif isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                options: list = [not value]
            elif isinstance(value, int):
                options = [v for v in (0, 1, -1, value + 1, value * 2) if v != value]
            elif isinstance(value, str) and len(value) < 300:
                options = _strings(value, pools["str"], rng)
            elif isinstance(value, bytes) and len(value) < 300:
                text = value.decode("latin-1")
                options = [s.encode("latin-1", "replace") for s in _strings(text, pools["bytes"], rng)]
            else:
                continue
            kind = type(value).__name__
            # Above 2**53 a float is another number, and far above it there is none.
            if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2**53:
                yield from pack(module.changed(index, lambda n: ast.Constant(float(value))),
                                "type", f"{float(value)} instead of {value}", 0.45)
            if isinstance(value, str) and re.search(r"^[\w./-]*[./][\w./-]+$", value):
                yield from pack(module.changed(index, lambda n: ast.Call(ast.Attribute(
                    ast.Call(ast.Name("__import__", ast.Load()), [ast.Constant("pathlib")], []),
                    "Path", ast.Load()), [ast.Constant(value)], [])),
                    "type", "a pathlib.Path instead of a string", 0.45)
            for option in options:
                yield from pack(module.changed(index, lambda n, o=option: ast.Constant(o)),
                                f"input-{kind}", "a slightly different input", 0.35)
        elif isinstance(node, (ast.List, ast.Dict)) and not isinstance(
                getattr(node, "ctx", None), ast.Store):
            size = len(node.elts if isinstance(node, ast.List) else node.keys)
            for spot in {0, size - 1} if size > 1 else ():
                def drop(n, spot=spot):
                    if isinstance(n, ast.List):
                        del n.elts[spot]
                    else:
                        del n.keys[spot], n.values[spot]
                    return n
                yield from pack(module.changed(index, drop), "input-item",
                                "a slightly different input", 0.35)


def _through_class(node, index, module, nodes, helpers, pack):
    """``obj.method(1)`` -> ``Class.method(obj, 1)`` and ``Class.method(self=obj, 1)``
    for the example's own classes, whose methods the package decorates."""
    func = node.func
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        return
    maker = next((n.value for n in nodes if isinstance(n, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == func.value.id for t in n.targets)
                  and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                  and n.value.func.id in helpers), None)
    if maker is None:
        return
    method = next((m for m in helpers[maker.func.id].body if isinstance(m, ast.FunctionDef)
                   and m.name == func.attr and m.decorator_list), None)
    if method is None or not method.args.args:
        return
    names = [a.arg for a in method.args.args]
    holder = maker.func.id

    def direct(n):
        n.args = [n.func.value, *n.args]
        n.func = ast.Attribute(ast.Name(holder, ast.Load()), n.func.attr, ast.Load())
        return n

    def named(n):
        values = [n.func.value, *n.args]
        if len(values) > len(names):
            return None
        n.keywords = [ast.keyword(k, v) for k, v in zip(names, values, strict=False)] + n.keywords
        n.args = []
        n.func = ast.Attribute(ast.Name(holder, ast.Load()), n.func.attr, ast.Load())
        return n

    yield from pack(module.changed(index, direct), "through-class",
                    f"the decorated {func.attr}() called through its class", 0.5)
    yield from pack(module.changed(index, named), "through-class-keyword",
                    f"the decorated {func.attr}() called through its class, self by keyword", 0.5)


# --------------------------------------------------------------------------
# From examples to probes
# --------------------------------------------------------------------------


def _show(example: _Example, listed: bool = False) -> str:
    text = ast.unparse(example.expr)
    if listed:
        return _code(example.body, f"print(list({text}))")
    return _code(example.body, f"print(repr({text}))")


def _pick(examples: list[_Example], near: Callable[[str], int], rng: random.Random) -> list[_Example]:
    """A spread of examples: several for targets close to the change, a few
    for the others, the shortest and some random ones of each."""
    by_target: dict[str, dict[str, _Example]] = defaultdict(dict)
    for example in examples:
        func = getattr(example.expr, "func", None)
        called = getattr(func, "attr", getattr(func, "id", ""))
        by_target[f"{example.target}|{called}"].setdefault(_show(example), example)
    chosen: list[tuple[int, int, int, _Example]] = []
    for target, texts in by_target.items():
        distance = near(target.partition("|")[0])
        keep = (12, 6, 2)[distance]
        ordered = sorted(texts, key=len)
        some = ordered[: keep // 2]
        rest = ordered[keep // 2 :]
        some += rng.sample(rest, min(len(rest), keep - len(some)))
        chosen += [(rank, distance, i, texts[t]) for i, (rank, t) in enumerate(enumerate(some))]
    chosen.sort(key=lambda c: (c[0] // 4 + c[1] * 2, c[1], c[0], c[3].target))
    return [c[3] for c in chosen]


def _data_texts(pair: Pair) -> list[str]:
    """Small text files the author ships as test data."""
    found = []
    folders = {pair.old.source / f.parts[0] for f in _test_files(pair.old.source) if len(f.parts) > 1}
    for folder in sorted(f for f in folders if re.match(r"tests?$", f.name, re.I)):
        for path in sorted(folder.rglob("*")):
            if (path.suffix in (".py", ".pyc", ".pyi", ".sh", ".cfg") or not path.is_file()
                    or not 0 < path.stat().st_size < 1500):
                continue
            text = path.read_bytes()
            if b"\0" not in text:
                found.append(text.decode("utf-8", "replace"))
    found = sorted(set(found), key=len)
    return random.Random(3).sample(found, 60) if len(found) > 60 else found


def _guesses(offered: dict[str, tuple[str, str]], old: dict[str, dict],
             examples: list[_Example]) -> list[_Example]:
    """Simple constructor calls for classes no example builds."""
    built = {e.target for e in examples if isinstance(e.expr, ast.Call)}
    makers: dict[str, list[_Example]] = defaultdict(list)
    for e in sorted(examples, key=lambda e: len(_show(e))):
        if isinstance(e.expr, ast.Call) and "." not in e.target.partition(":")[2]:
            makers[e.target.partition(":")[0]].append(e)
    found = []
    for module, name in offered.values():
        item = old[module]["names"][name]
        target = f"{module}:{name}"
        if item["kind"] != "class" or target in built or "members" not in item or item["abstract"]:
            continue
        load = ast.ImportFrom(module, [ast.alias(name)], 0)
        need = [r for r in item["sig"] or () if r[2] is None and r[1] in (_POSITIONAL, _EITHER)]
        if item["sig"] is not None and len(need) > 1:
            continue
        found.append(_Example(target, (load,), ast.Call(ast.Name(name, ast.Load()), [], []), "guess"))
        for text in ("'a'", "1", "[]", "{}", "b'a'"):
            found.append(_Example(
                target, (load,), ast.parse(f"{name}({text})", mode="eval").body, "guess"))
        for other in makers[module][:6]:
            found.append(_Example(
                target, (load, *(s for s in other.body if ast.unparse(s) != ast.unparse(load))),
                ast.Call(ast.Name(name, ast.Load()), [other.expr], []), "guess"))
    return found


@dataclass(frozen=True)
class _Hit:
    script: _Script
    example: _Example | None  # None when the script is a fixed template
    kind: str
    difference: str
    old: _Run
    new: _Run


def _hits(
    lab: _Lab, scripts: list[tuple[_Script, _Example | None, str]], preload: Iterable[str],
) -> list[_Hit]:
    runs = lab.both([s[0].code for s in scripts], preload, old_first=True)
    found = []
    for (script, example, kind), (old, new) in zip(scripts, runs, strict=True):
        what = _difference(old, new)
        if what is not None and old is not None and new is not None:
            found.append(_Hit(script, example, kind, what, old, new))
    return found


def _cause(hit: _Hit) -> str:
    """Scripts with the same key most likely fail for the same reason."""
    module = hit.script.area.rsplit(".", 1)[0] if hit.example is None else (
        hit.example.target.partition(":")[0])
    if hit.difference == "value":
        old, new = hit.old.stdout.strip(), hit.new.stdout.strip()
        step = f"{old}>{new}" if len(old) < 6 and len(new) < 6 else "other"
        return f"{module}|value|{hit.kind if hit.example is None else ''}|{step}"
    if hit.difference in ("hangs", "crashes"):
        return f"{module}|{hit.difference}"
    return hit.difference


def _shrink(lab: _Lab, hits: list[_Hit], preload: Iterable[str]) -> list[_Hit]:
    """Make each input as small as it gets while the difference stays."""
    current = list(hits)
    active = {i for i, h in enumerate(hits) if h.example is not None}
    for _ in range(4):
        batch: list[tuple[int, _Example, str]] = []
        for i in sorted(active):
            example = current[i].example
            assert example is not None
            listed = "print(list(" in current[i].script.code
            size = len(current[i].script.code)
            smaller = {_show(e, listed): e for e in _reductions(example)}
            texts = sorted((t for t in smaller if len(t) < size), key=len)[:24]
            batch += [(i, smaller[t], t) for t in texts]
        if not batch:
            break
        runs = lab.both([t for _, _, t in batch], preload, old_first=True, budget=3)
        moved = set()
        for (i, example, text), (old, new) in zip(batch, runs, strict=True):
            hit = current[i]
            if i in moved or _difference(old, new) != hits[i].difference or old is None or new is None:
                continue
            trial = replace(hit, script=replace(hit.script, code=text), example=example, old=old, new=new)
            if _cause(trial) == _cause(hits[i]):
                current[i] = trial
                moved.add(i)
        active = moved
        if not active:
            break
    return current


def _reductions(example: _Example) -> Iterator[_Example]:
    """The example with one thing taken away."""
    for i, stmt in enumerate(example.body):
        if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
            yield replace(example, body=example.body[:i] + example.body[i + 1:])
    module = _Tree(example)

    def pack(twin: _Example | None) -> Iterator[_Example]:
        if twin is None:
            return
        body, expr = list(twin.body), twin.expr
        used = {n.id for part in (*body, expr) for n in ast.walk(part)
                if isinstance(n, ast.Name)}
        body = [s for s in body if not isinstance(s, (ast.Import, ast.ImportFrom))
                or _stored(s) & used]
        yield replace(example, body=tuple(body), expr=expr)

    for index, node in enumerate(module.nodes):
        lists = [name for name, value in ast.iter_fields(node)
                 if isinstance(value, list) and name in ("elts", "keywords", "args", "body")
                 and not isinstance(node, ast.Module)]
        for name in lists:
            for spot in range(min(len(getattr(node, name)), 12)):
                def drop(n, name=name, spot=spot):
                    part = getattr(n, name)
                    del part[spot]
                    if name == "body" and not part:
                        part.append(ast.Pass())
                    return n
                yield from pack(module.changed(index, drop))
        if isinstance(node, ast.Dict):
            for spot in range(min(len(node.keys), 12)):
                def lose(n, spot=spot):
                    del n.keys[spot], n.values[spot]
                    return n
                yield from pack(module.changed(index, lose))
        if isinstance(node, ast.BinOp):
            yield from pack(module.changed(index, lambda n: n.left))
            yield from pack(module.changed(index, lambda n: n.right))
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)) and node.value:
            value, size = node.value, len(node.value)
            step = max(1, size // 16)
            cuts = [value[:i] + value[i + step:] for i in range(0, size, step)]
            if size > 3:
                cuts += [value[: size // 2], value[size // 2 :]]
            for cut in cuts:
                yield from pack(module.changed(index, lambda n, c=cut: ast.Constant(c)))


_ENDINGS = {"value": "gives a different result", "hangs": "hangs",
            "crashes": "crashes the interpreter"}


def _tidy(hit: _Hit) -> _Script:
    """Title of an example-based hit, from its final, smallest form."""
    if hit.example is None:
        ending = _ENDINGS.get(hit.difference, "fails")
        return replace(hit.script, title=f"{hit.script.title} {ending}")
    text = _short(ast.unparse(hit.example.expr), 90)
    ending = _ENDINGS.get(
        hit.difference, f"raises {hit.new.error.split(':')[0].rsplit('.', 1)[-1]}")
    said = "" if hit.kind.startswith("input") or hit.kind == "plain" else f" ({hit.script.title})"
    return replace(hit.script, title=f"{text} {ending}{said}")


def _example_scripts(
    lab: _Lab, examples: list[_Example], old: dict[str, dict], news: _Announcement,
) -> list[tuple[_Script, list[str]]]:
    """Vary every example, keep what differs, one script per cause; each with
    the other places that showed the same."""
    rng = random.Random(11)
    near = _nearness(lab.pair)
    offered = _by_name(old)
    classes: dict[str, dict] = {}
    params: dict[str, list[str]] = {}
    for module, name in offered.values():
        item = old[module]["names"][name]
        if item["kind"] == "class":
            classes[name] = item
        rows = [r for r in item.get("sig") or () if r[1] == _EITHER]
        if rows and not any(r[1] in (_POSITIONAL, _REST) for r in item["sig"]):
            params.setdefault(name, [r[0] for r in rows])
    examples = examples + _guesses(offered, old, examples)
    chosen = _pick(examples, near, rng)[:800]
    preload = sorted({e.target.partition(":")[0] for e in chosen})

    # 1. The examples as they are; also shows which ones run on their own.
    plain = [(_Script(_show(e), "", e.target.replace(":", "."), "plain", confidence=0.5), e, "plain")
             for e in chosen]
    runs = lab.both([s.code for s, _, _ in plain], preload, old_first=True)
    hits: list[_Hit] = []
    usable: list[tuple[_Example, str]] = []
    for (script, example, kind), (before, after) in zip(plain, runs, strict=True):
        if before is None or not before.ok:
            continue
        what = _difference(before, after)
        if what is not None and after is not None:
            if example.origin != "guess":  # refusing a wild guess is no loss
                hits.append(_Hit(script, example, kind, what, before, after))
        else:
            usable.append((example, before.stdout))

    # 2. One small change each.
    pools: dict[str, list[str]] = {"str": [], "bytes": []}
    for example, _ in usable:
        for node in ast.walk(ast.Module([*example.body, ast.Expr(example.expr)], [])):
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
                if 0 < len(node.value) < 60:
                    value = node.value
                    pools["str" if isinstance(value, str) else "bytes"].append(
                        value if isinstance(value, str) else value.decode("latin-1"))
    pools = {k: sorted(set(v)) for k, v in pools.items()}
    texts = _data_texts(lab.pair)
    fixed: list[tuple[_Script, _Example | None, str]] = []
    varied: list[tuple[_Example, bool, list[tuple[str, str, float, _Example]]]] = []
    built: dict[str, int] = defaultdict(int)
    wrapped: dict[str, int] = defaultdict(int)
    for example, shown in usable:
        call = example.expr
        name = example.target.partition(":")[2]
        spelled = ast.unparse(call.func).split(".")[-1] if isinstance(call, ast.Call) else ""
        if spelled == name and name in classes and built[name] < 2:
            built[name] += 1
            fixed += [(s, None, s.fold) for s in _class_scripts(example, name)]
        elif spelled == name and "function" in shown or "<" in shown and spelled == name:
            if wrapped[name] < 2:
                wrapped[name] += 1
                fixed += [(s, None, s.fold) for s in _wrapper_scripts(example, name)]
        listed = bool(re.match(r"<(generator|map|filter|zip|itertools|dict_|list_iterator|\w*iterator)", shown))
        rows = [] if example.origin == "guess" else list(_edits(example, pools, params, rng))
        rng.shuffle(rows)
        # One of each kind before the second of any.
        nth: dict[str, int] = defaultdict(int)
        turns = []
        for row in rows:
            nth[row[0]] += 1
            turns.append(nth[row[0]])
        rows = [rows[i] for i in sorted(range(len(rows)), key=lambda i: (turns[i], -rows[i][2]))]
        varied.append((example, listed, rows))
    scripts = {s[0].code: s for s in fixed}

    def add(example: _Example, listed: bool, row: tuple[str, str, float, _Example]) -> None:
        kind, said, weight, twin = row
        script = _Script(_show(twin, listed), said, example.target.replace(":", "."), kind,
                         confidence=weight)
        scripts.setdefault(script.code, (script, twin, kind))

    # The author's own data files, for functions that read one text.
    readers: dict[str, int] = defaultdict(int)
    for example, listed, _ in varied:
        holes = [n for n in ast.walk(example.expr) if isinstance(n, ast.Constant)
                 and isinstance(n.value, str)]
        if len(holes) != 1 or readers[example.target] >= 1 or len(readers) > 12:
            continue
        readers[example.target] += 1
        tree = _Tree(example)
        for text in texts:
            twin = tree.changed(tree.index(holes[0]), lambda n, t=text: ast.Constant(t))
            if twin is not None:
                add(example, listed, ("input-file", "a text from the test data", 0.4, twin))
    # Structural variations: they are few and rarely wrong.
    for example, listed, rows in varied:
        for row in [r for r in rows if not r[0].startswith("input")][:8]:
            if len(scripts) < _SCRIPT_LIMIT * 0.7:
                add(example, listed, row)
    depth = 0
    while len(scripts) < _SCRIPT_LIMIT and any(len(r) > depth for _, _, r in varied):
        for example, listed, rows in varied:
            for row in rows[depth : depth + 4]:
                if row[0].startswith("input") and len(scripts) < _SCRIPT_LIMIT:
                    add(example, listed, row)
        depth += 4
    # The time budget may cut the tail off: likely and close ones first.
    order = sorted(scripts.values(), key=lambda s: (
        {"iterator": 0, "through-class": 0, "through-class-keyword": 0, "input-file": 1}.get(
            s[2], 1 if s[1] is None else 2) + near(s[0].area)))
    hits += _hits(lab, order[:_SCRIPT_LIMIT], preload)

    # 3. One per cause, as small as possible.
    causes: dict[str, list[_Hit]] = defaultdict(list)
    for hit in hits:
        causes[_cause(hit)].append(hit)
    best = [min(group, key=lambda h: (-h.script.confidence, len(h.script.code)))
            for group in causes.values()]
    ranks = sorted(range(len(best)), key=lambda i: -best[i].script.confidence)[:20]
    best = _shrink(lab, [best[i] for i in ranks], preload)
    groups = [list(causes.values())[i] for i in ranks]
    found = []
    grew = _new_messages(lab.pair)
    for hit, group in zip(best, groups, strict=True):
        others = sorted({h.script.area for h in group} - {hit.script.area})
        found.append((_judge(_tidy(hit), hit.old, hit.new, news, grew), others))
    return found


# --------------------------------------------------------------------------
# The old tests
# --------------------------------------------------------------------------


def _package_dirs(pair: Pair, source: Path) -> dict[str, Path]:
    """Where each top-level package lives in a source tree."""
    found = {}
    for name in pair.modules:
        for base in (".", "src", "lib", "Lib", "python", name):
            path = source / base / name
            if (path / "__init__.py").is_file():
                found[name] = path
                break
    return found


def _site_packages(side: Side) -> Path | None:
    lib = side.python.parent.parent / "lib"
    return next(iter(sorted(lib.glob("python*/site-packages"))), None)


def _lay_out(lab: _Lab, side: Side, label: str) -> tuple[Path, Path, list[str]]:
    """Copy the OLD tests next to the installed code of ``side``.

    The package itself must come from the environment, not from the source
    tree, so its directory is taken out of the copy. Tests that live inside
    the package get a copy of the installed package around them.
    Returns (write directory, tree, test files relative to the tree).
    """
    place = lab.place(f"{label}-{side.name}")
    tree, source = place / "tree", lab.pair.old.source
    shutil.copytree(source, tree, symlinks=True, ignore_dangling_symlinks=True,
                    ignore=shutil.ignore_patterns(".git", "node_modules", "*.pyc", "__pycache__"))
    files = _test_files(source)
    inside = _package_dirs(lab.pair, source)
    site = _site_packages(side)
    names = []
    copied: set[Path] = set()  # a test directory is copied once, not once per file
    for file in files:
        home = next((n for n, p in inside.items() if (source / file).is_relative_to(p)), None)
        if home is None:
            names.append(str(file))
            continue
        if site is None:
            continue
        target = tree / "_site" / home
        if not target.exists():
            shutil.copytree(site / home, target, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
        rel = (source / file).relative_to(inside[home])
        names.append(str(Path("_site", home, rel)))
        # The whole directory: data files and helpers belong to the tests.
        first = next((i for i, p in enumerate(rel.parts) if re.match(r"tests?$|testsuite$", p)), None)
        part = Path(*rel.parts[: first + 1]) if first is not None and first < len(
            rel.parts) - 1 else rel
        if target / part in copied:
            continue
        copied.add(target / part)
        if (inside[home] / part).is_dir():
            shutil.copytree(inside[home] / part, target / part, symlinks=True, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
        else:
            (target / part).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(inside[home] / part, target / part, follow_symlinks=False)
    for path in inside.values():
        shutil.rmtree(tree / path.relative_to(source), ignore_errors=True)
    near = _nearness(lab.pair)
    names.sort(key=lambda n: (near(n), n))
    return place, tree, names


def _run_tests(
    lab: _Lab, side: Side, laid: tuple[Path, Path, list[str]], *, files: list[str] | None = None,
    record: dict[str, str] | None = None, flags: dict[str, dict[str, int]] | None = None,
    seed: int = 0,
) -> tuple[dict[str, dict], list[dict]]:
    """Outcomes by test id, and the recorded calls when asked for."""
    place, tree, names = laid
    path = [str(tree / "_site")] if (tree / "_site").is_dir() else []
    rewrite = [str(p.relative_to(tree)) for n in {Path(n).parent for n in names}
               for p in (tree / n).glob("*.py")] if record else []
    rows = lab.drive(
        side, place, _TEST_DRIVER,
        {"path": path, "root": str(tree), "files": files if files is not None else names,
         "record": record, "flags": flags or {}, "rewrite": sorted(set(rewrite)), "keep": 60,
         "seconds": 5, "file_seconds": 15, "budget": _TEST_SECONDS},
        timeout=_TEST_SECONDS + 60, seed=seed, tests=True,
    )
    outcomes, calls = {}, []
    for row in rows:
        if not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], str):
            continue
        if row[0] == "" and isinstance(row[1], list):
            calls.extend(r for r in row[1] if isinstance(r, dict))
        elif isinstance(row[1], dict) and "ok" in row[1]:
            outcomes[row[0]] = row[1]
    return outcomes, calls


def _find_test(tree: ast.Module | None, dotted: list[str]) -> tuple[ast.AST | None, list[ast.AST]]:
    """The function a test id names, and the classes around it."""
    body, around = tree.body if tree else [], []
    for i, part in enumerate(dotted):
        node = next((n for n in body if isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == part), None)
        if node is None or i == len(dotted) - 1:
            return node, around
        around.append(node)
        body = getattr(node, "body", [])
    return None, around


_PYTEST_STAND_IN = '''class pytest:
    """Just enough of pytest to run the test on its own."""
    @staticmethod
    def raises(kind, match=""):
        return unittest.TestCase().assertRaisesRegex(kind, match or "")'''


def _alone(
    slicer: _Slicer, func: ast.AST, around: list[ast.AST], tests: list[ast.stmt], case: str,
) -> str | None:
    """The test as a script that needs neither pytest nor the test file."""
    if not isinstance(func, ast.FunctionDef):
        return None
    func = copy.deepcopy(func)
    values = None
    for mark in func.decorator_list:
        text = ast.unparse(mark)
        if text.startswith("pytest.mark.parametrize") and isinstance(mark, ast.Call) and (
                len(mark.args) == 2 and isinstance(mark.args[0], ast.Constant) and values is None):
            values = (str(mark.args[0].value), mark.args[1])
        elif not text.startswith("pytest.mark."):
            return None
    func.decorator_list = []
    names = [a.arg for a in func.args.args]
    if around:
        holder = around[0]
        if len(around) > 1 or not isinstance(holder, ast.ClassDef) or values or names != ["self"]:
            return None
        made = f"{holder.name}({case!r}).debug()" if holder.bases else f"{holder.name}().{case}()"
        keep = [m for m in holder.body if not isinstance(m, ast.FunctionDef)
                or not m.name.startswith("test") or m.name == case]
        holder = ast.ClassDef(holder.name, holder.bases, [], keep, [], type_params=[])
        module = [holder if m is around[0] else m for m in tests]
        call = made
    elif values:
        wanted = [n.strip() for n in values[0].split(",")]
        if wanted != names:
            return None
        module = [func if getattr(m, "name", None) == func.name else m for m in tests]
        star = "case" if len(names) == 1 else "*case"
        call = f"for case in {ast.unparse(values[1])}:\n    {func.name}({star})"
    else:
        if names:
            return None
        module = [func if getattr(m, "name", None) == func.name else m for m in tests]
        call = f"{func.name}()"
    loose = _Slicer(module, slicer.tops, {}, slicer.package, slicer.folder)
    usable = loose.usable
    loose.usable = lambda name: name in ("unittest", "unittest.mock") or usable(name)  # type: ignore[method-assign]
    text = ast.unparse(ast.Module(module, []))
    stand_in = "pytest." in text and not re.search(r"pytest\.(?!raises\b|mark\b)", ast.unparse(func))
    if stand_in:
        module = [m for m in module if "pytest" not in _stored(m)]
        module[:0] = [ast.parse("import unittest").body[0], *ast.parse(_PYTEST_STAND_IN).body]
        loose.module = module
    try:
        parsed = ast.parse(call).body
        body = loose.cut(ast.parse(call.split("\n")[0].rstrip(":").replace("for case in ", ""),
                                   mode="eval").body, [ast.parse(func.name).body[0]] if values else [])
        if values and body is not None:
            extra = loose.cut(ast.Name(func.name, ast.Load()), [])
            if extra is None:
                return None
            body = list({ast.unparse(s): s for s in [*body, *extra]}.values())
    except SyntaxError:
        return None
    if body is None:
        return None
    return _code(body, "\n\n" + "\n".join(ast.unparse(s) for s in parsed) + "\nprint('passed')")


# --------------------------------------------------------------------------
# The two scanners
# --------------------------------------------------------------------------


def _words(pair: Pair) -> set[str]:
    """Names the old docs, examples and tests mention."""
    found: set[str] = set()
    for path in [*_doc_files(pair.old.source),
                 *(pair.old.source / f for f in _test_files(pair.old.source))]:
        found.update(re.findall(r"[A-Za-z_]\w{2,}", _read(path)))
    return found


def _numbered(old: dict[str, dict]) -> dict[str, dict[str, int]]:
    """Single-bit constants of each module, so flags are written as names."""
    return {
        module: {n: i["int"] for n, i in row["names"].items()
                 if n.isupper() and i.get("int", 0) > 0 and i["int"] & (i["int"] - 1) == 0
                 and len(n) > 1}
        for module, row in old.items() if row.get("ok")
    }


def scan_notes(pair: Pair) -> tuple[str, ...]:
    """What the last ``surface_probes`` had no time to look at, one line."""
    try:
        late = json.loads((pair.root / "scan" / "surface-not-reached.json").read_text("utf-8"))
    except (OSError, ValueError):
        return ()
    names = [m for m in late if re.fullmatch(r"\w+(\.\w+)*", str(m))]
    if not names:
        return ()
    more = f" and {len(names) - 8} more" if len(names) > 8 else ""
    return (f"Not scanned, no time left: {', '.join(names[:8])}{more}.",)


def surface_probes(pair: Pair, sandbox: Sandbox) -> list[Probe]:
    """What the new version no longer offers or accepts, best first."""
    lab = _Lab(pair, sandbox, "surface")
    with worker_pool(2) as pool:
        old, new = pool.map(lab.surface, (pair.old, pair.new))
    if not old or not new:
        # One side unread is not a side without names.
        raise CheckError(f"{pair.name} is too large to list its names in time")
    # A module one side had no time for is unknown on both, not gone.
    lab.late = {m for rows in (old, new) for m, row in rows.items() if row.get("late")}
    lab.leave_notes()
    old, new = ({m: r for m, r in rows.items() if m not in lab.late} for rows in (old, new))
    news = _Announcement(pair.announcement)
    names = lab.confirm(_surface_scripts(old, new, news, _words(pair)))
    by_fold: dict[str, list[tuple[_Script, _Run, _Run]]] = defaultdict(list)
    for row in names:
        by_fold[row[0].fold].append(row)
    probes = []
    for rows in by_fold.values():
        script, before, after = max(rows, key=lambda r: r[0].confidence)
        also = _also(sorted({r[0].area for r in rows} - {script.area}))
        probes.append(_probe(script, "surface", f"{_seen(before, after)}{also}"))
    probes = sorted(probes, key=lambda p: -p.confidence)[:_MAX_SURFACE]

    offered = _by_name(old)
    canon = {home: f"{module}:{name}" for home, (module, name) in offered.items()}
    laid = _lay_out(lab, pair.old, "record")
    _, calls = _run_tests(lab, pair.old, laid, record=canon, flags=_numbered(old))
    shutil.rmtree(laid[1], ignore_errors=True)
    tops = {name: module for (module, name) in offered.values() if module in pair.modules}
    examples = _recorded_examples(calls) + _written_examples(pair, tops, set(old))
    found = _example_scripts(lab, examples, old, news)
    # A name that is gone breaks every example using it: said once, above.
    lost = {p.area.rsplit(".", 1)[-1] for p in probes if p.title.startswith("from ")}
    others = {script.code: also for script, also in found}
    varied = [
        _probe(script, "surface", f"{_seen(before, after)}{_also(others[script.code])}")
        for script, before, after in lab.confirm([s for s, _ in found])
        if not (after.error.startswith("ImportError") and any(f"'{n}'" in after.error for n in lost))
    ]
    return sorted([*probes, *sorted(varied, key=lambda p: -p.confidence)[:_MAX_EXAMPLES]],
                  key=lambda p: -p.confidence)


def _also(areas: list[str]) -> str:
    if not areas:
        return ""
    more = f" and {len(areas) - 5} more" if len(areas) > 5 else ""
    return f" The same happens in {', '.join(areas[:5])}{more}."


def old_test_probes(pair: Pair, sandbox: Sandbox) -> list[Probe]:
    """Old tests that pass on the old version and fail on the new one, without
    the ones whose author changed or removed them together with the code."""
    lab = _Lab(pair, sandbox, "old-tests")
    laid = [_lay_out(lab, side, "tests") for side in (pair.old, pair.new)]
    near = _nearness(pair)
    files = [n for n in laid[0][2] if near(n) < 2] or laid[0][2][:20]
    with worker_pool(2) as pool:
        old, new = (r[0] for r in pool.map(
            lambda a: _run_tests(lab, a[0], a[1], files=files), zip((pair.old, pair.new), laid, strict=True)))
    broken = [n for n, row in old.items() if row["ok"] and new.get(n, {}).get("how") == "failed"]
    if broken:
        files = sorted({n.split("::")[0] for n in broken})
        again, _ = _run_tests(lab, pair.old, laid[0], files=files, seed=5)
        after, _ = _run_tests(lab, pair.new, laid[1], files=files, seed=5)
        broken = [n for n in broken if again.get(n, {}).get("ok")
                  and after.get(n, {}).get("how") == "failed"]
    scripts = _test_scripts(pair, {n: new[n] for n in broken})
    for _, tree, _ in laid:
        shutil.rmtree(tree, ignore_errors=True)
    seen: set[str] = set()
    probes = []
    for script, before, after_run in lab.confirm(scripts):
        cause = _error_kind(after_run.error)
        if cause in seen:
            continue
        seen.add(cause)
        news = _weigh(script, _Announcement(pair.announcement), script.area)
        probes.append(_probe(news, "old-tests", _seen(before, after_run)))
    return sorted(probes, key=lambda p: -p.confidence)[:_MAX_TESTS]


def _test_scripts(pair: Pair, broken: dict[str, dict]) -> list[_Script]:
    source, tops = pair.old.source, set(pair.modules)
    inside = _package_dirs(pair, source)
    after = _package_dirs(pair, pair.new.source)
    scripts: dict[str, _Script] = {}
    for test, row in broken.items():
        file, *dotted = test.split("[")[0].split("::")
        path, other = _below(source, file), _below(pair.new.source, file)
        parts = Path(file).parts
        if len(parts) > 2 and parts[0] == "_site" and parts[1] in inside:
            path = _below(inside[parts[1]], *parts[2:])
            other = _below(after.get(parts[1], inside[parts[1]]), *parts[2:])
        if path is None or other is None:
            continue
        tree = _parse(path)
        func, around = _find_test(tree, dotted)
        if tree is None or func is None:
            continue
        twin, _ = _find_test(_parse(other), dotted)
        if twin is None:
            continue  # removed on purpose, together with the behaviour
        same = ast.dump(twin) == ast.dump(func)
        lines = _read(path).splitlines()
        at = row.get("line", 0)
        line = lines[at - 1].strip() if isinstance(at, int) and 0 < at <= len(lines) else ""
        if not same and (not line or line not in ast.unparse(twin) and line not in _segment(other, twin)):
            continue  # the author changed what this test expects
        package = [p for p in Path(file).parts[:-1] if p != "_site"]
        while package and package[0] not in tops:
            package.pop(0)
        code = _alone(_Slicer(tree.body, tops, {}, ".".join(package), path.parent), func, around, tree.body,
                      dotted[-1])
        if code is None or code in scripts:
            continue
        claim = ("The author kept this test unchanged, yet it fails with its old helpers and data."
                 if same else "The author edited this test but kept the line that fails.")
        scripts[code] = _Script(
            code=code, title=f"The old test {dotted[-1]} fails: {_short(line, 90)}",
            area=dotted[-1], fold="old-test", claim=claim, confidence=0.45 if same else 0.3)
    return list(scripts.values())


def _segment(path: Path, node: ast.AST) -> str:
    return ast.get_source_segment(_read(path), node) or ""
