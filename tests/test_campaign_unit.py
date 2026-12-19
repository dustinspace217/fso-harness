"""Issue #68: `launch --campaign` (the launch side; the bridge side is in tests/lua/run.lua and the
engine run in tests/test_campaign_engine.py). Nothing here starts an engine."""
from typing import Any

import pytest

from fsoctl import cli, launcher, record, session
from fsoctl.errors import EXIT_USAGE, HarnessError
from fsoctl.launcher import LaunchRequest


def _req(**kw) -> LaunchRequest:
    base: dict[str, Any] = dict(binary="/bin/true", campaign="FreeSpace2.fc2", pilot_mode="create")
    base.update(kw)
    return LaunchRequest(**base)


def _refused(req: LaunchRequest) -> HarnessError:
    with pytest.raises(HarnessError) as e:
        launcher._check_campaign(req)
    assert e.value.code == EXIT_USAGE and e.value.hint
    return e.value


def test_campaign_name_loses_its_extension():
    req = _req()
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"
    req = _req(campaign="FreeSpace2")
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"


def test_no_campaign_is_left_alone():
    req = _req(campaign=None, pilot_mode="chooser", mission="m.fs2")
    launcher._check_campaign(req)
    assert req.campaign is None


@pytest.mark.parametrize("kw", [dict(mission="SM1-01.fs2"), dict(role="host", match="m01234567"),
                                dict(kind="qtfred")])
def test_campaign_is_for_a_single_player_game_without_a_mission(kw):
    assert "--campaign" in _refused(_req(**kw)).message


def test_campaign_needs_a_pilot_the_harness_sets_up():
    # The chooser would wait for a human at the pilot screen, before the main hall.
    e = _refused(_req(pilot_mode="chooser"))
    assert "create:NAME" in e.hint and "--pilot-source" in e.hint


@pytest.mark.parametrize("name", ["../x.fc2", "a/b.fc2", "-x.fc2", "a b.fc2", 'a"b', ""])
def test_campaign_name_must_be_a_plain_file_name(name):
    _refused(_req(campaign=name))


def test_existing_pilot_continues_a_campaign():
    req = _req(pilot_mode="existing", pilot_source="/somewhere/data/players")
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"


def test_campaign_reaches_the_bridge_switches():
    assert "campaign" in launcher._SWITCH_NAMES


def test_campaign_session_has_no_start_mission(tmp_runtime):
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={"campaign": "FreeSpace2", "pilot_mode": "create"},
                            allow_eval=False, extra_args=[])
    assert "-start_mission" not in launcher.build_argv(s)


def test_replay_of_a_campaign_session_is_a_campaign_launch(tmp_runtime):
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={"campaign": "FreeSpace2", "pilot_mode": "create",
                                      "pilot_name": "Camp", "seed": 5},
                            allow_eval=False, extra_args=[])
    req = record.launch_request_for(s)
    assert req.campaign == "FreeSpace2" and req.mission is None


def test_cli_passes_campaign():
    args = cli.build_parser().parse_args(["launch", "--campaign", "FreeSpace2.fc2"])
    assert args.campaign == "FreeSpace2.fc2"
