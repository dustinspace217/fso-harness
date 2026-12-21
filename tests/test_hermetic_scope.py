"""Issue #87: every unit test is kept off the real scope / job calls (tests/conftest.py
no_real_scope). These pin that the tripwire is in place; calling it would (by design) fail the
calling test at teardown, so it is only inspected here. Its red proof: on its first run it
caught 44 tests reaching real systemctl or Windows job calls, among them a real
`systemctl --user stop` run by test_stop_is_idempotent_on_a_dead_scope on every suite run."""
import inspect

import pytest

from fsoctl import launcher
from tests import conftest


@pytest.mark.parametrize("name", [n for n in conftest._REAL_SCOPE_CALLS
                                  if hasattr(launcher.scope, n)])
def test_each_real_scope_call_is_a_tripwire_with_the_original_signature(name):
    f = getattr(launcher.scope, name)
    assert f.__code__.co_name == "tripwire", f"scope.{name} is reachable from a unit test"
    assert inspect.signature(f) == inspect.signature(f.__wrapped__), name


def test_the_tripwire_cannot_be_swallowed_by_the_product_s_except_exception():
    assert issubclass(conftest.RealScopeCall, BaseException)
    assert not issubclass(conftest.RealScopeCall, Exception)


@pytest.mark.real_scope
def test_a_real_scope_test_gets_the_real_functions():
    assert launcher.scope.state.__code__.co_name != "tripwire"
