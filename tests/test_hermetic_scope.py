"""Issue #87: every unit test is kept off the real scope, job and process-group calls
(tests/conftest.py no_real_scope). Its first run found 44 unit tests reaching them; on Linux
most were fakes calling into the real scope functions with a stubbed answer underneath (a
real `systemctl is-active` or `list-units` in a few), and on CI's Windows job 8 tests made real
job-object lookups (the #82 class), among them 4 stop tests and the bridge install tests."""
import ast
import contextlib
from pathlib import Path

import pytest

from fsoctl import launcher
from tests import conftest

# Pinned here, not read from conftest, so dropping a name there fails a test here.
_SCOPE = {"command", "start", "run", "is_active", "active_units", "state", "stop", "_kill"}
_PROCS = {"in_group", "ask_stop"}
_TIERS = {"engine", "qtfred", "vulkan", "sound", "live_systemd", "winlive",
          "real_scope"}


def test_the_lists_are_the_pinned_ones():
    assert set(conftest._REAL_SCOPE_CALLS) == _SCOPE
    assert set(conftest._REAL_PROCS_CALLS) == _PROCS
    assert set(conftest._REAL_TIERS) == _TIERS


def _owners() -> list:
    """(module, name) for every name, on the module of the pair that must have it (G87-9: a
    rename must fail here, not skip)."""
    from fsoctl import scope  # noqa: PLC0415
    from fsoctl.platform import linux_procs, win_procs, win_scope  # noqa: PLC0415
    windows_only, linux_only = {"run"}, {"_kill", "command"}
    out = [(m, n) for m in (scope, win_scope) for n in sorted(_SCOPE)
           if not (m is scope and n in windows_only) and not (m is win_scope and n in linux_only)]
    return out + [(m, n) for m in (linux_procs, win_procs) for n in sorted(_PROCS)]


@pytest.mark.parametrize("module,name", _owners())
def test_each_call_is_a_tripwire_on_both_systems_modules(module, name):
    assert hasattr(module, name), f"{module.__name__}.{name} was renamed: update the lists"
    assert getattr(module, name).__code__.co_name == "tripwire", name


def test_the_fixture_fails_a_test_whose_tripwire_was_swallowed():
    # G87-3: the teardown check is what catches a raise the product swallowed
    mp = pytest.MonkeyPatch()
    try:
        body = conftest.guard(mp, real=False)
        next(body)
        with contextlib.suppress(BaseException):  # the swallow the teardown must still see
            launcher.scope.state("fso-harness-sx")
        with pytest.raises(AssertionError, match="reached real scope calls"):
            next(body)
    finally:
        mp.undo()
    real = conftest.guard(pytest.MonkeyPatch(), real=True)
    next(real)
    with pytest.raises(StopIteration):
        next(real)


def test_a_tripwire_records_raises_past_except_exception_and_fails_the_check():
    mp = pytest.MonkeyPatch()
    try:
        reached = conftest.install_tripwires(mp)
        caught = None
        try:
            try:
                launcher.scope.state("fso-harness-sx")
            except Exception:  # the product's broad catch must not swallow it
                caught = "swallowed"
        except conftest.RealScopeCall:
            caught = "escaped"
        assert caught == "escaped" and reached == ["state"]
    finally:
        mp.undo()
    with pytest.raises(AssertionError, match="reached real scope calls"):
        conftest.assert_not_reached(reached)
    conftest.assert_not_reached([])


@pytest.mark.real_scope
def test_a_real_scope_test_gets_the_real_functions():
    assert launcher.scope.state.__code__.co_name != "tripwire"
    assert launcher.procs.in_group.__code__.co_name != "tripwire"


# Files that test the Linux scope module itself, where fsoctl.scope is the subject.
_OWN_SUBJECT = {"test_b_scope.py", "test_scope.py", "test_platform_scope.py", "conftest.py"}


def _linux_scope_names(tree: ast.Module) -> set[str]:
    """The local names a file binds to fsoctl.scope (`from fsoctl import scope [as x]`,
    `import fsoctl.scope as x`; a bare `import fsoctl.scope` binds "fsoctl")."""
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == "fsoctl":
            names |= {a.asname or a.name for a in n.names if a.name == "scope"}
        elif isinstance(n, ast.Import):
            names |= {a.asname for a in n.names if a.name == "fsoctl.scope" and a.asname}
    return names


def _is_linux_scope(node: ast.expr, names: set[str]) -> bool:
    """True for a bound name, `fsoctl.scope`, or a "fsoctl.scope.x" string path."""
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute):
        return (node.attr == "scope" and isinstance(node.value, ast.Name)
                and node.value.id == "fsoctl")
    return isinstance(node, ast.Constant) and str(node.value).startswith("fsoctl.scope.")


def _stubs_linux_scope_by_name(tree: ast.Module) -> list[int]:
    """Lines that replace something on fsoctl.scope: setattr (monkeypatch's or the builtin),
    mock.patch / patch.object, or a plain assignment to an attribute of it."""
    names = _linux_scope_names(tree)
    found = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and n.args:
            func = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
            if func in ("setattr", "object", "patch") and _is_linux_scope(n.args[0], names):
                found.append(n.lineno)
        elif isinstance(n, ast.Assign):
            found += [n.lineno for t in n.targets
                      if isinstance(t, ast.Attribute) and _is_linux_scope(t.value, names)]
    return found


@pytest.mark.parametrize("src", [
    "from fsoctl import scope\ndef t(monkeypatch):\n    monkeypatch.setattr(scope, 'x', 1)",
    "from fsoctl import scope as s\ndef t(monkeypatch):\n    monkeypatch.setattr(s, 'x', 1)",
    "import fsoctl.scope as sc\ndef t():\n    setattr(sc, 'x', 1)",
    "import fsoctl.scope\ndef t(monkeypatch):\n    monkeypatch.setattr(fsoctl.scope, 'x', 1)",
    "def t(monkeypatch):\n    monkeypatch.setattr('fsoctl.scope.state', 1)",
    "from unittest import mock\nfrom fsoctl import scope\ndef t():\n"
    "    with mock.patch.object(scope, 'x'):\n        pass",
    "from fsoctl import scope\ndef t():\n    scope.x = 1",
    "from unittest import mock\ndef t():\n    with mock.patch('fsoctl.scope.state'):\n        pass",
])
def test_the_stub_check_sees_each_form(src):
    assert _stubs_linux_scope_by_name(ast.parse(src)) != []


@pytest.mark.parametrize("src", [
    "from fsoctl import launcher\ndef t(monkeypatch):\n"
    "    monkeypatch.setattr(launcher.scope, 'x', 1)",
    "from fsoctl import bridge_install\ndef t(monkeypatch):\n"
    "    monkeypatch.setattr(bridge_install.scope, 'x', 1)",
    "def t(monkeypatch):\n    monkeypatch.setattr('fsoctl.platform.scope.state', 1)",
    "import fsoctl.launcher\ndef t(monkeypatch):\n"
    "    monkeypatch.setattr(fsoctl.launcher, 'x', 1)",
    "from fsoctl.platform import scope\ndef t(monkeypatch):\n"
    "    monkeypatch.setattr(scope, 'x', 1)",
])
def test_the_stub_check_passes_the_platform_module(src):
    assert _stubs_linux_scope_by_name(ast.parse(src)) == []


def test_no_cross_platform_test_stubs_the_linux_scope_module_by_name():
    # issue #87 review T87-2: fsoctl.scope is the Linux module on every system; the product
    # calls fsoctl.platform.scope, which is win_scope on Windows, so such a stub misses there
    # and the test reaches real job calls in CI's Windows job only. Stub <module>.scope instead.
    here = Path(__file__).parent
    found = []
    for path in sorted(here.glob("*.py")):          # tests and helper modules alike (G87-4)
        if path.name in conftest.LINUX_ONLY_FILES or path.name in _OWN_SUBJECT:
            continue
        lines = _stubs_linux_scope_by_name(ast.parse(path.read_text(encoding="utf-8")))
        found += [f"{path.name}:{n}" for n in lines]
    assert not found, f"stub launcher.scope (or <module>.scope), not fsoctl.scope: {found}"
