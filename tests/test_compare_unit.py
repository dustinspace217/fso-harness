import pytest

from fsoctl import compare, scenario
from fsoctl.errors import EXIT_FAILED, EXIT_USAGE, HarnessError


@pytest.mark.parametrize("steps,where", [
    ([{"fly": {}}], "step 0"),
    ([{"sleep": 1}, {"sleep": 121}], "step 1"),
    ([{"sleep": 1, "snapshot": "x"}], "step 0"),
    ([{"snapshot": ""}], "step 0"),
    ("not a list", "list"),
    # issue #85: "false" used to switch autopilot ON (bool("false") is True)
    ([{"autopilot": "false"}], "step 0"),
    ([{"sleep": 1}, {"autopilot": 0}], "step 1"),
    ([{"pilot": {"seconds": 1, "expect_stop": "colision"}}], "step 0"),
    ([{"advance": {"seconds": 1, "expect_stop": "collision"}}], "step 0"),
    ([{"advance": {"secs": 1}}], "step 0"),
    ([{"advance": 5}], "step 0"),
    # C85-3: what the command would refuse after launch is refused before it
    ([{"advance": {}}], "step 0"),
    ([{"advance": {"seconds": "5"}}], "step 0"),
    ([{"advance": {"seconds": 5000}}], "step 0"),
    ([{"advance": {"until_kind": "log", "until_value": "x"}}], "step 0"),
    ([{"advance": {"seconds": 1, "interrupts": "player_hit"}}], "step 0"),
    ([{"pilot": {"pitch": 2}}], "step 0"),
    ([{"pilot": {"wobble": 1}}], "step 0"),
    # C85-8: endings a scenario never receives
    ([{"pilot": {"seconds": 1, "expect_stop": "cancelled"}}], "step 0"),
    ([{"advance": {"seconds": 1, "expect_stop": "expired"}}], "step 0"),
    ([{"pilot": {"seconds": 1, "stop_on_collision": False, "expect_stop": "collision"}}],
     "step 0"),
    # G85-3/4/9: more of what the commands refuse after launch, refused before it
    ([{"advance": {"until_kind": "mission_time"}}], "step 0"),
    ([{"advance": {"until_kind": "mission_time", "until_value": "soon"}}], "step 0"),
    ([{"advance": {"seconds": 1, "pause_after": "false"}}], "step 0"),
    ([{"advance": {"seconds": 1, "timeout": "x"}}], "step 0"),
    ([{"advance": {"seconds": 1, "expect_stop": "interrupt"}}], "step 0"),
    ([{"advance": {"seconds": 1, "expect_stop": "condition"}}], "step 0"),
    ([{"pilot": {"seconds": 1, "primary": "false"}}], "step 0"),
    ([{"time": {"pause": True, "resume": True}}], "step 0"),
    ([{"time": {}}], "step 0"),
    ([{"time": {"compression": "200"}}], "step 0"),
    ([{"time": {"compression": 5}}], "step 0"),
    ([{"time": {"pause": "false"}}], "step 0"),
    # W85-2: every wait is bounded (JSON allows Infinity)
    ([{"advance": {"seconds": 1, "timeout": float("inf")}}], "step 0"),
    ([{"advance": {"seconds": 1, "timeout": 3601}}], "step 0"),
])
def test_scenario_validation_names_the_bad_step(steps, where):
    with pytest.raises(HarnessError) as e:
        scenario.validate(steps)
    assert e.value.code == EXIT_USAGE and where in e.value.message


def test_scenario_validation_accepts_every_step_kind():
    steps = [{"wait_for": {"kind": "mission_time", "value": 5, "timeout": 60}},
             {"sexp": {"expr": "( true )"}}, {"pilot": {"pitch": 0.5, "seconds": 1}},
             {"autopilot": True}, {"time": {"compression": 200}}, {"keys": ["t"]},
             {"sleep": 0.5}, {"snapshot": "t5"},
             {"advance": {"seconds": 5, "until_kind": "event_true", "until_value": "E",
                          "interrupts": ["player_hit"], "expect_stop": "interrupt"}},
             {"pilot": {"forward": 1, "seconds": 3, "expect_stop": "collision"}}]
    assert scenario.validate(steps) == steps


def _run_with(monkeypatch, pilot_reply=None, advance_reply=None):
    """Stub the commands a scenario runs; return the list of calls they saw."""
    seen = []

    def pilot(sid, **controls):
        seen.append(("pilot", controls))
        return pilot_reply
    monkeypatch.setattr(scenario.game, "pilot", pilot)

    def advance(sid, req):
        seen.append(("advance", req))
        return advance_reply
    monkeypatch.setattr(scenario.observe, "advance", advance)
    monkeypatch.setattr(scenario.game, "autopilot",
                        lambda sid, on: seen.append(("auto", on)) or {"on": on, "applied": True})
    monkeypatch.setattr(scenario.game, "state", lambda sid, limit: {"state": "x"})
    monkeypatch.setattr(scenario.xinput, "screenshot", lambda sid: {"path": "/x.png"})
    return seen


def test_a_pilot_step_cut_short_fails_the_scenario_naming_the_step(monkeypatch):
    # issue #85: a collision ended the manoeuvre and the scenario ran on as if it had happened
    reply = {"completed": False, "stopped_because": "collision"}
    seen = _run_with(monkeypatch, pilot_reply=reply)
    steps = [{"autopilot": False}, {"pilot": {"forward": 1, "seconds": 3}}, {"snapshot": "s"}]
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", steps)
    assert e.value.code == EXIT_FAILED and "step 1 (pilot)" in e.value.message
    assert "'collision'" in e.value.message and e.value.details["reply"] == reply
    assert e.value.details["step"] == 1 and e.value.details["outcome"] is True
    assert seen == [("auto", False), ("pilot", {"forward": 1, "seconds": 3})]   # no snapshot


def test_a_pilot_step_that_expects_its_stop_passes_and_its_absence_fails(monkeypatch):
    seen = _run_with(monkeypatch, pilot_reply={"completed": False, "stopped_because": "collision"})
    step = {"pilot": {"forward": 1, "seconds": 3, "expect_stop": "collision"}}
    assert scenario.run("s1", [step, {"snapshot": "s"}]) == {
        "s": {"state": {"state": "x"}, "screenshot": "/x.png"}}
    assert seen == [("pilot", {"forward": 1, "seconds": 3})]     # expect_stop is not pilot's
    _run_with(monkeypatch, pilot_reply={"completed": True, "stopped_because": "time"})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [step])
    assert "'time', not 'collision'" in e.value.message
    _run_with(monkeypatch, pilot_reply={"completed": True, "stopped_because": "time"})
    assert scenario.run("s1", [{"pilot": {"seconds": 1}}]) == {}


def test_an_advance_step_must_meet_its_condition_or_run_its_time(monkeypatch):
    until = {"advance": {"seconds": 30, "until_kind": "event_true", "until_value": "E"}}
    seen = _run_with(monkeypatch, advance_reply={"stopped_because": "time"})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [until])
    assert e.value.code == EXIT_FAILED and "'time', not 'condition'" in e.value.message
    req = seen[0][1]
    assert (req.seconds, req.until_kind, req.until_value) == (30, "event_true", "E")
    _run_with(monkeypatch, advance_reply={"stopped_because": "condition"})
    assert scenario.run("s1", [until]) == {}
    _run_with(monkeypatch, advance_reply={"stopped_because": "time"})
    assert scenario.run("s1", [{"advance": {"seconds": 5}}]) == {}
    _run_with(monkeypatch, advance_reply={"stopped_because": "popup"})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"advance": {"seconds": 5}}])
    assert e.value.code == EXIT_FAILED and e.value.details["outcome"] is True   # W85-10


def _state(**ships):
    return {"state": "GS_STATE_GAME_PLAY",
            "ships": [{"name": n, "pos": p, "hull_pct": h} for n, (p, h) in ships.items()],
            "goals": [{"name": "G", "status": "incomplete"}],
            "events": [{"name": "E", "status": "pending"}]}


def test_diff_states_tolerances_and_changes():
    a = _state(A=([0, 0, 0], 100.0), B=([0, 0, 0], 100.0), C=([0, 0, 0], 100.0))
    b = _state(A=([0.5, 0, 0], 100.0), B=([50, 0, 0], 90.0))
    b["events"][0]["status"] = "true"
    diffs = compare.diff_states(a, b, pos_tol=1.0, hull_tol=1.0)
    kinds = sorted((d["kind"], d.get("name")) for d in diffs)
    assert kinds == [("event", "E"), ("hull", "B"), ("missing_in_b", "C"), ("position", "B")]
    pos = next(d for d in diffs if d["kind"] == "position")
    assert pos["delta"] == pytest.approx(50.0)


def test_identical_states_have_no_diffs():
    a = _state(A=([1, 2, 3], 80.0))
    assert compare.diff_states(a, a) == []


def test_parse_mae_output():
    assert compare.parse_mae("123.4 (0.00188)") == pytest.approx(0.00188)
    with pytest.raises(HarnessError):
        compare.parse_mae("garbage")


def test_an_autopilot_or_time_step_that_did_not_take_fails(monkeypatch):
    # C85-6: the replies say whether the step happened; they used to be dropped
    _run_with(monkeypatch)
    monkeypatch.setattr(scenario.game, "autopilot", lambda sid, on: {"on": on, "applied": False})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"sleep": 0}, {"autopilot": True}])
    assert e.value.code == EXIT_FAILED and "step 1 (autopilot) was not applied" in e.value.message
    replies = iter([{"paused": True, "state": "GS_STATE_GAME_PAUSED"},
                    {"paused": True, "state": "GS_STATE_GAME_PAUSED"}])
    monkeypatch.setattr(scenario.game, "set_time", lambda sid, c, pause, resume: next(replies))
    assert scenario.run("s1", [{"time": {"pause": True}}]) == {}
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"time": {"resume": True}}])
    assert "step 0 (time) left the game in state 'GS_STATE_GAME_PAUSED'" in e.value.message
    monkeypatch.setattr(scenario.game, "set_time", lambda sid, c, pause, resume: {"paused": True})
    assert scenario.run("s1", [{"time": {"compression": 200}}]) == {}   # no pause asked


def test_every_step_error_names_the_step_and_keeps_the_snapshots(monkeypatch):
    # C85-4: a refusal or timeout is also a step that did not do what it asked
    _run_with(monkeypatch)

    def refused(sid, kind, value, timeout):
        raise HarnessError(7, "not in a mission")
    monkeypatch.setattr(scenario.game, "wait_for", refused)
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"snapshot": "t0"}, {"wait_for": {"kind": "state", "value": "x"}}])
    assert e.value.code == 7 and e.value.details["step"] == 1
    # labels only: an error's details reach the CLI/MCP output (G85-2)
    assert e.value.details["snapshots_taken"] == ["t0"] and "snapshots" not in e.value.details


def test_the_stop_words_are_the_bridges():
    # C85-5: scenario's lists are copies of the words the bridge puts in stopped_because
    import re  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415
    lua = (Path(scenario.__file__).parent / "bridge" / "fso_harness_bridge" / "data" / "scripts"
           / "fsoharness.lua").read_text(encoding="utf-8")

    def words(fn: str) -> set[str]:
        body = lua[lua.index(f"function {fn}("):]
        body = body[:body.index("\nend\n")]
        return set(re.findall(r'return "([a-z_]+)"', body))
    pilot = words("flight_stop_reason") | {"cancelled"}       # pilot_cancel's H.flight.stop
    advance = (words("advance_stop_reason") | {"expired", "cancelled"}
               | set(re.findall(r'A\.reason = "([a-z_]+)"', lua)))
    assert '.stop("cancelled")' in lua
    assert set(scenario._STOPS["pilot"]) == pilot
    assert set(scenario._STOPS["advance"]) == advance


def test_a_refusal_names_the_step_once_and_keeps_the_commands_hint():
    # G85-8 / G85-10 c: the step prefix appears once; check_flight's hint survives
    with pytest.raises(HarnessError) as e:
        scenario.validate([{"sleep": 0}, {"pilot": {"wobble": 1}}])
    assert e.value.message.startswith("scenario step 1: bad pilot argument")
    assert e.value.message.count("scenario step") == 1 and "pitch" in e.value.message
    with pytest.raises(HarnessError) as e:
        scenario.validate([{"advance": {"seconds": 1, "expect_stop": "nope"}}])
    assert e.value.message == ("scenario step 0: advance expect_stop must be one of time, "
                               "condition, interrupt, mission_end, player_dead, popup, "
                               "left_gameplay, could_not_resume")


def test_a_reply_without_applied_or_a_resume_short_of_gameplay_fails(monkeypatch):
    # G85-10 d and G85-5
    _run_with(monkeypatch)
    monkeypatch.setattr(scenario.game, "autopilot", lambda sid, on: {"on": on})
    with pytest.raises(HarnessError):
        scenario.run("s1", [{"autopilot": True}])
    monkeypatch.setattr(scenario.game, "set_time", lambda sid, c, pause, resume:
                        {"paused": False, "state": "GS_STATE_POPUP"})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"time": {"resume": True}}])
    assert "'GS_STATE_POPUP', not GS_STATE_GAME_PLAY" in e.value.message


def test_the_hint_is_json_and_only_for_a_word_a_step_may_expect(monkeypatch):
    # G85-11
    _run_with(monkeypatch, pilot_reply={"stopped_because": "collision"})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"pilot": {"seconds": 1}}])
    assert '"expect_stop": "collision"' in e.value.hint
    _run_with(monkeypatch, pilot_reply={"stopped_because": "cancelled"})
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"pilot": {"seconds": 1}}])
    assert "expect_stop" not in e.value.hint


@pytest.mark.parametrize("reply", [None, ["x"], "ok"])
def test_a_missing_or_unreadable_reply_is_not_a_pass(monkeypatch, reply):
    # W85-1: "no reply came back" used to mean "nothing to check"
    _run_with(monkeypatch, pilot_reply=reply)
    with pytest.raises(HarnessError) as e:
        scenario.run("s1", [{"pilot": {"seconds": 1}}])
    assert e.value.code == EXIT_FAILED and "unreadable reply" in e.value.message
