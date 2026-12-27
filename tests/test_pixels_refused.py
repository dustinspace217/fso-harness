"""RenderDoc is wired up on Linux only: elsewhere the commands say so, before anything else."""
import pytest

from fsoctl import pixels, platform
from fsoctl.errors import EXIT_REFUSED, HarnessError


@pytest.mark.parametrize("call", [
    lambda: pixels.check_request("game", "vulkan", None, None),
    lambda: pixels.explain_pixel("no-such.rdc", [1, 2]),
])
def test_refused_by_name_on_windows(monkeypatch, call):
    """Not "explain-pixel was not found, go and get it": getting it would not help."""
    monkeypatch.setattr(platform, "NAME", "windows")
    with pytest.raises(HarnessError, match="not available on windows") as e:
        call()
    assert e.value.code == EXIT_REFUSED
    assert e.value.hint.startswith("tracked in the README")
