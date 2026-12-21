"""Issue #67: check verdicts over a session's event log (fsoctl/checks.py). Nothing here starts an
engine: evaluate() takes records, and run() reads them through observe.events, stubbed."""
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from fsoctl import checks, cli, observe
from fsoctl.errors import EXIT_FAILED, EXIT_USAGE, HarnessError

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = ROOT / "fsoctl" / "bridge" / "fso_harness_bridge" / "data" / "scripts" / "fsoharness.lua"


def _rec(k, t, **fields):
    """An event record as the bridge writes it (i and f left out: checks never read them)."""
    return {"k": k, "t": t, **fields}


# Every optional hook installed, as a current single-player build reports them (issue #83).
HOOKS = {h: "installed" for h in (
    "On Load Complete", "On Ship Damage", "On Ship Death Started", "On Ship Arrive",
    "On Ship Depart", "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
    "On Mission About To End", "On State End")}


def _mission(t=0, **fields):
    """A run's "mission" record from a session that could record everything, unless `fields`
    says otherwise (hooks, mp)."""
    return _rec("mission", t, **{"hooks": HOOKS, "mp": "SINGLEPLAYER", **fields})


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
    ended = [*RUN, _rec("mission_end", 40)]
    assert _one(missing, records=ended)["verdict"] == "failed", "the run is over"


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
    assert asked[0][2] == ("closing_look", "events_unwatched", "goal", "mission", "mission_end")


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


@pytest.mark.parametrize("kind, hook", sorted(checks._HOOK_OF.items()))
def test_a_kind_whose_hook_is_not_installed_decides_nothing_by_its_absence(kind, hook):
    forbid, expect = _both(kind, _quiet())
    assert (forbid["verdict"], expect["verdict"]) == ("passed", "failed")       # the control
    for status in ("not in this build", "failed: addHook returned false"):
        forbid, expect = _both(kind, _quiet(hooks={**HOOKS, hook: status}))
        assert (forbid["verdict"], expect["verdict"]) == ("inconclusive", "inconclusive")
        assert hook in forbid["why"] and status in forbid["why"] and forbid["why"] == expect["why"]
    # a hook this bridge never heard of is not "installed" either
    forbid, _ = _both(kind, _quiet(hooks={h: s for h, s in HOOKS.items() if h != hook}))
    assert forbid["verdict"] == "inconclusive" and hook in forbid["why"]


def test_the_hook_table_covers_what_the_bridge_logs_from_hooks():
    # every hook named here is one the bridge subscribes to, and every kind it logs from inside
    # its hook table is in the table under that hook: a record kind moved to a hook, or a hook
    # renamed, fails here and not as a false verdict
    src = BRIDGE.read_text(encoding="utf-8")
    block = src[src.index("H.HOOK_FNS = {"):src.index("-- hook name -> ")]
    subscribed = set(re.findall(r'^\t\["(On [^"]+)"\]\s*=', block, re.M))
    assert set(checks._HOOK_OF.values()) <= subscribed
    entries = re.split(r'^\t\["(On [^"]+)"\]\s*=', block, flags=re.M)[1:]
    for hook, body in zip(entries[::2], entries[1::2], strict=True):
        for kind in re.findall(r'H\.log_event\("([a-z_]+)"', body):
            assert checks._HOOK_OF.get(kind) == hook, (kind, hook)
    # the three written by a function the table only names
    assert "on_ship_damage" in block and "H.reseed_lua" in block
    damage = src[src.index("local function on_ship_damage"):src.index("-- ---- the other hooks")]
    assert set(re.findall(r'H\.log_event\("([a-z_]+)"', damage)) == {"player_lethal_hit"}
    assert 'H.log_event("damage"' in src[src.index("local function flush_damage"):src.index(
        "local function on_ship_damage")]
    assert {k for k, h in checks._HOOK_OF.items() if h == "On Ship Damage"} == {
        "damage", "player_lethal_hit"}
    assert {k for k, h in checks._HOOK_OF.items() if h == "On Load Complete"} == {"lua_seeded"}


@pytest.mark.parametrize("mp, seen", [("SINGLEPLAYER", True), ("MULTIPLAYER_MASTER", True),
                                      ("MULTIPLAYER_CLIENT", False), ("MULTIPLAYER_HOST", False),
                                      ("MULTIPLAYER_STANDALONE", False), (None, False)])
def test_damage_is_recorded_only_where_the_engine_applies_it(mp, seen):
    for kind in ("damage", "player_lethal_hit"):
        forbid, expect = _both(kind, _quiet(mp=mp))
        want = ("passed", "failed") if seen else ("inconclusive", "inconclusive")
        assert (forbid["verdict"], expect["verdict"]) == want, kind
        if mp is None:
            assert "older bridge" in forbid["why"]
        elif not seen:
            assert mp in forbid["why"] and "MULTIPLAYER_MASTER" in forbid["why"]
    # the role hides damage only: a death is told to every machine
    if mp is not None:
        forbid, _ = _both("death", _quiet(mp=mp))
        assert forbid["verdict"] == "passed"


def test_a_record_that_was_seen_still_decides():
    recs = [_mission(mp="MULTIPLAYER_CLIENT"), _rec("damage", 5, target="Alpha 1", hull=3),
            _rec("mission_end", 60)]
    forbid, expect = _both("damage", recs, target="Alpha 1")
    assert (forbid["verdict"], forbid["why"]) == ("failed", "seen")
    assert (expect["verdict"], expect["why"]) == ("passed", "seen")
    # another target's absence is still not known
    forbid, expect = _both("damage", recs, target="Beta 1")
    assert (forbid["verdict"], expect["verdict"]) == ("inconclusive", "inconclusive")


def test_a_run_whose_record_does_not_say_what_could_be_recorded():
    # an older bridge's "mission" record: kinds that need a hook decide nothing by absence, the
    # kinds the bridge writes from its own frames still do
    for old in ([_rec("mission", 0), _rec("mission_end", 60)],
                [_rec("mission", 0, hooks="all"), _rec("mission_end", 60)]):
        forbid, expect = _both("death", old)
        assert (forbid["verdict"], expect["verdict"]) == ("inconclusive", "inconclusive")
        assert "older bridge" in forbid["why"]
        forbid, expect = _both("goal", old)
        assert (forbid["verdict"], expect["verdict"]) == ("passed", "failed")
        forbid, expect = _both("state", old)
        assert (forbid["verdict"], expect["verdict"]) == ("passed", "failed")


def test_a_waiver_or_a_window_start_that_could_not_be_recorded_decides_nothing():
    client = [_mission(mp="MULTIPLAYER_CLIENT"), _rec("arrive", 5, ship="A"),
              _rec("death", 9, ship="B"), _rec("mission_end", 60)]
    hit, dmg = {"kind": "death", "ship": "B"}, {"kind": "damage"}
    # seen, but the waiver may have happened unseen
    r = _one({"name": "c", "expect": hit, "unless_seen": dmg}, client)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"] and r["at"] == 9
    r = _one({"name": "c", "forbid": hit, "unless_seen": dmg}, client)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"]
    # the window opens at a record that may have happened unseen
    r = _one({"name": "c", "expect": hit, "after": dmg}, client)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"]
    # a waiver that WAS seen still waives, and says so
    seen = [*client[:1], _rec("damage", 3, target="B"), *client[1:]]
    r = _one({"name": "c", "expect": hit, "unless_seen": dmg}, seen)
    assert (r["verdict"], r["why"]) == ("inconclusive", '"unless_seen" happened')
    # and where everything can be recorded nothing changes
    master = [_mission(mp="MULTIPLAYER_MASTER"), *client[1:]]
    r = _one({"name": "c", "expect": hit, "unless_seen": dmg}, master)
    assert (r["verdict"], r["why"]) == ("passed", "seen")


def test_the_reason_comes_before_a_window_that_is_still_open():
    # waiting will not help: say so while the run is on
    live = [_mission(mp="MULTIPLAYER_CLIENT"), _rec("arrive", 5, ship="A")]
    r = _one({"name": "c", "forbid": {"kind": "damage"}}, live)
    assert r["verdict"] == "inconclusive" and "MULTIPLAYER_CLIENT" in r["why"]
    r = _one({"name": "c", "forbid": {"kind": "death"}}, live)
    assert r["why"] == "not seen yet; the window is still open"


@pytest.mark.parametrize("name", ["", "Kill (all) of them", 'Say "go"', "Wait!", "tab\there",
                                  "x" * 32, "é" * 16])
def test_an_event_whose_name_the_bridge_cannot_read_decides_nothing(name):
    forbid, expect = _both("event", _quiet(), name=name, status="true")
    assert (forbid["verdict"], expect["verdict"]) == ("inconclusive", "inconclusive")
    assert "name" in forbid["why"]


def test_a_readable_event_name_is_judged_and_unnamed_events_only_when_all_were_watched():
    forbid, expect = _both("event", _quiet(), name="x" * 31, status="true")
    assert (forbid["verdict"], expect["verdict"]) == ("passed", "failed")
    forbid, expect = _both("event", _quiet(), status="false")
    assert (forbid["verdict"], expect["verdict"]) == ("passed", "failed")
    # the run's own notice: some events could not be watched, so "no event did X" is not known
    recs = [*_quiet()[:1], _rec("events_unwatched", 0, count=2, name="Kill (all)",
                                reason="name cannot be used in a sexp"), *_quiet()[1:]]
    forbid, expect = _both("event", recs, status="false")
    assert (forbid["verdict"], expect["verdict"]) == ("inconclusive", "inconclusive")
    assert "2 event" in forbid["why"] and "Kill (all)" in forbid["why"]
    # a named, readable event is not one of them
    forbid, expect = _both("event", recs, name="Wave 2", status="true")
    assert (forbid["verdict"], expect["verdict"]) == ("passed", "failed")
    # an earlier run's notice is not this run's
    forbid, _ = _both("event", [*recs, *_quiet()], status="false")
    assert forbid["verdict"] == "passed"


def test_the_unwatched_notice_is_always_read():
    assert "events_unwatched" in checks._kinds([{"name": "c", "expect": {"kind": "goal"}}])
