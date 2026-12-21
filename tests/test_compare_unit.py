import pytest

from fsoctl import compare, scenario
from fsoctl.errors import EXIT_USAGE, HarnessError


@pytest.mark.parametrize("steps,where", [
    ([{"fly": {}}], "step 0"),
    ([{"sleep": 1}, {"sleep": 121}], "step 1"),
    ([{"sleep": 1, "snapshot": "x"}], "step 0"),
    ([{"snapshot": ""}], "step 0"),
    ("not a list", "list"),
])
def test_scenario_validation_names_the_bad_step(steps, where):
    with pytest.raises(HarnessError) as e:
        scenario.validate(steps)
    assert e.value.code == EXIT_USAGE and where in e.value.message


def test_scenario_validation_accepts_every_step_kind():
    steps = [{"wait_for": {"kind": "mission_time", "value": 5, "timeout": 60}},
             {"sexp": {"expr": "( true )"}}, {"pilot": {"pitch": 0.5, "seconds": 1}},
             {"autopilot": True}, {"time": {"compression": 200}}, {"keys": ["t"]},
             {"sleep": 0.5}, {"snapshot": "t5"}]
    assert scenario.validate(steps) == steps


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


def test_same_named_goals_are_compared_by_occurrence():
    # issue #84: indexed by name, only the last of two "Destroy" goals was compared
    a, b = _state(), _state()
    a["goals"] = [{"name": "Destroy", "status": "failed"},
                  {"name": "Destroy", "status": "complete"}]
    b["goals"] = [{"name": "Destroy", "status": "incomplete"},
                  {"name": "Destroy", "status": "complete"}]
    assert compare.diff_states(a, b) == [{"kind": "goal", "a": "failed", "b": "incomplete",
                                          "name": "Destroy", "occurrence": 0}]
    # a changed count of same-named entries is a difference too
    b["goals"] = b["goals"][:1] + [{"name": "Destroy", "status": "complete"}] * 2
    b["goals"][0]["status"] = "failed"
    assert compare.diff_states(a, b) == [{"kind": "only_in_b", "of": "goal", "name": "Destroy",
                                          "occurrence": 2}]
    # a unique name keeps the old shape (full-dict checks: no "occurrence" key)
    b["goals"] = a["goals"] + [{"name": "Escort", "status": "complete"}]
    assert compare.diff_states(a, b) == [{"kind": "only_in_b", "of": "goal", "name": "Escort"}]
    a["goals"] = [{"name": "Destroy", "status": "failed"}] * 3
    b["goals"] = [{"name": "Destroy", "status": "failed"}]
    assert compare.diff_states(a, b) == [
        {"kind": "only_in_a", "of": "goal", "name": "Destroy", "occurrence": 1},
        {"kind": "only_in_a", "of": "goal", "name": "Destroy", "occurrence": 2}]
    a["goals"], b["goals"] = [{"name": "G", "status": "failed"}], [{"name": "G", "status": "ok"}]
    assert compare.diff_states(a, b) == [{"kind": "goal", "a": "failed", "b": "ok", "name": "G"}]


def test_a_shared_event_name_is_never_identical():
    # issue #84 review C84-1: the bridge reads an event's status by name and the engine answers
    # for the first match, case ignored, so a later same-named event's status is a copy; what
    # the bridge can produce is [Wave: x, wave: x], whichever of the two fired
    a, b = _state(), _state()
    a["events"] = b["events"] = [{"name": "Wave", "status": "pending"},
                                 {"name": "wave", "status": "pending"}]
    assert compare.diff_states(a, b) == [{"kind": "event_name_shared", "name": "Wave",
                                          "count": {"a": 2, "b": 2}}]
    # the first's status is still compared; the copy adds no second difference
    b["events"] = [{"name": "Wave", "status": "true"}, {"name": "wave", "status": "true"}]
    assert compare.diff_states(a, b) == [
        {"kind": "event", "a": "pending", "b": "true", "name": "Wave", "occurrence": 0},
        {"kind": "event_name_shared", "name": "Wave", "count": {"a": 2, "b": 2}}]
    # one more same-named event in one run: present in that run only, counted once
    b["events"] = a["events"] + [{"name": "WAVE", "status": "pending"}]
    assert compare.diff_states(a, b) == [
        {"kind": "only_in_b", "of": "event", "name": "WAVE", "occurrence": 2},
        {"kind": "event_name_shared", "name": "Wave", "count": {"a": 2, "b": 3}}]
    # shared in run a only (F84-3: the shared set takes both runs' names)
    b["events"] = [{"name": "Wave", "status": "pending"}]
    assert compare.diff_states(a, b) == [
        {"kind": "only_in_a", "of": "event", "name": "wave", "occurrence": 1},
        {"kind": "event_name_shared", "name": "Wave", "count": {"a": 2, "b": 1}}]
    # the engine folds ASCII case only: these two are different events to it (F84-6)
    a["events"] = b["events"] = [{"name": "\u00c4rger", "status": "pending"},
                                 {"name": "\u00e4rger", "status": "pending"}]
    assert compare.diff_states(a, b) == []


def test_later_same_named_goals_are_compared_and_never_case_folded():
    # F84-2: goals are read by index, so the second "Destroy" has its own status
    a, b = _state(), _state()
    a["goals"] = [{"name": "Destroy", "status": "failed"}, {"name": "Destroy", "status": "ok"}]
    b["goals"] = [{"name": "Destroy", "status": "failed"}, {"name": "Destroy", "status": "no"}]
    assert compare.diff_states(a, b) == [{"kind": "goal", "a": "ok", "b": "no",
                                          "name": "Destroy", "occurrence": 1}]
    # F84-3: case variants of a goal name are two goals, not one shared name
    a["goals"] = [{"name": "Destroy", "status": "failed"}, {"name": "destroy", "status": "x"}]
    b["goals"] = [{"name": "Destroy", "status": "ok"}, {"name": "destroy", "status": "x"}]
    assert compare.diff_states(a, b) == [{"kind": "goal", "a": "failed", "b": "ok",
                                          "name": "Destroy"}]


def test_an_unreadable_status_is_never_an_agreement():
    # F84-1: the bridge says "unknown" for an event whose name cannot go into a sexp (a
    # parenthesis in it); two unknowns used to compare equal and the verdict read identical
    a, b = _state(), _state()
    a["events"] = b["events"] = [{"name": "Kill Alpha (wave 2)", "status": "unknown"}]
    assert compare.diff_states(a, b) == [{"kind": "status_unknown", "of": "event",
                                          "name": "Kill Alpha (wave 2)"}]
    a["goals"] = b["goals"] = [{"name": "G", "status": "unknown"}] * 2      # a shared goal name
    assert compare.diff_states(a, b)[:2] == [
        {"kind": "status_unknown", "of": "goal", "name": "G", "occurrence": 0},
        {"kind": "status_unknown", "of": "goal", "name": "G", "occurrence": 1}]
    # G84-2: read in one run and not the other is a difference between the runs, values kept
    a["events"] = [{"name": "Kill Alpha (wave 2)", "status": "true"}]
    a["goals"] = b["goals"] = []
    assert compare.diff_states(a, b) == [{"kind": "event", "a": "true", "b": "unknown",
                                          "name": "Kill Alpha (wave 2)"}]


def test_an_event_renamed_only_in_case_is_reported():
    # F84-5: the engine sees one event either way, but a build that parses names differently
    # is a difference worth seeing
    a, b = _state(), _state()
    b["events"] = [{"name": "e", "status": "pending"}]
    assert compare.diff_states(a, b) == [{"kind": "renamed", "of": "event", "a": "E", "b": "e"}]
    # with a status change, both are reported, under run a's spelling (G84-11 d)
    b["events"] = [{"name": "e", "status": "true"}]
    assert compare.diff_states(a, b) == [
        {"kind": "renamed", "of": "event", "a": "E", "b": "e"},
        {"kind": "event", "a": "pending", "b": "true", "name": "E"}]
    # a later occurrence of a shared name is checked for a rename too (G84-6)
    a["events"] = [{"name": "Wave", "status": "x"}, {"name": "wave", "status": "x"}]
    b["events"] = [{"name": "Wave", "status": "x"}, {"name": "WAVE", "status": "x"}]
    assert compare.diff_states(a, b)[0] == {"kind": "renamed", "of": "event", "a": "wave",
                                            "b": "WAVE"}


def test_snapshots_of_different_missions_differ():
    # issue #84: the mission name was never compared
    a, b = _state(), _state()
    a["mission"], b["mission"] = "sm1-01", "sm1-02"
    assert {"kind": "mission", "a": "sm1-01", "b": "sm1-02"} in compare.diff_states(a, b)
    b["mission"] = "sm1-01"
    assert compare.diff_states(a, b) == []


def test_identical_states_have_no_diffs():
    a = _state(A=([1, 2, 3], 80.0))
    assert compare.diff_states(a, a) == []


def test_parse_mae_output():
    assert compare.parse_mae("123.4 (0.00188)") == pytest.approx(0.00188)
    with pytest.raises(HarnessError):
        compare.parse_mae("garbage")
