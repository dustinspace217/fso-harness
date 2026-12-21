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
                          "expect_stop": "interrupt"}},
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
    monkeypatch.setattr(scenario.game, "autopilot", lambda sid, on: seen.append(("auto", on)))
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
    assert seen == [("auto", False), ("pilot", {"forward": 1, "seconds": 3})]   # no snapshot


def test_a_pilot_step_that_expects_its_stop_passes_and_its_absence_fails(monkeypatch):
    _run_with(monkeypatch, pilot_reply={"completed": False, "stopped_because": "collision"})
    step = {"pilot": {"forward": 1, "seconds": 3, "expect_stop": "collision"}}
    assert scenario.run("s1", [step, {"snapshot": "s"}]) == {
        "s": {"state": {"state": "x"}, "screenshot": "/x.png"}}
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
    with pytest.raises(HarnessError):
        scenario.run("s1", [{"advance": {"seconds": 5}}])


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
