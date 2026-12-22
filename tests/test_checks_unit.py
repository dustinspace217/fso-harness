"""Issue #67: check verdicts over a session's event log (fsoctl/checks.py). Nothing here starts an
engine: evaluate() takes records, and run() reads them through observe.events, stubbed."""
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from fsoctl import checks, cli, features, game, observe
from fsoctl.errors import EXIT_FAILED, EXIT_USAGE, HarnessError

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = ROOT / "fsoctl" / "bridge" / "fso_harness_bridge" / "data" / "scripts" / "fsoharness.lua"


def _rec(k, t, **fields):
    """An event record as the bridge writes it (i and f left out: checks never read them)."""
    return {"k": k, "t": t, **fields}


# Every optional hook installed (issue #83). The release builds measured report one of them,
# On Message Received, as missing though they have it (the scan of the binary does not find
# the name: probe-results section 32); these tests are about checks.
HOOKS = {h: "installed" for h in (
    "On Load Complete", "On Ship Damage", "On Ship Death Started", "On Ship Arrive",
    "On Ship Depart", "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
    "On Mission About To End", "On State End")}


def _mission(t=0, **fields):
    """A run's "mission" record from a session that could record everything, unless `fields`
    says otherwise (hooks, mp, poll_events)."""
    return _rec("mission", t, **{"hooks": HOOKS, "mp": "SINGLEPLAYER", "poll_events": True,
                                 **fields})


RUN = [_mission(mission="sm1-01", epoch=0, i=1),
       _rec("arrive", 5, ship="Alpha 1", i=2),
       _rec("goal", 30, name="Destroy cargo", status="complete", was="incomplete", i=3),
       _rec("death", 31, ship="Beta 2", killer="Alpha 1", i=4)]


def _ev(cs, records=RUN, **kw):
    """evaluate() over `records`; kw: stopped, losses, clean (default: as stopped), live."""
    stopped = kw.get("stopped", False)
    clean = kw.get("clean", stopped)
    return checks.evaluate(cs, checks.Read(list(records), list(kw.get("losses", ())), stopped,
                                           clean, stopped, kw.get("live")))


def _one(check, records=RUN, **kw):
    return _ev([check], records, **kw)["checks"][0]


def test_expect_seen_passes_and_not_seen_waits_or_fails():
    c = {"name": "goal", "expect": {"kind": "goal", "name": "Destroy cargo", "status": "complete"}}
    r = _one(c)
    assert (r["verdict"], r["at"]) == ("passed", 30)
    missing = {"name": "x", "expect": {"kind": "goal", "name": "Other", "status": "complete"}}
    assert _one(missing)["verdict"] == "inconclusive", "the run is still going"
    ended = [*RUN, _rec("mission_end", 40), _rec("final_look", 40)]
    assert _one(missing, records=ended)["verdict"] == "failed", "the run is over, and was looked at"


def test_within_closes_the_window_by_mission_time_and_its_end_is_inclusive():
    c = {"name": "fast", "expect": {"kind": "death", "ship": "Beta 2"}, "within": 20}
    assert _one(c)["verdict"] == "failed", "31 s > 20 s and the run went past 20 s"
    assert _one(c, records=RUN[:2])["verdict"] == "inconclusive", "only 5 s so far"
    assert _one({**c, "within": 31})["verdict"] == "passed", "a record at the window's end counts"
    # last_t == end: the window has not closed yet (TA67-9)
    quiet = [*RUN[:2], _rec("hud", 20, text="x")]
    assert _one(c, records=quiet)["verdict"] == "inconclusive"


def test_after_opens_the_window_after_its_first_match_never_on_it():
    c = {"name": "kill after arrival", "after": {"kind": "arrive", "ship": "Alpha 1"},
         "expect": {"kind": "death", "ship": "Beta 2"}, "within": 30}
    assert _one(c)["verdict"] == "passed"
    never = {**c, "after": {"kind": "arrive", "ship": "Gamma 1"}}
    r = _one(never, stopped=True)
    assert r["verdict"] == "inconclusive" and "never happened" in r["why"]
    # QA CR67-2: "no further deaths within 10 s of Beta 2's" is not failed by Beta 2's own death
    deaths = [*RUN, _rec("death", 50, ship="Gamma 3"), _rec("mission_end", 60)]
    own = {"name": "no more", "after": {"kind": "death", "ship": "Beta 2"},
           "forbid": {"kind": "death"}, "within": 10}
    assert _one(own, records=deaths)["verdict"] == "passed"
    assert _one({**own, "within": 30}, records=deaths)["verdict"] == "failed"


def test_the_first_after_match_opens_the_window_and_the_first_hit_is_reported():
    recs = [_mission(), _rec("arrive", 10, ship="A"), _rec("death", 15, ship="X"),
            _rec("arrive", 20, ship="A"), _rec("death", 25, ship="X"), _rec("mission_end", 40)]
    c = {"name": "x", "after": {"kind": "arrive", "ship": "A"}, "expect": {"kind": "death"},
         "within": 8}
    r = _one(c, records=recs)
    assert (r["verdict"], r["at"]) == ("passed", 15), "from the first arrival, the first death"


def test_forbid_fails_when_seen_and_passes_only_once_the_window_closes():
    c = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    assert _one(c)["verdict"] == "inconclusive", "the run is still going"
    assert _one(c, records=[*RUN, _rec("mission_end", 40)])["verdict"] == "passed"
    bad = {"name": "Beta lives", "forbid": {"kind": "death", "ship": "Beta 2"}}
    assert (_one(bad)["verdict"], _one(bad)["at"]) == ("failed", 31)


def test_unless_seen_waives_only_inside_the_window():
    c = {"name": "x", "forbid": {"kind": "death", "ship": "Beta 2"},
         "unless_seen": {"kind": "goal", "name": "Destroy cargo"}}
    r = _one(c)
    assert (r["verdict"], r["at"]) == ("inconclusive", 30) and "unless_seen" in r["why"]
    # outside the window (before the after match, after its end): no waiver (TA67-11)
    recs = [_mission(), _rec("hud", 1, text="w"), _rec("arrive", 5, ship="A"),
            _rec("death", 8, ship="B"), _rec("hud", 30, text="w"), _rec("mission_end", 40)]
    c2 = {"name": "y", "after": {"kind": "arrive", "ship": "A"}, "forbid": {"kind": "death"},
          "within": 10, "unless_seen": {"kind": "hud", "text": "w"}}
    assert _one(c2, records=recs)["verdict"] == "failed"


def test_a_crash_never_decides_on_absence():
    # QA CR67-5/6, WP67-6, FRW67-4: stopped before the run's end reached the copy, unless a
    # clean stop followed a closing look that nothing later followed
    forbid = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    r = _ev([forbid], RUN, stopped=True)
    assert r["checks"][0]["verdict"] == "inconclusive" and r["crash_suspected"] is True
    looked = [*RUN, _rec("closing_look", 33, state="GS_STATE_GAME_PLAY", mission_time=33, i=5)]
    r = _ev([forbid], looked, stopped=True)
    assert r["checks"][0]["verdict"] == "passed" and r["crash_suspected"] is False
    assert r["final"] is True
    assert _one(forbid, looked, stopped=True, clean=False)["verdict"] == "inconclusive", \
        "a crash after the look"
    went_on = [*looked, _rec("arrive", 40, ship="Gamma 1", i=6)]
    assert _one(forbid, went_on, stopped=True)["verdict"] == "inconclusive", "the run went on"
    # mission_end reached the copy: complete to the end, whatever ended the engine after it
    ended = [*RUN, _rec("mission_end", 40, i=5)]
    assert _one(forbid, ended, stopped=True, clean=False)["verdict"] == "passed"
    seen = {"name": "y", "expect": {"kind": "death", "ship": "Beta 2"}}
    assert _one(seen, RUN, stopped=True, clean=False)["verdict"] == "passed", "seen is real"
    waivable = {**seen, "unless_seen": {"kind": "hud", "text": "x"}}
    assert _one(waivable, RUN, stopped=True, clean=False)["verdict"] == "inconclusive"



def test_losses_after_the_run_s_start_make_everything_inconclusive():
    # QA WP67-1: a later run's start may be among the lost records, so even a seen record may
    # belong to an older run
    ended = [*RUN, _rec("mission_end", 40, i=5)]
    seen = {"name": "y", "expect": {"kind": "death", "ship": "Beta 2"}}
    assert _one(seen, ended, losses=[3])["verdict"] == "inconclusive"
    assert _one(seen, ended, losses=[1])["verdict"] == "passed", "a loss up to the start only"



def test_only_the_current_run_counts():
    old = [_mission(epoch=0), _rec("death", 3, ship="Alpha 1"),
           _rec("hud", 100, text="x"), _rec("mission_end", 100), _mission(epoch=1),
           _rec("arrive", 2, ship="Alpha 1")]
    c = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    r = _ev([c], old)
    assert r["checks"][0]["verdict"] == "inconclusive", "the old run's end is not this run's"
    assert r["mission_end_seen"] is False
    fast = {"name": "x", "expect": {"kind": "arrive", "ship": "Nobody"}, "within": 20}
    assert _ev([fast], old)["checks"][0]["verdict"] == "inconclusive", \
        "the old run's 100 s does not close this run's window"


def test_a_log_with_no_run_judges_nothing():
    # QA CR67-1/CR67-4: never started, or its start was pushed out of the live log
    c = {"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    for recs in ([], RUN[1:]):
        r = _ev([c], recs, stopped=True)
        assert r["verdict"] == "inconclusive" and "no run" in r["checks"][0]["why"]


def test_a_record_without_a_mission_time_counts_only_where_its_time_does_not_matter():
    # QA WP67-5: in the run, so it counts with no window; with one it cannot be placed
    recs = [_mission(), _rec("death", None, ship="A"), _rec("hud", 9, text="x"),
            _rec("mission_end", 10)]
    c = {"name": "x", "forbid": {"kind": "death"}}
    assert _one(c, records=recs)["verdict"] == "failed"
    assert _one({**c, "within": 5}, records=recs)["verdict"] == "inconclusive"


def test_true_does_not_match_one_and_an_absent_field_matches_nothing():
    recs = [_mission(), _rec("message", 3, name="M", builtin=True), _rec("mission_end", 5)]
    one = {"name": "x", "expect": {"kind": "message", "builtin": 1}}
    assert _one(one, records=recs)["verdict"] == "failed"
    true = {"name": "y", "expect": {"kind": "message", "builtin": True}}
    assert _one(true, records=recs)["verdict"] == "passed"
    sender = {"name": "z", "expect": {"kind": "message", "sender": "Command"}}
    assert _one(sender, records=recs)["verdict"] == "failed"


def test_the_run_verdict_and_first_unmet():
    ok = {"name": "a", "expect": {"kind": "arrive", "ship": "Alpha 1"}}
    wait = {"name": "b", "expect": {"kind": "arrive", "ship": "Nobody"}}
    bad = {"name": "c", "forbid": {"kind": "arrive", "ship": "Alpha 1"}}
    r = _ev([ok])
    assert (r["verdict"], r["first_unmet"]) == ("passed", None)
    r = _ev([ok, wait])
    assert (r["verdict"], r["first_unmet"]) == ("inconclusive", "b")
    r = _ev([ok, wait, bad])
    assert (r["verdict"], r["first_unmet"]) == ("failed", "c"), "the first FAILED one (CR67-9)"


@pytest.mark.parametrize("bad, said", [
    ([], "non-empty"), ({"name": "x"}, "non-empty"), (["x"], '"name"'),
    ([{"expect": {"kind": "goal"}}], '"name"'),
    ([{"name": "", "expect": {"kind": "goal"}}], '"name"'),
    ([{"name": 5, "expect": {"kind": "goal"}}], '"name"'),
    ([{"name": "x"}], "exactly one"),
    ([{"name": "x", "expect": {"kind": "goal"}, "forbid": {"kind": "goal"}}], "exactly one"),
    ([{"name": "x", "expect": {"name": "no kind"}}], "kind"),
    ([{"name": "x", "expect": "goal"}], "kind"),
    ([{"name": "x", "after": "arrive", "expect": {"kind": "goal"}}], '"after"'),
    ([{"name": "x", "expect": {"kind": "deaths"}}], "no record kind"),
    ([{"name": "x", "forbid": {"kind": "death", "shp": "Alpha 1"}}], "no field 'shp'"),
    ([{"name": "x", "expect": {"kind": "goal", "name": ["a list"]}}], "holds string"),
    ([{"name": "x", "expect": {"kind": "goal", "name": None}}], "holds string"),
    ([{"name": "x", "expect": {"kind": "goal"}, "within": 0}], "within"),
    ([{"name": "x", "expect": {"kind": "goal"}, "within": -1}], "within"),
    ([{"name": "x", "expect": {"kind": "goal"}, "within": True}], "within"),
    ([{"name": "x", "expect": {"kind": "goal"}, "within": None}], "within"),
    ([{"name": "x", "expect": {"kind": "goal"}, "within": "10"}], "within"),
    ([{"name": "x", "expect": {"kind": "goal"}, "within": float("nan")}], "within"),
    ([{"name": "x", "expect": {"kind": "goal"}, "afer": {"kind": "arrive"}}], "unknown key"),
    # QA WP67-2: a value of a type the field never holds
    ([{"name": "x", "expect": {"kind": "event", "name": "E", "status": True}}], "holds true"),
    ([{"name": "x", "forbid": {"kind": "damage", "lethal": True}}], "holds number"),
    ([{"name": "x", "expect": {"kind": "goal", "status": "done"}}], "holds complete"),
    ([{"name": "x", "expect": {"kind": "goal", "first_look": False}}], "absent when false"),
    ([{"name": "x", "expect": {"kind": "campaign", "ships": "x"}}], "not matchable"),
    ([{"name": "x", "expect": {"kind": "death", "ship": 3}}], "holds string"),
])
def test_a_malformed_check_file_is_refused_with_its_reason(bad, said):
    with pytest.raises(HarnessError) as e:
        checks.validate(bad)
    assert e.value.code == EXIT_USAGE and said in e.value.message, e.value.message


def test_the_check_count_cap_is_exact():
    one = {"name": "a", "expect": {"kind": "goal"}}
    checks.validate([one] * checks.MAX_CHECKS)
    with pytest.raises(HarnessError):
        checks.validate([one] * (checks.MAX_CHECKS + 1))


def test_the_record_table_matches_what_the_bridge_logs():
    # QA CR67-3: a kind or field missing here would refuse a good check; one the bridge no
    # longer writes would read as never matched. Literal fields are read from the bridge.
    src = BRIDGE.read_text(encoding="utf-8")
    kinds = set(re.findall(r'H\.log_event\("([a-z_]+)"', src))
    assert kinds == set(checks.RECORD_FIELDS)
    seen: dict[str, set] = {k: set() for k in kinds}
    for m in re.finditer(r'H\.log_event\("([a-z_]+)",\s*\{([^{}]*)\}', src):
        seen[m.group(1)] |= set(re.findall(r"([A-Za-z_]\w*)\s*=(?!=)", m.group(2)))
    # the records built in a variable (QA WP67-3, FRW67-7), each read from the bridge's own code:
    # the literal tables assigned to `rec` and `rec.X = ...` in the region that builds them
    def built(start, stop):
        region = src[src.index(start):src.index(stop)]
        keys = set(re.findall(r"\brec\.(\w+)\s*=(?!=)", region))
        for lit in re.findall(r"\brec\s*=\s*\{([^{}]*)\}", region):
            keys |= set(re.findall(r"([A-Za-z_]\w*)\s*=(?!=)", lit))
        return keys
    looks = set(re.findall(r'poll_changes,\s*"(\w+)"|poll_changes\("(\w+)"', src))
    look_names = {n for pair in looks for n in pair if n}
    seen["goal"] |= built("local function poll_changes", 'H.log_event("goal", rec)') | look_names
    seen["event"] |= built('H.log_event("goal", rec)', 'H.log_event("event", rec)') | look_names
    seen["campaign"] |= built("local function log_campaign", 'log_campaign("briefing", rec)')
    at = src.index("{", src.index("if not w then"))
    seen["damage"] |= set(re.findall(r"\b([a-z_]+)\s*=(?!=)", src[at:src.index("}", at)]))
    seen["damage"] |= {"sec"}                                 # flush_damage's extra
    for k, fields in checks.RECORD_FIELDS.items():
        missing = seen[k] - set(fields)
        assert not missing, (k, missing)              # the bridge writes a field the table lacks


def _stub_pages(monkeypatch, pages, alive=False, asked=None):
    def events(sid, since, limit, kinds):
        if asked is not None:
            asked.append((since, limit, tuple(kinds)))
        return pages[since]
    monkeypatch.setattr(checks.observe, "events", events)
    monkeypatch.setattr(checks.session, "load",
                        lambda sid: SimpleNamespace(role=None, ended_by="stop",
                                                    status="stopped"))
    monkeypatch.setattr(checks.launcher, "alive", lambda sess: alive)


def _file(tmp_path, obj, name="c.json"):
    p = tmp_path / name
    p.write_text(json.dumps(obj), encoding="utf-8")
    return str(p)


def test_run_pages_through_the_log_for_the_kinds_it_needs(tmp_runtime, tmp_path, monkeypatch):
    path = _file(tmp_path, [{"name": "goal", "expect": {"kind": "goal", "status": "complete"}}])
    pages = {0: {"events": RUN[:2], "next": 2, "dropped": False},
             2: {"events": RUN[2:], "next": 4, "dropped": False},
             4: {"events": [], "next": 4, "dropped": False}}
    asked = []
    _stub_pages(monkeypatch, pages, asked=asked)
    r = checks.run("s123", path)
    assert [a[0] for a in asked] == [0, 2, 4] and r["id"] == "s123" and r["verdict"] == "passed"
    assert all(a[1] == observe._EVENTS_MAX for a in asked)
    assert asked[0][2] == ("bridge_fault", "closing_look", "events_unwatched", "final_look",
                           "goal", "mission", "mission_end")


def test_run_carries_dropped_from_any_page_and_asks_alive_first(tmp_runtime, tmp_path,
                                                               monkeypatch):
    path = _file(tmp_path, [{"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"}}])
    ended = [*RUN, _rec("mission_end", 40)]
    # live: page 2 lost records [2, first) = [2, 4), after the run's start (record 1)
    pages = {0: {"events": ended[:2], "next": 2, "dropped": False},
             2: {"events": ended[3:], "next": 5, "dropped": True, "first": 4},
             5: {"events": [], "next": 5, "dropped": False}}
    _stub_pages(monkeypatch, pages)
    assert checks.run("s1", path)["verdict"] == "inconclusive", "a later page's drop counts"
    # the disk copy names its highest missing number: before the start, nothing lost in the run
    pages = {0: {"events": ended, "next": 6, "dropped": True, "from_files": True, "gap_last": 0},
             6: {"events": [], "next": 6, "dropped": False, "from_files": True}}
    _stub_pages(monkeypatch, pages)
    assert checks.run("s1", path)["verdict"] == "passed", "a gap before the start (FRW67-2)"
    order = []
    monkeypatch.setattr(checks.launcher, "alive", lambda s: order.append("alive") or True)
    monkeypatch.setattr(checks, "_live_clock", lambda sess: order.append("clock") or None)
    real = checks._read_all
    monkeypatch.setattr(checks, "_read_all",
                        lambda sid, kinds: order.append("read") or real(sid, kinds))
    checks.run("s1", path)
    assert order == ["alive", "clock", "read"], "alive and the clock before the read (CR67-5)"


def test_the_read_stops_on_an_empty_page_or_a_cursor_that_stands(tmp_runtime, monkeypatch):
    _stub_pages(monkeypatch, {0: {"events": RUN, "next": 4}, 4: {"events": [], "next": 5}})
    assert len(checks._read_all("s1", ["goal"])[0]) == 4, "empty page ends it"
    _stub_pages(monkeypatch, {0: {"events": RUN, "next": 0}})
    assert len(checks._read_all("s1", ["goal"])[0]) == 4, "a cursor that does not move ends it"


def test_a_cursor_that_never_ends_is_a_failure_not_a_loop(tmp_runtime, monkeypatch):
    calls = []
    monkeypatch.setattr(checks.observe, "events", lambda sid, since, limit, kinds:
                        calls.append(since) or {"events": [RUN[0]], "next": since + 1})
    with pytest.raises(HarnessError) as e:
        checks._read_all("s1", ["goal"])
    assert e.value.code == EXIT_FAILED and len(calls) == checks._MAX_PAGES


def test_an_unreadable_or_oversized_file_is_a_usage_error(tmp_path):
    for path in (str(tmp_path / "missing.json"), str(tmp_path)):
        with pytest.raises(HarnessError) as e:
            checks.load(path)
        assert e.value.code == EXIT_USAGE
    bad = tmp_path / "bad.json"
    for text in ("{not json", '[{"name": "x", "expect": {"kind": "goal"}, "within": NaN}]'):
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(HarnessError) as e:
            checks.load(str(bad))
        assert e.value.code == EXIT_USAGE
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (checks.MAX_FILE_BYTES + 1))
    with pytest.raises(HarnessError) as e:
        checks.load(str(big))
    assert "over 1 MiB" in e.value.message


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
def test_a_fifo_is_refused_not_waited_on(tmp_path):
    fifo = tmp_path / "f.json"
    os.mkfifo(fifo)
    with pytest.raises(HarnessError) as e:
        checks.load(str(fifo))
    assert "not a regular file" in e.value.message


def test_a_bom_is_accepted(tmp_path):
    p = tmp_path / "bom.json"
    body = json.dumps([{"name": "a", "expect": {"kind": "goal"}}]).encode()
    p.write_bytes(b"\xef\xbb\xbf" + body)
    assert checks.load(str(p))[0]["name"] == "a"


def test_the_verb_is_registered_and_the_guide_hint_resolves():
    from fsoctl import guide  # noqa: PLC0415 - only this test needs it
    assert "checks" in cli.VERBS and "checks" in cli._VERB_MODULES
    text = (ROOT / "docs" / "AGENT-GUIDE.md").read_text(encoding="utf-8")
    assert guide.match(guide.sections(text), "checks") == "Judge a run with checks"


def test_a_live_clock_of_the_same_run_closes_a_quiet_window():
    # QA WP67-4: the kinds read never shows a quiet stretch's time
    c = {"name": "no deaths early", "forbid": {"kind": "death", "ship": "Alpha 1"}, "within": 30}
    quiet = RUN[:2]
    assert _one(c, quiet)["verdict"] == "inconclusive"
    assert _one(c, quiet, live=(0, 200.0))["verdict"] == "passed"
    assert _one(c, quiet, live=(1, 200.0))["verdict"] == "inconclusive", "another run's clock"


def test_the_reply_names_the_run_it_judged_and_says_when_it_is_final():
    # QA WP67-7, TA67-20
    r = _ev([{"name": "a", "expect": {"kind": "arrive", "ship": "Alpha 1"}}])
    assert r["run"] == {"mission": "sm1-01", "epoch": 0, "i": 1} and r["final"] is False
    r = _ev([{"name": "a", "expect": {"kind": "arrive", "ship": "Alpha 1"}}],
            [*RUN, _rec("mission_end", 40, i=5)])
    assert r["final"] is False, "live: later records can still change it (FRW67-5)"
    r = _ev([{"name": "a", "expect": {"kind": "goal", "name": "Nothing"}}], [], stopped=True)
    assert r["final"] is True, "stopped with its end recorded: nothing will change"


def test_a_standalone_is_refused(tmp_runtime, tmp_path, monkeypatch):
    # QA WP67-8: it runs no bridge frames
    path = _file(tmp_path, [{"name": "a", "expect": {"kind": "goal"}}])
    monkeypatch.setattr(checks.session, "load",
                        lambda sid: SimpleNamespace(role="standalone", ended_by=None))
    with pytest.raises(HarnessError) as e:
        checks.run("s1", path)
    assert "standalone" in e.value.message


def test_an_engine_that_ends_during_the_read_is_judged_as_stopped(tmp_runtime, tmp_path,
                                                                monkeypatch):
    # QA FRW67-1: events served the lagging disk copy, so the live clock must not close windows
    path = _file(tmp_path, [{"name": "no losses", "forbid": {"kind": "death", "ship": "Alpha 1"},
                             "within": 30}])
    pages = {0: {"events": RUN[:2], "next": 3, "dropped": False, "from_files": True},
             3: {"events": [], "next": 3, "from_files": True}}
    _stub_pages(monkeypatch, pages, alive=True)
    monkeypatch.setattr(checks, "_live_clock", lambda sess: (0, 200.0))
    r = checks.run("s1", path)
    assert r["engine_stopped"] is True and r["checks"][0]["verdict"] == "inconclusive", r


# ---- issue #83: nothing is decided by the absence of a record the session could not write ----
def _quiet(**cover):
    """A run with nothing in it, stopped cleanly after its closing look (no mission_end: that
    kind is judged here too). Read as stopped, every `forbid` passes and every `expect` fails."""
    return [_mission(**cover), _rec("goal", 30, name="G", status="complete", was="incomplete"),
            _rec("closing_look", 60, mission_time=60, state="GS_STATE_GAME_PLAY")]


def _both(kind, records, **fields):
    """The (forbid, expect) results for a matcher of `kind` over `records`, engine stopped."""
    m = {"kind": kind, **fields}
    return (_one({"name": "f", "forbid": m}, records, stopped=True),
            _one({"name": "e", "expect": m}, records, stopped=True))


def _verdicts(kind, records, **fields):
    forbid, expect = _both(kind, records, **fields)
    return forbid["verdict"], expect["verdict"]


DECIDED, UNKNOWN = ("passed", "failed"), ("inconclusive", "inconclusive")


@pytest.mark.parametrize("kind, hook", sorted(checks._HOOK_OF.items()))
def test_a_kind_whose_hook_is_not_installed_decides_nothing_by_its_absence(kind, hook):
    solo = {"builtin": False} if kind == "message" else {}
    assert _verdicts(kind, _quiet(), **solo) == DECIDED                        # the control
    for status in ("not in this build", "failed: addHook returned false"):
        forbid, expect = _both(kind, _quiet(hooks={**HOOKS, hook: status}), **solo)
        assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
        assert forbid["why"] == expect["why"] == (
            f"the session could not have recorded a {kind} record: the {hook} hook is not "
            f"installed ({status})")
    # a hook this bridge never heard of is not "installed" either
    forbid, _ = _both(kind, _quiet(hooks={h: s for h, s in HOOKS.items() if h != hook}), **solo)
    assert forbid["verdict"] == "inconclusive"
    assert forbid["why"].endswith(f"the {hook} hook is not installed (not known to its bridge)")


@pytest.mark.parametrize("where, hidden", [
    ("run", {"death", "damage", "player_lethal_hit", "message", "goal", "event", "collision",
             "state", "mission_end"}),
    ("On Ship Death Started", {"death"}),
    ("On Ship Damage", {"damage", "player_lethal_hit"}),
    ("On Mission About To End", {"mission_end", "damage"}),
    ("look", {"goal", "event"}),
    ("collision", {"collision"}),
    ("frame", {"goal", "event", "damage", "collision", "state"}),
    ("On Load Complete", set())])
def test_a_fault_of_the_bridge_leaves_what_it_writes_undecided(where, hidden):
    # issue #105 item 8: a caught error loses the record that was about to be written
    kinds = {"death", "damage", "player_lethal_hit", "message", "goal", "event", "collision",
             "state", "mission_end"}
    fault = _rec("bridge_fault", 31, where=where, error="boom at line 7")
    clean = _quiet()
    names = {"goal": {"name": "Other"}, "event": {"name": "E"}}
    for kind in kinds:
        fields = names.get(kind, {})
        assert _verdicts(kind, clean, **fields) == DECIDED, kind
        records = [clean[0], fault, *clean[1:]]
        want = UNKNOWN if kind in hidden else DECIDED
        assert _verdicts(kind, records, **fields) == want, (where, kind)
        if kind in hidden:
            why = _both(kind, records, **fields)[0]["why"]
            assert where in why and "boom at line 7" in why


def test_a_fault_changes_nothing_that_was_seen_or_in_another_run():
    fault = _rec("bridge_fault", 32, where="run", error="x")
    seen = {"name": "s", "expect": {"kind": "death", "ship": "Beta 2"}}
    assert _one(seen, records=[*RUN, fault])["verdict"] == "passed"
    missing = {"name": "m", "forbid": {"kind": "death", "ship": "Alpha 1"}}
    ended = [_rec("mission_end", 40), _rec("final_look", 40)]
    assert _one(missing, records=[*RUN, fault, *ended])["verdict"] == "inconclusive"
    assert _one(missing, records=[fault, *RUN, *ended])["verdict"] == "passed", "before this run"
    # an `after` that was seen may not have been the first
    late = {"name": "l", "after": {"kind": "arrive", "ship": "Alpha 1"}, "within": 10,
            "forbid": {"kind": "death", "ship": "Alpha 1"}}
    assert _one(late, records=[*RUN, *ended])["verdict"] == "passed"
    assert _one(late, records=[*RUN, fault, *ended])["verdict"] == "inconclusive"


def test_checks_always_reads_the_faults():
    assert "bridge_fault" in checks._kinds([{"name": "n", "expect": {"kind": "death"}}])


def test_the_places_checks_knows_are_the_ones_the_bridge_names():
    src = BRIDGE.read_text(encoding="utf-8")
    named = set(re.findall(r'H\.record_fault\("([^"]+)"', src))
    assert named == {"run", "frame", "look", "collision"}
    assert len(re.findall(r"H\.record_fault\(name, ", src)) == 1       # a hook's guard: its name


def test_every_record_kind_is_classified():
    # A kind is written from a hook (_HOOK_OF), can never be in the run judged (_OUTSIDE_RUN),
    # or is written by the bridge's own frames and commands. Listed here by name, so a new
    # kind has to be put somewhere: unlisted, it would count as "always recordable" unseen.
    own = {"bridge_fault", "campaign", "claims_reset", "closing_look", "collision", "event",
           "events_on_disk_full", "events_unwatched", "events_write_failed", "expired",
           "final_look", "goal", "hold_expired", "hold_released_by_time", "hold_released_late",
           "state", "trace_full", "trace_write_failed"}
    hooked, outside = set(checks._HOOK_OF), set(checks._OUTSIDE_RUN)
    assert not (own & hooked or own & outside or hooked & outside)
    assert own | hooked | outside == set(checks.RECORD_FIELDS)


def test_the_hook_table_covers_what_the_bridge_logs_from_hooks():
    # every hook named here is one the bridge subscribes to, and every kind it logs from inside
    # its hook table is in the table under that hook (lua_seeded apart: _OUTSIDE_RUN)
    src = BRIDGE.read_text(encoding="utf-8")
    block = src[src.index("H.HOOK_FNS = {"):src.index("-- hook name -> ")]
    subscribed = set(re.findall(r'^\t\["(On [^"]+)"\]\s*=', block, re.M))
    assert set(checks._HOOK_OF.values()) <= subscribed
    entries = re.split(r'^\t\["(On [^"]+)"\]\s*=', block, flags=re.M)[1:]
    for hook, body in zip(entries[::2], entries[1::2], strict=True):
        if hook in features.STANDALONE_HOOKS:
            continue             # only a standalone subscribes, and run() refuses its session
        for kind in re.findall(r'H\.log_event\("([a-z_]+)"', body):
            assert checks._HOOK_OF.get(kind) == hook, (kind, hook)
    # the kinds written by a function the table only names
    assert "on_ship_damage" in block and "H.reseed_lua" in block
    damage = src[src.index("local function on_ship_damage"):src.index("-- ---- the other hooks")]
    assert set(re.findall(r'H\.log_event\("([a-z_]+)"', damage)) == {"player_lethal_hit"}
    assert 'H.log_event("damage"' in src[src.index("local function flush_damage"):src.index(
        "local function on_ship_damage")]
    assert {k for k, h in checks._HOOK_OF.items() if h == "On Ship Damage"} == {
        "damage", "player_lethal_hit"}
    seeded = src[src.index("function H.reseed_lua"):src.index("H.HOOK_FNS = {")]
    assert 'H.log_event("lua_seeded"' in seeded and "lua_seeded" in checks._OUTSIDE_RUN


def test_the_role_rule_is_the_bridges():
    # one rule in two languages (the bridge refuses live, checks judges stopped logs): the two
    # names are read from the bridge's own H.damage_blind
    src = BRIDGE.read_text(encoding="utf-8")
    body = src[src.index("function H.damage_blind(mp)"):src.index("-- Split an error value")]
    line = next(ln for ln in body.splitlines() if "mp == nil" in ln)
    assert tuple(re.findall(r'mp == "([A-Z_]+)"', line)) == checks._TOLD_AS["damage"]
    assert checks._TOLD_AS["player_lethal_hit"] == checks._TOLD_AS["damage"]


@pytest.mark.parametrize("mp, seen", [("SINGLEPLAYER", True), ("MULTIPLAYER_MASTER", True),
                                      ("MULTIPLAYER_CLIENT", False), ("MULTIPLAYER_HOST", False),
                                      ("MULTIPLAYER_STANDALONE", False)])
def test_damage_is_recorded_only_where_the_engine_applies_it(mp, seen):
    for kind in ("damage", "player_lethal_hit"):
        forbid, expect = _both(kind, _quiet(mp=mp))
        assert (forbid["verdict"], expect["verdict"]) == (DECIDED if seen else UNKNOWN), kind
        if not seen:
            assert forbid["why"] == (
                f"the session could not have recorded a {kind} record: its part in the game is "
                f"{mp}, and the engine applies damage only in single player and on the machine "
                "that runs a multiplayer game (MULTIPLAYER_MASTER)")
    # the role hides damage, not a death or an arrival (measured on a client: section 32)
    assert _verdicts("death", _quiet(mp=mp)) == DECIDED
    assert _verdicts("arrive", _quiet(mp=mp)) == DECIDED


@pytest.mark.parametrize("mp", ["MULTIPLAYER_MASTER", "MULTIPLAYER_CLIENT", "MULTIPLAYER_HOST"])
def test_builtin_messages_reach_only_some_machines_of_a_multiplayer_game(mp):
    # the master forwards four builtin kinds and what is aimed at one player goes to that
    # player only (missionmessage.cpp, multiutil.cpp multi_message_should_broadcast); what
    # the mission sends goes to everyone
    for fields in ({}, {"builtin": True}, {"name": "Help"}):
        forbid, expect = _both("message", _quiet(mp=mp), **fields)
        assert (forbid["verdict"], expect["verdict"]) == UNKNOWN, fields
        assert mp in forbid["why"] and '"builtin": false' in forbid["why"]
    assert _verdicts("message", _quiet(mp=mp), builtin=False) == DECIDED
    assert _verdicts("message", _quiet(), builtin=True) == DECIDED          # single player
    assert _verdicts("hud", _quiet(mp=mp)) == DECIDED       # a HUD line is this machine's own


def test_a_record_that_was_seen_still_decides():
    recs = [_mission(mp="MULTIPLAYER_CLIENT"), _rec("damage", 5, target="Alpha 1", hull=3),
            _rec("mission_end", 60)]
    forbid, expect = _both("damage", recs, target="Alpha 1")
    assert (forbid["verdict"], forbid["why"]) == ("failed", "seen")
    assert (expect["verdict"], expect["why"]) == ("passed", "seen")
    # another target's absence is still not known
    forbid, expect = _both("damage", recs, target="Beta 1")
    assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
    assert "MULTIPLAYER_CLIENT" in forbid["why"] and forbid["at"] is None


@pytest.mark.parametrize("cover", [{}, {"hooks": "all", "mp": "SINGLEPLAYER"},
                                   {"hooks": None, "mp": "SINGLEPLAYER"},
                                   {"hooks": [], "mp": "SINGLEPLAYER"},
                                   {"hooks": ["On Ship Death Started"], "mp": "SINGLEPLAYER"},
                                   {"hooks": HOOKS}, {"hooks": HOOKS, "mp": 3},
                                   {"hooks": HOOKS, "mp": None}])
def test_a_run_whose_record_does_not_say_what_could_be_recorded(cover):
    # an older bridge's "mission" record, or one with a field of another type: a kind that
    # needs a hook decides nothing by absence (and nothing crashes); the kinds the bridge
    # writes from its own frames still do
    old = [_rec("mission", 0, **cover), _rec("closing_look", 60, mission_time=60, state="X")]
    forbid, expect = _both("death", old)
    assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
    assert forbid["why"] == checks._NO_COVER and "older bridge" in forbid["why"]
    assert _verdicts("goal", old) == DECIDED
    assert _verdicts("state", old) == DECIDED
    assert _verdicts("collision", old) == DECIDED


def test_event_states_are_judged_only_when_the_bridge_compared_them():
    assert _verdicts("event", _quiet(), status="true") == DECIDED
    forbid, expect = _both("event", _quiet(poll_events=False), status="true")
    assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
    assert "poll_events" in forbid["why"]
    # a record that does not say (an older bridge)
    old = [_rec("mission", 0, hooks=HOOKS, mp="SINGLEPLAYER"),
           _rec("closing_look", 60, mission_time=60, state="X")]
    forbid, _ = _both("event", old, status="true")
    assert (forbid["verdict"], forbid["why"]) == ("inconclusive", checks._NO_COVER)
    assert _verdicts("goal", old) == DECIDED            # goals are compared whatever the switch


def test_a_mission_that_ended_without_its_last_look_decides_no_goal_or_event():
    # a goal or event decided in the mission's last second is logged only by the final look
    # (On State End); the look leaves a record, so its absence after a mission_end is known
    ended = [_mission(), _rec("arrive", 5, ship="A"), _rec("mission_end", 60)]
    for kind in ("goal", "event"):
        forbid, expect = _both(kind, ended)
        assert (forbid["verdict"], expect["verdict"]) == UNKNOWN, kind
        assert "last look" in forbid["why"] and "On State End" not in forbid["why"]
        assert _verdicts(kind, [*ended, _rec("final_look", 60)]) == DECIDED
    # the hook's status is named when the record says why there was no look
    no_hook = [_mission(hooks={**HOOKS, "On State End": "not in this build"}), *ended[1:]]
    forbid, _ = _both("goal", no_hook)
    assert forbid["why"].endswith("(On State End: not in this build)")
    # other kinds do not wait for the look, and a seen goal still decides
    assert _verdicts("arrive", ended, ship="B") == DECIDED
    seen = [*ended[:2], _rec("goal", 50, name="G", status="complete", was="incomplete"), ended[2]]
    forbid, expect = _both("goal", seen, name="G")
    assert (forbid["verdict"], expect["verdict"]) == ("failed", "passed")
    # a run with no mission_end is the older rule's (stopped after a closing look: decided)
    assert _verdicts("goal", _quiet(), name="Other") == DECIDED


def test_a_waiver_or_a_window_start_that_could_not_be_recorded_decides_nothing():
    client = [_mission(mp="MULTIPLAYER_CLIENT"), _rec("arrive", 5, ship="A"),
              _rec("death", 9, ship="B"), _rec("mission_end", 60)]
    hit, dmg = {"kind": "death", "ship": "B"}, {"kind": "damage"}
    # seen, but the waiver may have happened unseen
    r = _one({"name": "c", "expect": hit, "unless_seen": dmg}, client)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"] and r["at"] == 9
    r = _one({"name": "c", "forbid": hit, "unless_seen": dmg}, client)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"]
    # the window opens at a record that may have happened unseen, and none was seen
    r = _one({"name": "c", "expect": hit, "after": dmg}, client)
    assert r == {"name": "c", "verdict": "inconclusive", "why": r["why"], "at": None}
    assert "MULTIPLAYER_CLIENT" in r["why"]
    # a waiver that WAS seen still waives, and says so
    seen = [*client[:1], _rec("damage", 3, target="B"), *client[1:]]
    r = _one({"name": "c", "expect": hit, "unless_seen": dmg}, seen)
    assert (r["verdict"], r["why"]) == ("inconclusive", '"unless_seen" happened')
    # and where everything can be recorded nothing changes
    master = [_mission(mp="MULTIPLAYER_MASTER"), *client[1:]]
    r = _one({"name": "c", "expect": hit, "unless_seen": dmg}, master)
    assert (r["verdict"], r["why"]) == ("passed", "seen")


def test_a_seen_window_start_and_a_seen_hit_decide_whatever_else_could_be_recorded():
    # an `after` that was seen, though more of its kind may have gone unseen: an earlier one
    # could only open the window sooner, so a hit after the seen one still decides. With a
    # `within` the window's END would move, and with no hit an earlier window might hold one.
    old = [_rec("mission", 0), _rec("arrive", 5, ship="A"), _rec("death", 9, ship="B"),
           _rec("closing_look", 60, mission_time=60, state="X")]
    arrive, goal, look = {"kind": "arrive", "ship": "A"}, {"kind": "goal"}, {"kind": "closing_look"}
    base = {"name": "c", "after": arrive}
    r = _one({**base, "expect": look}, old, stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("passed", "seen", 60)
    r = _one({**base, "forbid": look}, old, stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("failed", "seen", 60)
    r = _one({**base, "expect": look, "within": 100}, old, stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", checks._NO_COVER, None)
    r = _one({**base, "expect": goal}, old, stopped=True)          # no hit: an earlier window?
    assert (r["verdict"], r["why"]) == ("inconclusive", checks._NO_COVER)
    r = _one({"name": "c", "after": {"kind": "arrive", "ship": "Z"}, "expect": goal}, old,
             stopped=True)                                         # no `after` seen at all
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", checks._NO_COVER, None)
    # where the kind can be recorded, nothing seen is plainly "never happened"
    r = _one({"name": "c", "after": {"kind": "arrive", "ship": "Z"}, "expect": goal}, _quiet(),
             stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", '"after" never happened', None)


def test_which_reason_is_given_when_several_apply():
    # the waiver first (it undoes a verdict whatever was seen), then what was looked for, then
    # the window's start
    client = [_mission(mp="MULTIPLAYER_CLIENT", hooks={**HOOKS, "On Ship Arrive": "x"}),
              _rec("death", 9, ship="B"), _rec("mission_end", 60), _rec("final_look", 60)]
    dmg, arrive, death = {"kind": "damage"}, {"kind": "arrive"}, {"kind": "death", "ship": "Z"}
    r = _one({"name": "c", "expect": arrive, "unless_seen": dmg}, client)
    assert "damage record" in r["why"]
    r = _one({"name": "c", "expect": arrive, "after": {"kind": "death", "ship": "B"}}, client)
    assert "arrive record" in r["why"]
    # all three: nothing of `after` was seen, so its reason is the answer
    r = _one({"name": "c", "expect": death, "after": arrive, "unless_seen": dmg}, client)
    assert "arrive record" in r["why"] and r["at"] is None


def test_the_reason_comes_before_a_window_that_is_still_open():
    # waiting will not help: say so while the run is on
    live = [_mission(mp="MULTIPLAYER_CLIENT"), _rec("arrive", 5, ship="A")]
    r = _one({"name": "c", "forbid": {"kind": "damage"}}, live)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"]
    r = _one({"name": "c", "forbid": {"kind": "death"}}, live)
    assert r["why"] == "not seen yet; the window is still open"


@pytest.mark.parametrize("name", ["", "Kill (all) of them", 'Say "go"', "Wait!", "tab\there",
                                  "del\x7f", "x" * 32, "é" * 16, "\ud800" * 11])
def test_an_event_whose_name_the_bridge_cannot_read_decides_nothing(name):
    forbid, expect = _both("event", _quiet(), name=name, status="true")
    assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
    assert forbid["why"] == (f"the bridge cannot read the status of an event with the name "
                             f"{name!r} (it cannot go into a sexp), so it is never in the log")


@pytest.mark.parametrize("name", ["x" * 31, "é" * 15 + "e", "c1 \x85 control", "\ud800",
                                  "Wave 2"])
def test_an_event_name_the_bridge_reads_is_judged(name):
    # the bridge's own rule, not the stricter one for names fsoctl SENDS (C1 controls)
    assert _verdicts("event", _quiet(), name=name, status="true") == DECIDED


def test_the_name_rule_is_the_bridges():
    src = BRIDGE.read_text(encoding="utf-8")
    quoted = src[src.index("local function quoted(name)"):src.index("H.quoted = quoted")]
    assert """string.find(name, '[!"()%c]')""" in quoted and 'name == ""' in quoted
    assert "#name >= H.NAME_MAX_BYTES" in quoted
    assert f"H.NAME_MAX_BYTES = {game._NAME_MAX_BYTES}\n" in src
    # %c in the C locale: 0x00-0x1f and 0x7f
    assert game._BRIDGE_UNQUOTABLE.pattern == r'["!()\x00-\x1f\x7f]'


def test_the_name_rule_is_for_events_only():
    assert _verdicts("goal", _quiet(), name="Kill (all)") == DECIDED
    assert _verdicts("message", _quiet(), name="x" * 40, builtin=False) == DECIDED


def test_unnamed_events_are_judged_only_when_all_were_watched():
    assert _verdicts("event", _quiet(), status="false") == DECIDED
    # the run's own notice: some events could not be watched, so "no event did X" is not known
    note = _rec("events_unwatched", 0, count=2, name="Kill (all)",
                reason="name cannot be used in a sexp")
    recs = [*_quiet()[:1], note, *_quiet()[1:]]
    forbid, expect = _both("event", recs, status="false")
    assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
    assert forbid["why"] == ("2 event(s) of this mission could not be watched (the first: "
                             "'Kill (all)': name cannot be used in a sexp), so no record is not "
                             "no event")
    # a named, readable event is not one of them; nor is another kind touched by the notice
    assert _verdicts("event", recs, name="Wave 2", status="true") == DECIDED
    assert _verdicts("goal", recs, name="Other") == DECIDED
    # an earlier run's notice is not this run's
    assert _verdicts("event", [*recs, *_quiet()], status="false") == DECIDED


def test_events_that_share_a_name_decide_nothing_by_absence():
    # the engine answers for the first event of a name (whatever its case): the others are
    # never read, and the run's notice lists the shared names (retail SM1-01 has two)
    note = _rec("events_unwatched", 0, count=3, name="Protect Iota",
                names=["Protect Iota", "Return To Base"], reason="shares its name")
    recs = [*_quiet()[:1], note, *_quiet()[1:]]
    for name in ("Protect Iota", "return to base", "RETURN TO BASE"):
        forbid, expect = _both("event", recs, name=name, status="true")
        assert (forbid["verdict"], expect["verdict"]) == UNKNOWN, name
        assert forbid["why"] == (f"more than one event of this mission is named {name!r}, and "
                                 "the engine answers for the first only: the others are never "
                                 "in the log")
    assert _verdicts("event", recs, name="Wave 2", status="true") == DECIDED
    assert _verdicts("event", recs, name="Protect Iotá", status="true") == DECIDED   # ASCII only
    assert _verdicts("event", recs, status="true") == UNKNOWN            # no name: any event
    # a seen record of a shared name is the first event's, and decides
    seen = [*recs[:2], _rec("event", 20, name="Protect Iota", status="true", was="pending"),
            *recs[2:]]
    forbid, expect = _both("event", seen, name="Protect Iota", status="true")
    assert (forbid["verdict"], expect["verdict"]) == ("failed", "passed")
    # a list the bridge had to cut: a name not on it may still be shared
    cut = [*recs[:1], {**note, "more": True}, *recs[2:]]
    forbid, _ = _both("event", cut, name="Wave 2", status="true")
    assert forbid["verdict"] == "inconclusive" and "more shared names" in forbid["why"]
    # both notices in one run, and names of the wrong type, are read without a crash
    odd = [*recs[:2], _rec("events_unwatched", 0, count=1, name=None, names="x", reason=None),
           _rec("events_unwatched", 0, count=1, names=[3, None, "Twin"]), *recs[2:]]
    assert _verdicts("event", odd, name="twin", status="true") == UNKNOWN
    assert _verdicts("event", odd, name="Wave 2", status="true") == DECIDED


def test_the_notices_and_the_last_look_are_always_read():
    kinds = checks._kinds([{"name": "c", "expect": {"kind": "goal"}}])
    assert {"events_unwatched", "final_look"} <= set(kinds)


@pytest.mark.parametrize("kind, said", [("mission", "starts at its own"), ("lua_seeded", "load")])
def test_a_kind_that_is_never_inside_the_run_judged_is_refused(kind, said):
    # a run is judged from its "mission" record on, and lua_seeded is written at the load,
    # before it: a matcher of either kind could never match, in any position
    for key in ("expect", "forbid", "after", "unless_seen"):
        check = {"name": "c", "expect": {"kind": "goal"}, key: {"kind": kind}}
        if key == "forbid":
            del check["expect"]
        with pytest.raises(HarnessError) as e:
            checks.validate([check])
        assert e.value.code == EXIT_USAGE and said in e.value.message, key


# ---- lines older than issue #83 whose mutants survived the mutation run of that change ----------
def test_a_crash_leaves_a_seen_hit_standing_unless_a_lost_record_could_move_its_window():
    # the engine died without a mission_end (not clean): a seen hit decides when nothing lost
    # could change it; a waiver, or a window that starts at `after` AND has a length, could
    crashed = [_mission(), _rec("arrive", 5, ship="A"), _rec("death", 9, ship="B")]
    hit, arrive = {"kind": "death", "ship": "B"}, {"kind": "arrive", "ship": "A"}
    kw = {"stopped": True, "clean": False}
    assert _one({"name": "c", "expect": hit}, crashed, **kw)["why"] == "seen"
    assert _one({"name": "c", "expect": hit, "after": arrive}, crashed, **kw)["why"] == "seen"
    assert _one({"name": "c", "expect": hit, "within": 100}, crashed, **kw)["why"] == "seen"
    lost = "seen, but the log may be missing a record that changes the window"
    r = _one({"name": "c", "expect": hit, "after": arrive, "within": 100}, crashed, **kw)
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", lost, 9)
    r = _one({"name": "c", "expect": hit, "unless_seen": {"kind": "hud"}}, crashed, **kw)
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", lost, 9)


def test_an_untimed_match_counts_only_inside_the_window():
    # a matching record with no mission time BEFORE the window's start is not in the window:
    # the absence is decided, not "has no mission time to place it"
    recs = [_mission(), _rec("death", None, ship="B"), _rec("arrive", 5, ship="A"),
            _rec("mission_end", 60)]
    check = {"name": "c", "expect": {"kind": "death", "ship": "B"},
             "after": {"kind": "arrive", "ship": "A"}, "within": 100}
    r = _one(check, recs, stopped=True)
    assert (r["verdict"], r["why"]) == ("failed", "not seen")
    # inside a window with an end it cannot be placed, and that stops a verdict
    later = [recs[0], recs[2], recs[1], recs[3]]
    r = _one(check, later, stopped=True)
    assert (r["verdict"], r["why"]) == ("inconclusive",
                                        "a matching record has no mission time to place it")


def test_an_after_with_no_mission_time_cannot_start_a_window_of_fixed_length():
    recs = [_mission(), _rec("arrive", None, ship="A"), _rec("death", 9, ship="B"),
            _rec("mission_end", 60)]
    check = {"name": "c", "expect": {"kind": "death", "ship": "B"},
             "after": {"kind": "arrive", "ship": "A"}}
    r = _one({**check, "within": 100}, recs, stopped=True)
    assert r == {"name": "c", "verdict": "inconclusive", "at": None,
                 "why": '"after" has no mission time to start the window'}
    # with no length the record's place in the log is enough
    r = _one(check, recs, stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("passed", "seen", 9)


def test_a_run_whose_first_record_has_no_time_counts_its_window_from_zero():
    recs = [_mission(t=None), _rec("death", 5, ship="B"), _rec("mission_end", 60)]
    check = {"name": "c", "expect": {"kind": "death", "ship": "B"}}
    assert _one({**check, "within": 5}, recs, stopped=True)["verdict"] == "passed"
    assert _one({**check, "within": 4.5}, recs, stopped=True)["verdict"] == "failed"


# ---- what an agent reads, pinned whole (the mutation run after the first fix round) -------------
def test_the_reasons_are_given_whole():
    ended = [_mission(), _rec("mission_end", 60)]
    look = ("the mission ended and the log holds no record of the bridge's last look at goals "
            "and events, so one decided after its last once-a-second pass (the mission's last "
            "seconds; everything after the player's death) may be missing")
    assert _both("goal", ended)[0]["why"] == look
    # a record that does not name the hook, or whose hooks are not a table, adds nothing to it
    bare = {h: s for h, s in HOOKS.items() if h != "On State End"}
    assert _both("goal", [_mission(hooks=bare), ended[1]])[0]["why"] == look
    odd = _rec("mission", 0, hooks="all", mp="SINGLEPLAYER", poll_events=True)
    assert _both("goal", [odd, ended[1]])[0]["why"] == look
    failed = _mission(hooks={**HOOKS, "On State End": "failed: x"})
    assert _both("goal", [failed, ended[1]])[0]["why"] == look + " (On State End: failed: x)"
    assert _both("event", _quiet(poll_events=False), status="true")[0]["why"] == (
        "event states were not compared in this session (it was started without poll_events)")
    assert _both("message", _quiet(mp="MULTIPLAYER_CLIENT"))[0]["why"] == (
        "the session could not have recorded every message record: its part in the game is "
        "MULTIPLAYER_CLIENT, and in a multiplayer game a machine is sent only some builtin "
        'messages; those the mission sends ("builtin": false) go to every machine of a cooperative '
        "game, though one whose player is dead or has lost communications drops them")
    note = _rec("events_unwatched", 0, count=30, name="A", names=["A"], more=True, reason="r")
    cut = [_quiet()[0], note, *_quiet()[1:]]
    assert _both("event", cut, name="Wave 2", status="true")[0]["why"] == (
        "this mission has more shared names than its notice lists, so whether 'Wave 2' is one "
        "of them is not known")


def test_a_refused_matcher_names_its_check_and_says_what_the_record_holds():
    def refused(matcher):
        with pytest.raises(HarnessError) as e:
            checks.validate([{"name": "a", "expect": {"kind": "goal"}},
                             {"name": "b", "expect": matcher}])
        assert e.value.code == EXIT_USAGE
        return e.value.message
    assert refused({"kind": "mission"}).startswith(
        'check 1: "expect": a "mission" record starts a run')
    assert refused(5) == 'check 1: "expect" must be an object with a "kind"'
    assert refused({"kind": "nope"}) == (
        "check 1: \"expect\": no record kind 'nope' (events lists the kinds)")
    assert refused({"kind": "death", "nope": 1}) == (
        "check 1: \"expect\": a death record has no field 'nope' (it has killer, killer_kind, "
        "ship, weapon)")
    assert refused({"kind": "mission_end", "nope": 1}) == (
        "check 1: \"expect\": a mission_end record has no field 'nope' (it has none)")
    assert refused({"kind": "collision", "direction": 1}) == (
        "check 1: \"expect\": collision field 'direction' is not matchable (not a value)")
    assert refused({"kind": "goal", "status": "done"}) == (
        "check 1: \"expect\": goal field 'status' holds complete or failed or incomplete or "
        "unknown, not 'done'")


# ---- fix round 2 (the fix-round seat's findings on round 1) ------------------------------------
def test_a_waiver_seen_before_a_window_start_that_may_not_be_the_first_decides_nothing():
    # FR-1: an `after` that was seen but whose kind can go unseen (here a shared event name),
    # no `within`, a hit seen after it, and a waiver recorded BEFORE it. An earlier `after`
    # nobody saw would open the window before that waiver, which would then waive the check.
    note = _rec("events_unwatched", 0, count=1, name="Protect Iota", names=["Protect Iota"],
                reason="shares its name")
    run = [_mission(), note, _rec("depart", 30, ship="Iota 1", method="warp"),
           _rec("event", 45, name="Protect Iota", status="true", was="pending"),
           _rec("death", 50, ship="Alpha 2"), _rec("mission_end", 60), _rec("final_look", 60)]
    check = {"name": "c", "after": {"kind": "event", "name": "Protect Iota", "status": "true"},
             "unless_seen": {"kind": "depart", "ship": "Iota 1"}}
    hit = {"kind": "death", "ship": "Alpha 2"}
    for key in ("forbid", "expect"):
        r = _one({**check, key: hit}, run, stopped=True)
        assert r["verdict"] == "inconclusive" and "Protect Iota" in r["why"], key
        assert r["at"] is None
    # with no waiver seen before it, the seen `after` and the seen hit decide as in round 1
    later = [r for r in run if r.get("k") != "depart"]
    assert _one({**check, "forbid": hit}, later, stopped=True)["verdict"] == "failed"
    assert _one({**check, "expect": hit}, later, stopped=True)["verdict"] == "passed"
    # and where the `after` kind cannot go unseen, a waiver before the window is not in it
    sure = [_mission(), run[2], _rec("arrive", 45, ship="A"), *run[4:]]
    r = _one({"name": "c", "after": {"kind": "arrive", "ship": "A"}, "forbid": hit,
              "unless_seen": check["unless_seen"]}, sure, stopped=True)
    assert (r["verdict"], r["why"]) == ("failed", "seen")


def test_a_log_older_than_the_last_looks_record_says_so():
    # FR-6: a bridge older than this rule took its last look and wrote no record of it; the
    # reason is that the log cannot say, not that the look was missed
    old = [_rec("mission", 0), _rec("mission_end", 60)]
    forbid, expect = _both("goal", old)
    assert (forbid["verdict"], expect["verdict"]) == UNKNOWN
    assert forbid["why"] == checks._NO_COVER


def test_the_count_of_unwatched_events_is_of_every_notice():
    names = _rec("events_unwatched", 0, count=2, name="Kill (all)", reason="cannot be used")
    shared = _rec("events_unwatched", 0, count=3, name="Twin", names=["Twin"], reason="shares")
    recs = [_quiet()[0], names, shared, *_quiet()[1:]]
    why = _both("event", recs, status="true")[0]["why"]
    assert why.startswith("5 event(s) of this mission could not be watched (the first: "
                          "'Kill (all)': cannot be used)")
    # a count that is not a number is not added up
    odd = [recs[0], {**names, "count": "two"}, shared, *recs[3:]]
    assert _both("event", odd, status="true")[0]["why"].startswith("3 event(s)")


# ---- fix round 3 (the second fix-round seat and the whole-change seat) ---------------------------
def test_a_window_start_that_is_also_the_waiver_decides_nothing_when_it_may_not_be_the_first():
    # FS-1: the seen `after` record itself matches `unless_seen`. An earlier `after` nobody saw
    # (the second "Twin", never read) would open the window before it, and it would then waive.
    note = _rec("events_unwatched", 0, count=1, name="Twin", names=["Twin"], reason="shares")
    run = [_mission(), note, _rec("event", 45, name="Good", status="true", was="pending"),
           _rec("death", 50, ship="Alpha 2"), _rec("mission_end", 60), _rec("final_look", 60)]
    check = {"name": "c", "after": {"kind": "event", "status": "true"},
             "unless_seen": {"kind": "event", "name": "Good"}}
    hit = {"kind": "death", "ship": "Alpha 2"}
    for key in ("forbid", "expect"):
        r = _one({**check, key: hit}, run, stopped=True)
        assert r["verdict"] == "inconclusive" and r["why"].startswith("1 event(s)"), (key, r)
        assert r["at"] is None
    # the same when that record is the run's very first (the notice may come anywhere)
    first = [run[0], run[2], note, *run[3:]]
    r = _one({**check, "forbid": hit}, first, stopped=True)
    assert r["verdict"] == "inconclusive" and r["why"].startswith("1 event(s)"), r
    # and a waiver of another kind as the run's first record, before the seen `after`
    early = [run[0], _rec("depart", 30, ship="Iota 1", method="warp"), note, *run[2:]]
    r = _one({**check, "unless_seen": {"kind": "depart", "ship": "Iota 1"}, "forbid": hit},
             early, stopped=True)
    assert r["verdict"] == "inconclusive" and r["why"].startswith("1 event(s)"), r


def test_a_waiver_after_the_seen_window_start_waives_wherever_the_window_began():
    # FS-5: a waiver at 30 (before the seen `after`) and another at 47 (after it). The second
    # is in the window wherever it starts, so the certain answer is the waiver, with its time.
    note = _rec("events_unwatched", 0, count=1, name="Protect Iota", names=["Protect Iota"],
                reason="shares its name")
    run = [_mission(), note, _rec("depart", 30, ship="Iota 1", method="warp"),
           _rec("event", 45, name="Protect Iota", status="true", was="pending"),
           _rec("depart", 47, ship="Iota 1", method="warp"), _rec("death", 50, ship="Alpha 2"),
           _rec("mission_end", 60), _rec("final_look", 60)]
    check = {"name": "c", "after": {"kind": "event", "name": "Protect Iota", "status": "true"},
             "unless_seen": {"kind": "depart", "ship": "Iota 1"},
             "forbid": {"kind": "death", "ship": "Alpha 2"}}
    r = _one(check, run, stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", '"unless_seen" happened', 47)
    # only the one after it: the same answer (the search does not stop at the seen `after`)
    r = _one(check, [x for x in run if x.get("t") != 30], stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("inconclusive", '"unless_seen" happened', 47)


def test_a_missing_last_look_never_puts_a_seen_window_start_in_doubt():
    # WP-2, FS-4: with a mission_end and no final_look record, what may be missing came after
    # the bridge's last pass, so after every goal or event record that IS in the log. A seen
    # `after` is then the first, and seen records decide as they did before this rule.
    run = [_mission(), _rec("goal", 30, name="G", status="complete"),
           _rec("death", 40, ship="B"), _rec("mission_end", 600)]
    after = {"kind": "goal", "name": "G", "status": "complete"}
    death = {"kind": "death", "ship": "B"}
    r = _one({"name": "c", "after": after, "expect": death, "within": 30}, run, stopped=True)
    assert (r["verdict"], r["why"], r["at"]) == ("passed", "seen", 40)
    # no hit and no length: the death hook is installed, so "not seen" is an answer
    quiet = [x for x in run if x.get("k") != "death"]
    r = _one({"name": "c", "after": after, "expect": death}, quiet, stopped=True)
    assert (r["verdict"], r["why"]) == ("failed", "not seen")
    # a waiver recorded before the seen `after` is outside the window for certain
    waived = [run[0], _rec("depart", 10, ship="Iota 1", method="warp"), *run[1:]]
    r = _one({"name": "c", "after": after, "forbid": death,
              "unless_seen": {"kind": "depart", "ship": "Iota 1"}}, waived, stopped=True)
    assert (r["verdict"], r["why"]) == ("failed", "seen")
    # nothing of the `after` seen: it may have been decided after the last pass
    r = _one({"name": "c", "after": {"kind": "goal", "name": "H"}, "expect": death}, run,
             stopped=True)
    assert r["verdict"] == "inconclusive" and "last look" in r["why"], r
    # and what the check itself asks about may still be missing at the end
    r = _one({"name": "c", "after": after, "forbid": {"kind": "goal", "name": "H"}}, run,
             stopped=True)
    assert r["verdict"] == "inconclusive" and "last look" in r["why"], r


def test_a_count_that_is_true_or_false_is_not_added_up():
    # FS-6: Python counts True as 1
    notes = [_rec("events_unwatched", 0, count=True, name="A", reason="r"),
             _rec("events_unwatched", 0, count=2, name="B", names=["B"], reason="r")]
    recs = [_quiet()[0], *notes, *_quiet()[1:]]
    assert _both("event", recs, status="true")[0]["why"].startswith("2 event(s)")
