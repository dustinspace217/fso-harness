"""Issue #68: `launch --campaign` (the launch side; the bridge side is in tests/lua/run.lua and the
engine run in tests/test_campaign_engine.py). Nothing here starts an engine."""
import sys
from typing import Any

import pytest

from fsoctl import cli, features, launcher, record, session
from fsoctl.errors import EXIT_USAGE, HarnessError
from fsoctl.launcher import LaunchRequest

# An executable file on every system CI runs (Windows has no /bin/true): the launch checks the
# binary before the campaign options these tests are about.
EXE = sys.executable


@pytest.fixture
def fs2(tmp_path, monkeypatch):
    """A throwaway FS2PATH, as in test_b_launcher (no real harness scopes block it)."""
    d = tmp_path / "FS2"
    d.mkdir()
    monkeypatch.setenv("FS2PATH", str(d))
    monkeypatch.setattr(launcher.scope, "active_units", lambda: [])   # the platform's (issue #87)
    return d


@pytest.fixture(autouse=True)
def _unscanned_engine(monkeypatch):
    """The engine floor check (issue #74) scans the binary; EXE is the host's Python, so every
    test here gets the answer for a binary the scan cannot read unless it sets its own (QA CR-7)."""
    monkeypatch.setattr(launcher.features, "of", lambda b: features.scan_bytes(b""))


def _req(**kw) -> LaunchRequest:
    base: dict[str, Any] = dict(binary=EXE, campaign="FreeSpace2.fc2", pilot_mode="create")
    base.update(kw)
    return LaunchRequest(**base)


def _refused(req: LaunchRequest) -> HarnessError:
    with pytest.raises(HarnessError) as e:
        launcher._check_campaign(req)
    assert e.value.code == EXIT_USAGE and e.value.hint
    return e.value


def test_campaign_name_at_the_length_limit_is_accepted():
    req = _req(campaign="a" * 27 + ".fc2")
    launcher._check_campaign(req)
    assert req.campaign == "a" * 27


def test_campaign_name_loses_its_extension():
    req = _req()
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"
    req = _req(campaign="FreeSpace2")
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"
    req = _req(campaign="FreeSpace2.FC2")
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"


def test_no_campaign_is_left_alone():
    req = _req(campaign=None, pilot_mode="chooser", mission="m.fs2")
    launcher._check_campaign(req)
    assert req.campaign is None


@pytest.mark.parametrize("kw", [dict(mission="SM1-01.fs2"), dict(role="host", match="m01234567"),
                                dict(kind="qtfred")])
def test_campaign_is_for_a_single_player_game_without_a_mission(kw):
    e = _refused(_req(**kw))
    assert "--campaign is for a single-player game session" in e.message
    assert "--mission, --role or --qtfred" in e.message and "first (or saved) mission" in e.hint


def test_campaign_needs_a_pilot_the_harness_sets_up():
    # The chooser would wait for a human at the pilot screen, before the main hall.
    e = _refused(_req(pilot_mode="chooser"))
    assert e.message == "--campaign needs a pilot the harness sets up"
    assert "create:NAME" in e.hint and "--pilot-source" in e.hint


@pytest.mark.parametrize("name", ["../x.fc2", "a/b.fc2", "-x.fc2", "a b.fc2", 'a"b', "",
                                  "x.fc2\n", "a" * 28, "a" * 28 + ".fc2"])
def test_campaign_name_must_be_a_plain_file_name(name):
    e = _refused(_req(campaign=name))
    assert ("is not a plain file name" in e.message and "FreeSpace2.fc2" in e.hint) or \
        ("is longer than 27 characters" in e.message and "32-byte buffer" in e.hint)


def test_existing_pilot_continues_a_campaign():
    req = _req(pilot_mode="existing", pilot_source="/somewhere/data/players")
    launcher._check_campaign(req)
    assert req.campaign == "FreeSpace2"


def test_validated_campaign_reaches_the_bridge_switches_bare(tmp_runtime, fs2, monkeypatch):
    # QA TA-3/TA-10: _validate runs _check_campaign, and the switches the bridge reads carry the
    # bare name. Stops before any scope starts.
    req = _req(campaign="FreeSpace2.FC2")
    launcher._validate(req)
    assert req.campaign == "FreeSpace2"
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={k: getattr(req, k) for k in launcher._SWITCH_NAMES},
                            allow_eval=False, extra_args=[])
    assert s.switches["campaign"] == "FreeSpace2"
    assert "-start_mission" not in launcher.build_argv(s)


def test_validate_refuses_campaign_with_mission(tmp_runtime, fs2):
    with pytest.raises(HarnessError) as e:
        launcher._validate(_req(mission="SM1-01.fs2"))
    assert "--campaign" in e.value.message


def test_replay_of_a_campaign_session_is_a_campaign_launch(tmp_runtime):
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={"campaign": "FreeSpace2", "pilot_mode": "create",
                                      "pilot_name": "Camp", "seed": 5},
                            allow_eval=False, extra_args=[])
    req = record.launch_request_for(s)
    assert req.campaign == "FreeSpace2" and req.mission is None


def test_cli_campaign_reaches_the_request(monkeypatch):
    # QA TA-3: through cli.main and _cli_launch, not only the parser.
    got = {}
    monkeypatch.setattr(launcher, "launch", lambda req: got.setdefault("req", req) and {})
    monkeypatch.setenv("FSO_BIN", EXE)
    cli.main(["launch", "--campaign", "FreeSpace2.fc2", "--pilot", "create:P"])
    assert got["req"].campaign == "FreeSpace2.fc2"


def test_engine_campaign_flag_is_the_harness_s_own(tmp_runtime, fs2):
    # QA XFN-6: the engine's -campaign would start one the bridge does not follow.
    with pytest.raises(HarnessError) as e:
        launcher._validate(LaunchRequest(binary=EXE, extra_args=["-campaign", "x"]))
    assert "-campaign" in e.value.message


@pytest.mark.parametrize("kw", [dict(mission="a" * 28 + ".fs2"), dict(pilot_name="p" * 28)])
def test_names_longer_than_the_engine_buffers_are_refused(tmp_runtime, fs2, kw):
    # QA CR-3/TA-4/SL-4/XFA-8/XFN-5: a strcpy_s overflow is a fatal Error() in the engine.
    with pytest.raises(HarnessError) as e:
        launcher._validate(LaunchRequest(binary=EXE, pilot_mode="create", **kw))
    assert e.value.code == EXIT_USAGE and "longer than" in e.value.message


def test_names_at_the_engine_limits_are_accepted(tmp_runtime, fs2):
    launcher._validate(LaunchRequest(binary=EXE, mission="a" * 27 + ".fs2",
                                     pilot_mode="create", pilot_name="p" * 27))


def _players(folder, name="Camp", campaign="FreeSpace2", csg=b"saved"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_bytes(b"{}")
    if csg is not None:
        (folder / f"{name}.{campaign}.csg").write_bytes(csg)
    return folder


def test_replay_of_a_resumed_campaign_starts_from_the_pilot_it_was_launched_with(tmp_runtime):
    # QA CR-2/SL-2/TA-5/XFA-7/XFN-7: the engine moves the save on in prefs; replay must not.
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={"campaign": "FreeSpace2", "pilot_mode": "existing",
                                      "pilot_name": "Camp", "seed": 5},
                            allow_eval=False, extra_args=[])
    prefs = session.prefs_dir(s)
    names = launcher._copy_pilot(_players(tmp_runtime / "src"), "Camp", prefs)
    launcher._keep_pilot_at_launch(s, names)
    (prefs / "data" / "players" / "Camp.FreeSpace2.csg").write_bytes(b"later mission")
    req = record.launch_request_for(s)
    src = req.pilot_source
    assert src is not None and src.endswith(launcher.PILOT_AT_LAUNCH)
    assert (session.run_dir(s) / launcher.PILOT_AT_LAUNCH / "Camp.FreeSpace2.csg").read_bytes() \
        == b"saved"


def _copied(tmp_runtime, names):
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={}, allow_eval=False, extra_args=[])
    keep = session.run_dir(s) / launcher.PILOT_AT_LAUNCH
    keep.mkdir(parents=True)
    for n in names:
        (keep / n).write_bytes(b"x")
    return s


def test_resume_without_campaign_never_warns_about_a_campaign_save(tmp_runtime, tmp_path):
    s = _copied(tmp_runtime, ["Camp.json"])
    assert launcher._campaign_save_note(_req(campaign=None, pilot_mode="existing",
                                             pilot_name="Camp",
                                             pilot_source=str(tmp_path)), s) is None


def test_campaign_without_a_copied_save_warns(tmp_runtime, tmp_path):
    # QA XFA-6/FR-6: decided from what the copy took, so a save the strict copy skipped (a link,
    # an unreadable file) warns as a missing one does.
    req = _req(campaign="FreeSpace2", pilot_mode="existing", pilot_name="Camp",
               pilot_source=str(_players(tmp_path / "p")))      # the source HAS the save
    note = launcher._campaign_save_note(req, _copied(tmp_runtime, ["Camp.json"]))
    assert note and "starts from its first mission" in note
    assert launcher._campaign_save_note(
        req, _copied(tmp_runtime, ["Camp.json", "Camp.FreeSpace2.csg"])) is None


def test_launch_cleanup_spares_the_session_a_pilot_is_copied_from(tmp_runtime, monkeypatch):
    # QA XFA-4/XFN-3: a day-old run must survive the launch that resumes from it.
    old = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                              mission=None, renderer="opengl", width=1280, height=720,
                              switches={}, allow_eval=False, extra_args=[])
    other = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                                mission=None, renderer="opengl", width=1280, height=720,
                                switches={}, allow_eval=False, extra_args=[])
    players = _players(session.prefs_dir(old) / "data" / "players")
    monkeypatch.setattr(launcher, "_removable", lambda s, now, age: True)
    monkeypatch.setattr(launcher, "_ended_cleanly", lambda s: True)
    out = launcher._cleanup_locked(0, keep=str(players))
    assert other.id in out["removed"] and old.id not in out["removed"]
    assert (players / "Camp.json").exists()


def test_replay_of_an_older_record_without_the_launch_copy_uses_its_prefs(tmp_runtime):
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={"campaign": "FreeSpace2", "pilot_mode": "existing",
                                      "pilot_name": "Camp"},
                            allow_eval=False, extra_args=[])
    want = str(session.prefs_dir(s) / "data" / "players")
    assert record.launch_request_for(s).pilot_source == want


def test_cleanup_keep_also_matches_a_sandbox_session_s_prefs_on_disk(tmp_runtime, tmp_path):
    s = session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                            mission=None, renderer="opengl", width=1280, height=720,
                            switches={}, allow_eval=False, extra_args=[])
    prefs = tmp_path / "sandbox" / s.id / "prefs"

    def on_disk(rec):
        rec.prefs_root = str(prefs)
    s = session.update(s.id, on_disk)
    players = _players(prefs / "data" / "players")
    assert launcher._holds(s, str(players))
    assert launcher._holds(s, str(players / ".." / "players")), "compared resolved (QA TA-4)"
    assert not launcher._holds(s, str(tmp_path / "elsewhere"))


def test_an_engine_without_allowed_in_campaign_is_refused(monkeypatch):
    # issue #74: a scanned build before 2023-08 would end the session at its first briefing
    old = features.scan_bytes(b"\0On Ship Damage\0")      # a real shape (QA TA-13)
    assert old["scanned"] and not old["names"]["AllowedInCampaign"]
    monkeypatch.setattr(launcher.features, "of", lambda b: old)
    with pytest.raises(HarnessError) as e:
        launcher._check_campaign(_req())
    assert e.value.code == EXIT_USAGE and "2023-08" in e.value.message
    # a build that has it, and one the scan cannot read (a packed AppImage), go on
    for ok in ({**old, "names": {"AllowedInCampaign": True}}, {**old, "scanned": False}):
        monkeypatch.setattr(launcher.features, "of", lambda b, _ok=ok: _ok)
        launcher._check_campaign(_req())


def test_the_scan_finds_the_name_only_as_a_whole_string():
    assert features.scan_bytes(b"x\0AllowedInCampaign\0y")["names"]["AllowedInCampaign"]
    assert not features.scan_bytes(b"x\0NotAllowedInCampaignHere\0y")["names"][
        "AllowedInCampaign"]


def _game_session():
    return session.new_session(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[],
                               mission=None, renderer="opengl", width=1280, height=720,
                               switches={}, allow_eval=False, extra_args=[])


def test_a_pilot_source_in_a_running_session_is_warned_about(tmp_runtime, monkeypatch):
    # issue #75: a running engine rewrites the campaign save as each mission starts
    src = _game_session()
    players = session.prefs_dir(src) / "data" / "players"
    players.mkdir(parents=True)
    req = _req(campaign="FreeSpace2", pilot_mode="existing", pilot_name="Camp",
               pilot_source=str(players))
    monkeypatch.setattr(launcher, "alive", lambda s: s.id == src.id)
    note = launcher._live_source_note(req)
    assert note and src.id in note and "still running" in note
    monkeypatch.setattr(launcher, "alive", lambda s: False)
    assert launcher._live_source_note(req) is None, "a stopped source is fine"
    monkeypatch.setattr(launcher, "alive", lambda s: True)
    assert launcher._live_source_note(_req(pilot_source=str(tmp_runtime))) is None, \
        "a folder no session holds"
    assert launcher._live_source_note(_req(pilot_source=None)) is None, "no source (QA TA-7)"
    # the run folder's pilot-at-launch copy (replay's source) is never written (QA CR-1)
    kept = session.run_dir(src) / launcher.PILOT_AT_LAUNCH
    kept.mkdir()
    assert launcher._live_source_note(_req(pilot_source=str(kept))) is None


def test_a_failed_lookup_is_a_note_not_a_failed_launch(tmp_runtime, monkeypatch):
    # QA CR-3/TA-2: alive() can time out (systemctl); this function only warns
    src = _game_session()
    players = session.prefs_dir(src) / "data" / "players"
    players.mkdir(parents=True)

    def slow(s):
        raise launcher.subprocess.TimeoutExpired("systemctl", 5)
    monkeypatch.setattr(launcher, "alive", slow)
    note = launcher._live_source_note(_req(pilot_source=str(players)))
    assert note and note.startswith("could not tell")
