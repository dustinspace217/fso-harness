"""Issue #67: check verdicts over a session's event log (fsoctl/checks.py). Nothing here starts an
engine: evaluate() takes records, and run() reads them through observe.events, stubbed."""
import json

import pytest

from fsoctl import checks, cli
from fsoctl.errors import EXIT_USAGE, HarnessError


def _rec(k, t, **fields):
    """An event record as the bridge writes it (i and f left out: checks never read them)."""
    return {"k": k, "t": t, **fields}


RUN = [_rec("mission", 0, mission="sm1-01.fs2", epoch=0),
       _rec("arrive", 5, ship="Alpha 1"),
       _rec("goal", 30, name="Destroy cargo", status="complete", was="incomplete"),
       _rec("death", 31, ship="Beta 2", killer="Alpha 1")]


def _one(check, records=RUN, ended=False, dropped=False):
    return checks.evaluate([check], records, ended, dropped)["checks"][0]


def test_expect_seen_passes_and_not_seen_waits_or_fails():
    c = {"name": "goal", "expect": {"kind": "goal", "name": "Destroy cargo", "status": "complete"}}
    r = _one(c)
    assert (r["verdict"], r["at"]) == ("passed", 30)
    missing = {"name": "x", "expect": {"kind": "goal", "name": "Other", "status": "complete"}}
    assert _one(missing)["verdict"] == "inconclusive", "the run is still going"
    assert _one(missing, ended=True)["verdict"] == "failed", "the run is over"


def test_within_closes_the_window_by_mission_time():
    c = {"name": "fast", "expect": {"kind": "death", "ship": "Beta 2"}, "within": 20}
    assert _one(c)["verdict"] == "failed", "31 s > 20 s and the run went past 20 s"
    early = RUN[:2]          # the run has only reached 5 s: the window is still open
    assert _one(c, records=early)["verdict"] == "inconclusive"
    assert _one({**c, "within": 40})["verdict"] == "passed"


def test_after_starts_the_window_and_inconclusive_when_it_never_happens():
    c = {"name": "kill after arrival", "after": {"kind": "arrive", "ship": "Alpha 1"},
         "expect": {"kind": "death", "ship": "Beta 2"}, "within": 30}
    assert _one(c)["verdict"] == "passed"
    never = {**c, "after": {"kind": "arrive", "ship": "Gamma 1"}}
    r = _one(never, ended=True)
    assert r["verdict"] == "inconclusive" and "never happened" in r["why"]


def test_forbid_fails_when_seen_and_passes_only_once_the_window_closes():
    c = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    assert _one(c)["verdict"] == "inconclusive", "the run is still going"
    assert _one(c, ended=True)["verdict"] == "passed"
    bad = {"name": "Beta lives", "forbid": {"kind": "death", "ship": "Beta 2"}}
    assert (_one(bad)["verdict"], _one(bad)["at"]) == ("failed", 31)


def test_unless_seen_waives_the_check():
    c = {"name": "x", "forbid": {"kind": "death", "ship": "Beta 2"},
         "unless_seen": {"kind": "goal", "name": "Destroy cargo"}}
    r = _one(c)
    assert r["verdict"] == "inconclusive" and "unless_seen" in r["why"]


def test_a_log_with_dropped_records_never_passes_on_absence():
    # design audit: a lost record must not become a false "passed" (or "failed")
    forbid = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    assert _one(forbid, ended=True, dropped=True)["verdict"] == "inconclusive"
    expect = {"name": "x", "expect": {"kind": "goal", "name": "Other"}}
    assert _one(expect, ended=True, dropped=True)["verdict"] == "inconclusive"
    seen = {"name": "y", "expect": {"kind": "death", "ship": "Beta 2"}}
    assert _one(seen, ended=True, dropped=True)["verdict"] == "passed", "a seen record is real"


def test_only_the_current_run_counts_and_mission_end_ends_it():
    old = [_rec("mission", 0, epoch=0), _rec("death", 3, ship="Alpha 1"),
           _rec("mission", 0, epoch=1), _rec("arrive", 2, ship="Alpha 1"),
           _rec("mission_end", 9)]
    c = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    r = checks.evaluate([c], old, ended=False, dropped=False)
    assert r["checks"][0]["verdict"] == "passed", "the earlier run's death is not this run's"
    assert r["run_end_seen"] is True


def test_the_run_verdict_and_first_unmet():
    ok = {"name": "a", "expect": {"kind": "arrive", "ship": "Alpha 1"}}
    wait = {"name": "b", "expect": {"kind": "arrive", "ship": "Nobody"}}
    bad = {"name": "c", "forbid": {"kind": "arrive", "ship": "Alpha 1"}}
    assert checks.evaluate([ok], RUN, False, False)["verdict"] == "passed"
    r = checks.evaluate([ok, wait], RUN, False, False)
    assert (r["verdict"], r["first_unmet"]) == ("inconclusive", "b")
    r = checks.evaluate([ok, wait, bad], RUN, False, False)
    assert (r["verdict"], r["first_unmet"]) == ("failed", "b")


@pytest.mark.parametrize("bad", [
    [], {"name": "x"}, [{"expect": {"kind": "goal"}}],
    [{"name": "x"}], [{"name": "x", "expect": {"kind": "a"}, "forbid": {"kind": "b"}}],
    [{"name": "x", "expect": {"name": "no kind"}}],
    [{"name": "x", "expect": {"kind": "goal", "name": ["a list"]}}],
    [{"name": "x", "expect": {"kind": "goal"}, "within": 0}],
    [{"name": "x", "expect": {"kind": "goal"}, "within": True}],
    [{"name": "x", "expect": {"kind": "goal"}, "afer": {"kind": "arrive"}}],   # a typo
])
def test_a_malformed_check_file_is_refused(bad):
    with pytest.raises(HarnessError) as e:
        checks.validate(bad)
    assert e.value.code == EXIT_USAGE


def test_too_many_checks_are_refused():
    with pytest.raises(HarnessError):
        checks.validate([{"name": str(i), "expect": {"kind": "goal"}}
                         for i in range(checks.MAX_CHECKS + 1)])


def test_run_pages_through_the_log_and_reports_the_session(tmp_runtime, tmp_path, monkeypatch):
    path = tmp_path / "c.json"
    path.write_text(json.dumps([{"name": "goal", "expect": {"kind": "goal",
                                                           "status": "complete"}}]),
                    encoding="utf-8")
    pages = {0: {"events": RUN[:2], "next": 2, "dropped": False},
             2: {"events": RUN[2:], "next": 4, "dropped": False},
             4: {"events": [], "next": 4, "dropped": False}}
    seen = []

    def events(sid, since, limit):
        seen.append(since)
        return pages[since]
    monkeypatch.setattr(checks.observe, "events", events)
    monkeypatch.setattr(checks.session, "load", lambda sid: object())
    monkeypatch.setattr(checks.launcher, "alive", lambda sess: False)
    r = checks.run("s123", str(path))
    assert seen == [0, 2, 4] and r["id"] == "s123" and r["verdict"] == "passed"


def test_a_cursor_that_never_ends_is_refused_not_looped(tmp_runtime, monkeypatch):
    monkeypatch.setattr(checks.observe, "events",
                        lambda sid, since, limit: {"events": [RUN[0]], "next": since + 1})
    with pytest.raises(HarnessError):
        checks._read_all("s1")


def test_an_unreadable_file_is_a_usage_error(tmp_path):
    with pytest.raises(HarnessError) as e:
        checks.load(str(tmp_path / "missing.json"))
    assert e.value.code == EXIT_USAGE
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(HarnessError):
        checks.load(str(bad))


def test_the_verb_is_registered():
    assert "checks" in cli.VERBS and "checks" in cli._VERB_MODULES
