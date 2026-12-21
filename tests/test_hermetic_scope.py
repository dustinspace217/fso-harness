"""Issue #87: every unit test is kept off the real scope, job and process-group calls
(tests/conftest.py no_real_scope). Its first run found 44 unit tests reaching them; on Linux
most were fakes calling into the real scope functions with a stubbed answer underneath (a
real `systemctl is-active` or `list-units` in a few), and on CI's Windows job 8 tests made real
job-object lookups (the #82 class), among them 4 stop tests and the bridge install tests."""
import ast
from pathlib import Path

import pytest

from fsoctl import launcher
from tests import conftest

# Pinned here, not read from conftest, so dropping a name there fails a test here.
_SCOPE = {"start", "run", "is_active", "active_units", "state", "stop", "_kill"}
_PROCS = {"in_group", "ask_stop"}
_TIERS = {"engine", "qtfred", "vulkan", "sound", "winlive", "real_scope"}


def test_the_lists_are_the_pinned_ones():
    assert set(conftest._REAL_SCOPE_CALLS) == _SCOPE
    assert set(conftest._REAL_PROCS_CALLS) == _PROCS
    assert set(conftest._REAL_TIERS) == _TIERS


@pytest.mark.parametrize("module,name", [(launcher.scope, n) for n in sorted(_SCOPE)]
                         + [(launcher.procs, n) for n in sorted(_PROCS)])
def test_each_call_is_a_tripwire_in_a_unit_test(module, name):
    if not hasattr(module, name):
        pytest.skip(f"this system's module has no {name}")
    assert getattr(module, name).__code__.co_name == "tripwire", name


def test_a_tripwire_records_raises_past_except_exception_and_fails_the_check():
    mp = pytest.MonkeyPatch()
    try:
        reached = conftest.install_tripwires(mp, both_systems=False)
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


def test_both_systems_is_gone_asks_each_primitive():
    # a test that stubs only one system's primitive must fail on Linux too (the #82 fault)
    mp = pytest.MonkeyPatch()
    try:
        reached = conftest.install_tripwires(mp, both_systems=True)
        mp.setattr(launcher.scope, "state", lambda unit: "inactive")   # Linux's primitive only
        with pytest.raises(conftest.RealScopeCall):
            launcher.scope.is_gone("fso-harness-sx")
        assert reached == ["is_active"]
        mp.setattr(launcher.scope, "is_active", lambda unit: False)
        reached.clear()
        assert launcher.scope.is_gone("fso-harness-sx") is True and reached == []
    finally:
        mp.undo()


@pytest.mark.real_scope
def test_a_real_scope_test_gets_the_real_functions():
    assert launcher.scope.state.__code__.co_name != "tripwire"
    assert launcher.procs.in_group.__code__.co_name != "tripwire"


# Files that test the Linux scope module itself, where fsoctl.scope is the subject.
_OWN_SUBJECT = {"test_b_scope.py", "test_scope.py", "test_platform_scope.py", "conftest.py"}


def _stubs_linux_scope_by_name(tree: ast.Module) -> list[int]:
    """Lines where a file that did `from fsoctl import scope` calls setattr(scope, ...)."""
    imported = any(isinstance(n, ast.ImportFrom) and n.module == "fsoctl"
                   and any(a.name == "scope" and a.asname is None for a in n.names)
                   for n in ast.walk(tree))
    if not imported:
        return []
    return [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "setattr" and n.args
            and isinstance(n.args[0], ast.Name) and n.args[0].id == "scope"]


def test_no_cross_platform_test_stubs_the_linux_scope_module_by_name():
    # issue #87 review T87-2: fsoctl.scope is the Linux module on every system; the product
    # calls fsoctl.platform.scope, which is win_scope on Windows, so such a stub misses there
    # and the test reaches real job calls in CI's Windows job only. Stub <module>.scope instead.
    here = Path(__file__).parent
    found = []
    for path in sorted(here.glob("test_*.py")):
        if path.name in conftest.LINUX_ONLY_FILES or path.name in _OWN_SUBJECT:
            continue
        lines = _stubs_linux_scope_by_name(ast.parse(path.read_text(encoding="utf-8")))
        found += [f"{path.name}:{n}" for n in lines]
    assert not found, f"stub launcher.scope (or <module>.scope), not fsoctl.scope: {found}"
