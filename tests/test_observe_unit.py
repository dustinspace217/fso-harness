"""Observation verbs, reply stamps, held commands, replay alignment and trace comparison
(2026-12-05).

What these pin: a held command carries its hold and gets a longer timeout; every journal entry
records when it ran; replay holds gameplay actions until their recorded mission time (a keyboard
action behind a held sync); wait_for waits in the bridge when the bridge has `wait` and cancels
it on a timeout; advance and the read verbs check their arguments before the bridge sees them;
diverge finds the first second two traces differ.
"""
import json
import re
import subprocess

from pathlib import Path

import pytest

from fsoctl import channel, checks, cli, features, game, launcher, observe, paths, record, session
from fsoctl.errors import EXIT_NOT_FOUND, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from fsoctl.platform import safefs
from tests.fake_bridge import FakeBridge

GP = "GS_STATE_GAME_PLAY"


def _s(**kw):
    base = dict(kind="game", binary="/bin/true", fs2path="/tmp", mods=["MVPS"], mission="m.fs2",
                renderer="opengl", width=800, height=600,
                switches={"skip_movies": True, "pilot_mode": "create", "pilot_name": "P",
                          "seed": 5, "observe": 1},
                allow_eval=False, extra_args=[])
    base.update(kw)
    return session.new_session(**base)


def _channel_file(sess, name: str, text: str) -> None:
    """Write a file into the session's bridge channel folder, as the bridge would."""
    d = session.prefs_dir(sess) / paths.CHANNEL_REL
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")


def _heartbeat(sess, **hb) -> None:
    _channel_file(sess, "ready.json", json.dumps(hb))


# ---- channel: holds and stamps ----------------------------------------------------------------

def test_holding_puts_the_hold_on_the_envelope_and_grows_the_timeout(tmp_runtime, monkeypatch):
    s = _s()
    ch = channel.Channel(s)
    budgets = []
    real = ch._exchange
    monkeypatch.setattr(ch, "_exchange", lambda seq, cmd, args, timeout, alive:
                        budgets.append(timeout) or real(seq, cmd, args, timeout, alive))
    with FakeBridge(ch.dir) as fb:
        with channel.holding({"t": 12.5, "epoch": 0}, 40):
            ch.send("sexp", {"expr": "( true )"}, timeout=5)
        ch.send("sexp", {"expr": "( true )"}, timeout=5)
    # deadline_sec: the grown timeout plus 30 s, after which the bridge drops it (QA FR1-5)
    assert fb.envelopes[0]["hold"] == {"t": 12.5, "epoch": 0, "deadline_sec": 75.0}
    assert "hold" not in fb.envelopes[1]                   # the hold ends with the block
    assert budgets == [45, 5]


def test_the_reply_stamp_goes_into_the_journal(tmp_runtime):
    s = _s()
    ch = channel.Channel(s)
    with FakeBridge(ch.dir, state=GP):
        ch.send("sexp", {"expr": "( true )"})
        ch.send("events", {})                              # a read: never journaled
    entries = record.load(s.id)
    assert [e["kind"] for e in entries] == ["sexp"]
    assert entries[0]["at"]["state"] == GP and isinstance(entries[0]["at"]["frame"], int)
    assert ch.last_at["state"] == GP


def test_input_actions_carry_an_approximate_stamp(tmp_runtime):
    s = _s()
    _heartbeat(s, state=GP, gameplay_frames=40, mission_time=3.5)
    record.append(s, "keys", {"keys": ["Return"]})
    assert record.load(s.id)[0]["at"] == {"frame": 40, "t": 3.5, "state": GP, "approx": True,
                                          "dialog": False}
    _heartbeat(s, state=GP, frame=3)                       # an older bridge: no gameplay count
    record.append(s, "keys", {"keys": ["Return"]})
    assert "at" not in record.load(s.id)[1]
    # under a popup (still GAME_PLAY) in the mission's second run: both must reach replay
    _heartbeat(s, state=GP, gameplay_frames=41, mission_time=4.0, popup="Warp out?", run_epoch=1,
               run_frames=6)
    record.append(s, "click", {"x": 1, "y": 1})
    at = record.load(s.id)[2]["at"]
    assert at["dialog"] is True and at["epoch"] == 1
    assert at["run_frame"] == 6                     # frames since its run began (FR6-2)


# ---- replay alignment -------------------------------------------------------------------------

def test_hold_for_each_alignment(tmp_runtime):
    s = _s()
    _heartbeat(s, state=GP, gameplay_frames=100, mission_time=10.0)
    ent = {"at": {"frame": 160, "t": 14.0, "state": GP, "epoch": 1}}
    assert record._hold_for(s, ent, "wall") is None
    assert record._hold_for(s, ent, "time") == ({"t": 14.0, "epoch": 1}, 4 * 10 + 30)
    assert record._hold_for(s, ent, "frame") == ({"frame": 160, "epoch": 1}, 60 / 5 + 30)
    # Taken outside normal gameplay, or never stamped: no hold (the bridge holds on gameplay only).
    assert record._hold_for(s, {"at": {**ent["at"], "state": "GS_STATE_MAIN_MENU"}}, "time") is None
    assert record._hold_for(s, {"t": 1.0}, "time") is None
    # Already past the stamp: no wait beyond the slack.
    assert record._hold_for(s, {"at": {"t": 5.0, "state": GP}}, "time") == ({"t": 5.0}, 30)
    # Taken under a popup (the answer to it, stamped exactly): held for a popup frame only, since
    # its popup can come later in a replay (CR-1, FR2-2)
    pop = {"at": {**ent["at"], "dialog": True}}
    assert record._hold_for(s, pop, "time") == ({"dialog": True, "epoch": 1}, 4 * 10 + 30)
    # an entry from a later run than the heartbeat's is sized from that run's start (FR6-3)
    _heartbeat(s, state=GP, gameplay_frames=100, mission_time=10.0, run_epoch=1)
    later = {"at": {"frame": 160, "t": 14.0, "state": GP, "epoch": 2}}
    assert record._hold_for(s, later, "time") == ({"t": 14.0, "epoch": 2}, 14 * 10 + 30)
    later_f = {"at": {"frame": 900, "run_frame": 25, "t": 14.0, "state": GP, "epoch": 2}}
    _heartbeat(s, state=GP, gameplay_frames=800, mission_time=10.0, run_epoch=1, run_frames=700)
    assert record._hold_for(s, later_f, "frame") == ({"run_frame": 25, "epoch": 2}, 25 / 5 + 30)
    # a key or click stamped from the heartbeat keeps its time too: its flag can be stale (FR1-7)
    key = {"at": {**ent["at"], "dialog": True, "approx": True}}
    assert record._hold_for(s, key, "time") == ({"dialog": True, "t": 14.0, "epoch": 1},
                                                4 * 10 + 30)


def test_a_replayed_advance_gets_the_budget_advance_itself_uses():
    # QA CR-4: an until-only advance was re-sent with a flat 30 s and timed out
    assert record._reissue_timeout("advance", {"seconds": 5}) == 80
    assert record._reissue_timeout("advance", {"until": {"kind": "goal"}}) == \
        observe.ADVANCE_UNTIL_ONLY_SEC + 30
    assert record._reissue_timeout("sexp", {"expr": "( true )"}) == 30
    assert record._reissue_timeout("pilot", {"seconds": 45}) == 480   # WP-1: a long flight
    # recorded with its own deadline (its caller's timeout + 30): wait that timeout again (FR1-2)
    assert record._reissue_timeout("advance", {"until": {"kind": "goal"}, "deadline_sec": 3030}) \
        == 3000


def test_replay_holds_gameplay_actions_and_syncs_before_input(tmp_runtime, monkeypatch):
    src, new = _s(), _s()
    for kind, args, at in [
            ("click", {"x": 1, "y": 2}, None),
            ("sexp", {"expr": "( true )"}, {"frame": 30, "t": 12.0, "state": GP, "epoch": 0}),
            ("keys", {"keys": ["a"]}, {"frame": 40, "t": 13.0, "state": GP, "approx": True})]:
        record.write(src, record.entry(src, kind, args), "ok", at=at)
    monkeypatch.setattr(launcher, "launch",
                        lambda req: {"id": new.id, "repeatability": {"level": "seeded"},
                                     "warnings": ["seed 7 was not passed"]})
    monkeypatch.setattr(record, "_wait_state", lambda sess, want: None)
    issued = []

    def held():
        h = channel._HOLD.get()
        return h and h[0]

    monkeypatch.setattr(record, "_issue", lambda sid, kind, args: issued.append((kind, held())))
    monkeypatch.setattr(game, "call", lambda sid, cmd, args=None, timeout=10:
                        issued.append((cmd, held())))
    def broken(*_a):
        raise HarnessError(EXIT_REFUSED, "log broken")
    monkeypatch.setattr(observe, "events", broken)
    r = record.replay(src.id, speed=1000)
    assert r["repeatability"] == {"level": "seeded"}         # the replay's own run (FR9-4)
    assert r["warnings"] == ["seed 7 was not passed"]      # and what its launch said (#31)
    assert r["released_late"] is None and "log broken" in r["released_late_unread"]      # #105
    assert (r["held"], r["align"], r["replayed"]) == (2, "time", 3)
    assert issued == [("click", None), ("sexp", {"t": 12.0, "epoch": 0}),
                      ("sync", {"t": 13.0}), ("keys", None)]
    issued.clear()
    r = record.replay(src.id, speed=1000, align="wall")
    assert (r["held"], r["released_late"]) == (0, []) and "released_late_unread" not in r
    assert all(h is None for _, h in issued)


def test_replay_refuses_an_unknown_alignment():
    with pytest.raises(HarnessError) as e:
        record.check_align("beat")
    assert e.value.code == EXIT_USAGE


# ---- wait_for in the bridge -------------------------------------------------------------------

@pytest.fixture
def obs(tmp_runtime, monkeypatch):
    """A running game session whose bridge calls are recorded and answered from `answers`
    (an exception in the list is raised instead)."""
    s = _s()
    def require_running(sid):
        assert sid == s.id, f"called with session {sid!r}"   # kills id-dropping mutants
        return s
    monkeypatch.setattr(game.launcher, "require_running", require_running)
    monkeypatch.setattr(game.launcher, "alive", lambda sess: True)
    sent, answers, reaped = [], [], []

    def fake_call(sid, cmd, args=None, timeout=None):
        sent.append((cmd, args, timeout))
        a = answers.pop(0) if answers else {}
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(game, "call", fake_call)
    # a late reply is read (and removed) or not there: either way it is no longer left behind
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: reaped.append(seq) and None)
    return s, sent, answers, reaped


def _timeout(fate="taken_unknown"):
    return HarnessError(EXIT_TIMEOUT, "no reply", "h", details={"seq": 9, "fate": fate})


def test_wait_for_waits_in_the_bridge(obs):
    s, sent, answers, _ = obs
    answers.append({"met": True, "detail": 12.0, "frame": 40, "t": 12.0})
    r = game.wait_for(s.id, "mission_time", 12.0, timeout=20)
    assert (r["met"], r["frame"], r["mission_time"]) == (True, 40, 12.0)
    assert sent == [("wait", {"kind": "mission_time", "value": 12.0, "deadline_sec": 50.0}, 20)]


@pytest.mark.parametrize("first", [
    HarnessError(EXIT_REFUSED, "unknown command wait", "see `fsoctl --help`"),
    {"echo": {}}])                                         # a reply without "met"
def test_wait_for_polls_when_the_bridge_has_no_wait(obs, first):
    s, sent, answers, _ = obs
    answers += [first, {"met": True, "detail": "x"}]
    assert game.wait_for(s.id, "state", GP, timeout=5)["detail"] == "x"
    assert [c for c, _, _ in sent] == ["wait", "check"]


def test_wait_for_polls_for_a_session_without_the_commands(obs, monkeypatch):
    s, sent, answers, _ = obs
    s.switches = {}
    answers.append({"met": True, "detail": "x"})
    game.wait_for(s.id, "state", GP, timeout=5)
    assert [c for c, _, _ in sent] == ["check"]


def test_a_timed_out_wait_is_cancelled_and_reaped(obs):
    s, sent, answers, reaped = obs
    answers += [_timeout(), {"cancelled": True, "last": 11.5}]
    with pytest.raises(HarnessError) as e:
        game.wait_for(s.id, "mission_time", 99.0, timeout=3)
    assert e.value.code == EXIT_TIMEOUT
    assert "not met in 3s" in e.value.message and "11.5" in e.value.message
    # a cancelled wait gets no reply, so none is waited for (QA WP-4)
    assert sent[1] == ("wait_cancel", {"seq": 9}, 5) and reaped == []


def test_a_withdrawn_wait_needs_no_cancel(obs):
    s, sent, answers, reaped = obs
    answers.append(_timeout("withdrawn"))
    with pytest.raises(HarnessError):
        game.wait_for(s.id, "mission_time", 99.0, timeout=3)
    assert [c for c, _, _ in sent] == ["wait"] and reaped == []


# ---- observe verbs ----------------------------------------------------------------------------

def test_verbs_refuse_a_session_without_the_commands(obs):
    s, sent, _, _ = obs
    s.switches = {}
    for verb in (lambda: observe.events(s.id), lambda: observe.sitrep(s.id),
                 lambda: observe.summary(s.id), lambda: observe.damage(s.id),
                 lambda: observe.advance(s.id, observe.Advance(seconds=1))):
        with pytest.raises(HarnessError) as e:
            verb()
        assert e.value.code == EXIT_REFUSED and "launch it again" in e.value.hint
    assert sent == []


def test_read_verbs_pass_their_arguments(obs):
    s, sent, _, _ = obs
    observe.events(s.id, since=12, limit=5, kinds=["death"])
    observe.damage(s.id, target="Alpha 1", limit=3)
    observe.sitrep(s.id, radius=900, limit=2)
    assert [(c, a) for c, a, _ in sent] == [
        ("events", {"since": 12, "limit": 5, "kinds": ["death"]}),
        ("damage", {"limit": 3, "target": "Alpha 1"}),
        ("sitrep", {"radius": 900, "limit": 2})]


def test_sitrep_protect_names_the_ship_and_needs_a_bridge_that_knows_it(obs):
    # issue #96; an older bridge ignores the argument, and its answer would read as "no threats"
    s, sent, answers, _ = obs
    answers += [{"protect": {"name": "Iota 1"}}, {"player": None}]
    assert observe.sitrep(s.id, protect="Iota 1")["protect"] == {"name": "Iota 1"}
    assert sent[0][1] == {"radius": 5000.0, "limit": 8, "protect": "Iota 1"}
    with pytest.raises(HarnessError, match="does not know") as e:
        observe.sitrep(s.id, protect="Iota 1")
    assert e.value.code == EXIT_REFUSED
    answers.append({"protect": {}})
    cli.VERBS["sitrep"][2](cli.build_parser().parse_args(["sitrep", s.id, "--protect", "Iota 2"]))
    assert sent[-1][1]["protect"] == "Iota 2"
    for limit in (1, observe._SITREP_MAX):               # both ends are allowed
        observe.sitrep(s.id, radius=0.5, limit=limit)
        assert sent[-1][1]["limit"] == limit


@pytest.mark.parametrize("call", [lambda sid: observe.events(sid, since=-1),
                                  lambda sid: observe.events(sid, limit=0),
                                  lambda sid: observe.damage(sid, limit=501),
                                  lambda sid: observe.sitrep(sid, radius=0),
                                  lambda sid: observe.sitrep(sid, limit=0),
                                  lambda sid: observe.sitrep(sid, limit=observe._SITREP_MAX + 1)])
def test_read_verbs_refuse_bad_ranges(obs, call):
    s, sent, _, _ = obs
    with pytest.raises(HarnessError) as e:
        call(s.id)
    assert e.value.code == EXIT_USAGE and sent == []


def test_the_budget_advance_picks_is_always_one_it_would_accept(obs):
    # the cap on an explicit timeout and the default budget come from one function: whatever
    # advance() sends for the longest run, check_advance takes as an explicit timeout. As two
    # copies of the formula, a changed default left the cap behind (review of PR #101, RA-1).
    s, sent, _, _ = obs
    observe.advance(s.id, observe.Advance(seconds=observe._ADVANCE_MAX_SEC))
    budget = sent[-1][2]
    assert budget == observe._ADVANCE_TIMEOUT_MAX
    longest = observe.Advance(seconds=observe._ADVANCE_MAX_SEC, timeout=budget)
    assert observe.check_advance(longest) is None
    with pytest.raises(HarnessError):
        observe.check_advance(observe.Advance(seconds=observe._ADVANCE_MAX_SEC, timeout=budget + 1))


def test_advance_sends_its_request_with_a_matching_timeout(obs):
    s, sent, _, _ = obs
    observe.advance(s.id, observe.Advance(seconds=5, interrupts=["death:Alpha 2", "player_hit"],
                                          pause_after=False))
    # deadline_sec: the bridge's own bound, past the caller's timeout (QA CR-5/TA-6/SL-11)
    assert sent[-1] == ("advance", {"pause_after": False, "seconds": 5, "deadline_sec": 110.0,
                                    "interrupts": ["death:Alpha 2", "player_hit"]}, 80)
    observe.advance(s.id, observe.Advance(until_kind="mission_time", until_value="30"))
    assert sent[-1] == ("advance", {"pause_after": True, "interrupts": [], "deadline_sec": 630.0,
                                    "until": {"kind": "mission_time", "value": 30.0}}, 600)
    observe.advance(s.id, observe.Advance(until_kind="collision", until_value="x"))
    assert sent[-1][1]["until"] == {"kind": "collision", "value": "now"}   # no counter sent


@pytest.mark.parametrize("req, code", [
    (observe.Advance(), EXIT_USAGE),
    (observe.Advance(seconds=0), EXIT_USAGE),
    (observe.Advance(seconds=3601), EXIT_USAGE),
    (observe.Advance(seconds=1, interrupts=["bogus"]), EXIT_USAGE),
    (observe.Advance(seconds=1, interrupts=["death:"]), EXIT_USAGE),
    (observe.Advance(seconds=1, interrupts=["player_hull_below:x"]), EXIT_USAGE),
    (observe.Advance(until_kind="log", until_value="x"), EXIT_USAGE),
    (observe.Advance(until_kind="nope", until_value="x"), EXIT_USAGE),
    (observe.Advance(until_kind="mission_time", until_value="soon"), EXIT_USAGE),
    (observe.Advance(until_kind="destroyed", until_value='Alpha" 1'), EXIT_REFUSED)])
def test_advance_refuses_bad_requests_before_the_bridge(obs, req, code):
    s, sent, _, _ = obs
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, req)
    assert e.value.code == code and sent == []


def test_advance_is_refused_in_multiplayer(obs):
    s, sent, _, _ = obs
    s.role = "host"
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1))
    assert e.value.code == EXIT_REFUSED and sent == []


def test_a_timed_out_advance_is_cancelled_and_reaped(obs, monkeypatch):
    s, sent, answers, reaped = obs
    answers += [_timeout(), {"cancelled": True}]
    taken = []
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: taken.append((seq, within)) and None)
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert e.value.code == EXIT_TIMEOUT and "cancelled" in e.value.message
    assert sent[1] == ("advance_cancel", {"seq": 9}, 5)
    assert taken == [(9, observe._CANCEL_REAP_SEC)] and reaped == []


# ---- diverge ----------------------------------------------------------------------------------

def _cp(k, h, ships, epoch=0, mission="m.fs2"):
    return {"k": k, "t": float(k), "f": k * 60, "epoch": epoch, "mission": mission, "n": len(ships),
            "h": h, "ships": ships}


def _trace(sess, chunks):
    for i, cps in enumerate(chunks):
        _channel_file(sess, f"trace-{i:04d}.txt",
                      "".join(json.dumps(c) + "\n" for c in cps))


def test_read_trace_reads_chunks_in_order_and_skips_junk(tmp_runtime):
    s = _s()
    _trace(s, [[_cp(1, "a", {})], [_cp(2, "b", {})]])
    _channel_file(s, "trace-0001.txt", json.dumps(_cp(2, "b", {})) + "\nnot json\n{\"k\": \"x\"}\n")
    _channel_file(s, "trace-0003.txt", json.dumps(_cp(9, "z", {})) + "\n")   # after a gap
    assert [c["k"] for c in observe.read_trace(s.id)] == [1, 2]


def test_first_divergence_names_the_second_and_the_ships():
    a = [_cp(1, "x", {"A": "1", "B": "1"}), _cp(2, "y", {"A": "1", "B": "2"}),
         _cp(3, "z", {"A": "1", "C": "1"})]
    b = [_cp(1, "x", {"A": "1", "B": "1"}), _cp(2, "q", {"A": "1", "B": "3"}),
         _cp(3, "w", {"A": "1", "D": "1"})]
    r = observe.first_divergence(a, b)
    assert r["diverged"] is True and r["same_until"] == {"epoch": 0, "second": 1}
    assert r["first"]["second"] == 2 and r["first"]["ships_differ"] == ["B"]
    assert r["first"]["goals_or_mission_differ"] is False      # a ship differs: say so
    assert r["first"]["only_in_a_total"] == 0 and r["first"]["only_in_b_total"] == 0
    assert r["checkpoints"] == {"a": 3, "b": 3, "common": 3}
    assert observe.first_divergence(a, a)["diverged"] is False
    assert observe.first_divergence(a, [])["diverged"] is None      # nothing to compare


def test_a_second_only_one_run_recorded_ends_same_until_and_is_named():
    # b has no checkpoint for second 2 (a lost write): the runs were never compared there
    a = [_cp(1, "x", {}), _cp(2, "y", {}), _cp(3, "z", {})]
    b = [_cp(1, "x", {}), _cp(3, "z", {})]
    r = observe.first_divergence(a, b)
    assert r["diverged"] is False and r["same_until"] == {"epoch": 0, "second": 1}
    assert r["first_unpaired"] == {"epoch": 0, "second": 2, "only_in": "a"}
    # one run restarted (a second run epoch) and the other did not
    restarted = [_cp(1, "x", {}, epoch=0), _cp(1, "x", {}, epoch=1)]
    r = observe.first_divergence(restarted, [_cp(1, "x", {}, epoch=0)])
    assert r["first_unpaired"] == {"epoch": 1, "second": 1, "only_in": "a"}
    assert r["same_until"] == {"epoch": 0, "second": 1}
    # a difference after the gap is still found
    later = observe.first_divergence(a, [_cp(1, "x", {}), _cp(3, "other", {})])
    assert later["diverged"] is True and later["first"]["second"] == 3
    assert later["same_until"] == {"epoch": 0, "second": 1}
    assert observe.first_divergence(a, a)["first_unpaired"] is None
    # the hole is in b's record of the same run: named as b's
    r = observe.first_divergence(b, a)
    assert r["first_unpaired"] == {"epoch": 0, "second": 2, "only_in": "b"}
    # two holes: the earliest is the one named
    r = observe.first_divergence([*a, _cp(4, "w", {}), _cp(5, "v", {})],
                                 [_cp(1, "x", {}), _cp(3, "z", {}), _cp(5, "v", {})])
    assert r["first_unpaired"]["second"] == 2 and r["same_until"]["second"] == 1
    # a second before the first common one AND a hole after it: the hole is the one named,
    # because it is where "the same until" stops
    r = observe.first_divergence([_cp(0, "s", {}), *a, _cp(4, "w", {})],
                                 [_cp(1, "x", {}), _cp(2, "y", {}), _cp(4, "w", {})])
    assert r["same_until"] == {"epoch": 0, "second": 2}
    assert r["first_unpaired"] == {"epoch": 0, "second": 3, "only_in": "a"}


def test_seconds_only_one_run_has_outside_the_compared_stretch_do_not_shorten_it():
    a = [_cp(0, "s", {}), _cp(1, "x", {}), _cp(2, "y", {})]
    b = [_cp(1, "x", {}), _cp(2, "y", {}), _cp(3, "z", {})]
    # a began recording a second earlier and b ran a second longer: both are named or ignored,
    # and the two seconds both have still count as an unbroken match
    r = observe.first_divergence(a, b)
    assert r["diverged"] is False and r["same_until"] == {"epoch": 0, "second": 2}
    assert r["first_unpaired"] == {"epoch": 0, "second": 0, "only_in": "a"}
    # nothing in common: nothing compared, and the earliest second is still named
    r = observe.first_divergence([_cp(1, "x", {})], [_cp(2, "x", {})])
    assert r["diverged"] is None and r["same_until"] is None
    assert r["first_unpaired"] == {"epoch": 0, "second": 1, "only_in": "a"}
    r = observe.first_divergence([], [_cp(2, "x", {})])
    assert r["first_unpaired"] == {"epoch": 0, "second": 2, "only_in": "b"}
    # a difference found first does not hide a second only one run has after it
    r = observe.first_divergence([_cp(1, "x", {}), _cp(2, "y", {})], [_cp(1, "other", {})])
    assert r["diverged"] is True and r["first_unpaired"]["second"] == 2


def test_first_divergence_aligns_by_run_and_second():
    a = [_cp(1, "x", {}, epoch=0), _cp(1, "y", {"A": "1"}, epoch=1)]
    b = [_cp(1, "x", {}, epoch=0), _cp(1, "y", {"A": "1"}, epoch=1)]
    assert observe.first_divergence(a, b)["diverged"] is False
    c = [_cp(1, "x", {}, epoch=0), _cp(1, "y2", {"A": "1", "B": "1"}, epoch=1)]
    first = observe.first_divergence(a, c)["first"]
    assert (first["epoch"], first["only_in_b"]) == (1, ["B"])
    assert (first["only_in_a_total"], first["only_in_b_total"]) == (0, 1)
    assert first["goals_or_mission_differ"] is False          # a ship more is not a goal change
    d = [_cp(1, "x", {}, epoch=0, mission="other.fs2")]
    assert observe.first_divergence(a, d)["first"]["goals_or_mission_differ"] is True


def test_diverge_reads_both_sessions_and_warns_on_seeds(tmp_runtime):
    a, b = _s(), _s()
    _trace(a, [[_cp(1, "x", {"A": "1"})]])
    _trace(b, [[_cp(1, "x", {"A": "1"})]])
    r = observe.diverge(a.id, b.id)
    assert r["diverged"] is False and r["seeds"] == {"a": 5, "b": 5} and "warning" not in r
    c = _s(switches={"seed": 6, "observe": 1})
    _trace(c, [[_cp(1, "x", {"A": "1"})]])
    assert "different seeds" in observe.diverge(a.id, c.id)["warning"]


def test_diverge_has_a_running_session_write_its_waiting_checkpoints_first(tmp_runtime,
                                                                            monkeypatch):
    # issue #14 QA XFK-2: the trace files lag a running session by up to a real second
    a, b = _s(), _s()
    _trace(a, [[_cp(1, "x", {"A": "1"})]])
    _trace(b, [[_cp(1, "x", {"A": "1"})]])
    asked = []
    monkeypatch.setattr(observe.launcher, "alive", lambda s: s.id == a.id)
    monkeypatch.setattr(observe.channel.Channel, "heartbeat", lambda self: {"age_sec": 0.1})
    monkeypatch.setattr(observe.game, "call",
                        lambda sid, cmd, args, timeout: asked.append((sid, cmd, timeout)) or {})
    observe.diverge(a.id, b.id)
    assert asked == [(a.id, "trace_status", observe._WRITE_WAIT)], "only the running one"

    def gone(sid, cmd, args, timeout):
        raise HarnessError(EXIT_TIMEOUT, "no answer", "x")
    monkeypatch.setattr(observe.game, "call", gone)
    assert observe.diverge(a.id, b.id)["diverged"] is False, "a silent bridge is read as it is"
    # a stale heartbeat (loading, hung) is not asked at all (QA FR14-3)
    asked.clear()
    monkeypatch.setattr(observe.game, "call",
                        lambda sid, cmd, args, timeout: asked.append(sid) or {})
    monkeypatch.setattr(observe.channel.Channel, "heartbeat",
                        lambda self: {"age_sec": observe.channel.STALE_SEC + 1})
    observe.diverge(a.id, b.id)
    assert asked == []
    # a scope query that times out is not a failed diverge (QA WP14-4)

    def slow(s):
        raise observe.subprocess.TimeoutExpired("systemctl", 10)
    monkeypatch.setattr(observe.launcher, "alive", slow)
    assert observe.diverge(a.id, b.id)["diverged"] is False


def test_diverge_says_when_runs_without_a_fixed_step_cannot_be_compared_exactly(tmp_runtime,
                                                                               monkeypatch):
    # QA #2: two seed-4242 runs sampled 26 ms apart "differed" at second 2 from timing alone
    a, b = _s(), _s()
    _trace(a, [[{**_cp(2, "x", {"A": "1"}), "t": 2.036}]])
    _trace(b, [[{**_cp(2, "y", {"A": "2"}), "t": 2.010}]])
    r = observe.diverge(a.id, b.id)
    assert r["comparable"] is False and "fixed_dt" in r["comparable_note"]
    assert r["first"]["sample_skew_sec"] == 0.026
    assert (r["first"]["epoch"], r["first"]["second"]) == (0, 2)
    fixed = {"extra_args": ["-headless", "-fixed_dt", "0.016"]}
    c, d = _s(**fixed), _s(**fixed)
    _trace(c, [[_cp(2, "x", {"A": "1"})]])
    _trace(d, [[_cp(2, "y", {"A": "2"})]])
    monkeypatch.setattr(launcher.features, "of", lambda binary: {
        "flags": {"-headless": True, "-fixed_dt": True, "-seed": True}, "hooks": []})
    r2 = observe.diverge(c.id, d.id)
    assert r2["comparable"] is True and "comparable_note" not in r2
    # the same step written differently is the same step; a different step is not (FR3-5)
    e = _s(extra_args=["-headless", "-fixed_dt", "0.0160"])
    _trace(e, [[_cp(2, "y", {"A": "2"})]])
    assert observe.diverge(c.id, e.id)["comparable"] is True
    f = _s(extra_args=["-headless", "-fixed_dt", "0.02"])
    _trace(f, [[_cp(2, "y", {"A": "2"})]])
    r3 = observe.diverge(c.id, f.id)
    assert r3["comparable"] is False and "not the same one" in r3["comparable_note"]
    g = _s(extra_args=["-headless", "-fixed_dt"])               # no step given (FR4-4)
    _trace(g, [[_cp(2, "y", {"A": "2"})]])
    r4 = observe.diverge(c.id, g.id)
    assert r4["comparable"] is False and "without a numeric step" in r4["comparable_note"]


@pytest.mark.symlinks
def test_a_linked_trace_file_is_refused(tmp_runtime, tmp_path):
    s = _s()
    _channel_file(s, "placeholder", "")
    victim = tmp_path / "victim"
    victim.write_text("{}\n", encoding="utf-8")
    (session.prefs_dir(s) / paths.CHANNEL_REL / "trace-0000.txt").symlink_to(victim)
    with pytest.raises(HarnessError) as e:
        observe.read_trace(s.id)
    assert e.value.code == EXIT_REFUSED


def test_compare_gets_the_trace_or_an_error_never_a_raise(tmp_runtime):
    r = observe.trace_diff_or_error("s00000000", "s11111111")
    assert "no session" in r["error"]
    with pytest.raises(HarnessError) as e:
        observe.diverge("s00000000", "s11111111")
    assert e.value.code == EXIT_NOT_FOUND


# ---- the damage wait's condition (game.damage_condition) --------------------------------------

@pytest.mark.parametrize("value, want", [
    ("any", {}),
    ("", {}),
    ("target=Alpha 1", {"target": "Alpha 1"}),
    ("target=Alpha 1, attacker=Mara 1,lethal=1", {"target": "Alpha 1", "attacker": "Mara 1",
                                                   "lethal": True}),
    ("LETHAL=0", {"lethal": False}),
])
def test_damage_condition_parses_filters_and_sends_no_counter(value, want):
    # no "since": the bridge counts from its own last hit when it takes the command, so a
    # replayed command never carries the recording session's count (QA CR-4/SL-2)
    assert game.damage_condition(value) == want


@pytest.mark.parametrize("value", ["target", "colour=red", "target=", "lethal=yes"])
def test_damage_condition_refuses_malformed_filters(value):
    with pytest.raises(HarnessError) as e:
        game.damage_condition(value)
    assert e.value.code == EXIT_USAGE


def test_damage_condition_keeps_sexp_characters_in_names():
    # a name is compared in the bridge, never put in a sexp
    assert game.damage_condition("target=A;x")["target"] == "A;x"


# ---- the event log's on-disk copy (observe.events_from_files) -------------------------------

def test_events_of_a_stopped_session_come_from_the_bridge_files(tmp_runtime, monkeypatch):
    s = _s()
    recs = [{"i": n, "k": "death" if n % 2 else "message", "t": n} for n in range(1, 8)]
    _channel_file(s, "events-0000.txt", "".join(json.dumps(r) + "\n" for r in recs[:4]))
    _channel_file(s, "events-0001.txt", "not json\n" + "".join(json.dumps(r) + "\n"
                                                             for r in recs[4:]))
    _channel_file(s, "events-0003.txt", json.dumps({"i": 99, "k": "x"}) + "\n")  # after a gap
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    r = observe.events(s.id, since=3, limit=3)
    assert [e["i"] for e in r["events"]] == [3, 4, 5]
    assert r["next"] == 6 and r["first"] == 1 and r["from_files"] is True
    r = observe.events(s.id, since=r["next"], limit=50, kinds=["death"])
    assert [e["i"] for e in r["events"]] == [7] and r["next"] == 8


def test_events_of_a_stopped_session_with_no_files_is_empty(tmp_runtime, monkeypatch):
    s = _s()
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    r = observe.events(s.id)
    # next 1, as the live log answers for an empty log (QA TA-15)
    assert r["events"] == [] and r["next"] == 1 and r["from_files"] is True


def test_events_of_a_stopped_session_without_an_on_disk_log_say_so(tmp_runtime, monkeypatch):
    s = _s(switches={"seed": 5})                         # launched by an fsoctl with no event log
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    with pytest.raises(HarnessError) as e:
        observe.events(s.id)
    assert e.value.code == EXIT_REFUSED and "no event log on disk" in e.value.message


@pytest.mark.symlinks
def test_a_linked_events_file_is_refused(tmp_runtime, tmp_path, monkeypatch):
    # QA TA-18: the engine writes this folder, so a link there is refused like a trace link
    s = _s()
    _channel_file(s, "placeholder", "")
    victim = tmp_path / "victim"
    victim.write_text('{"i": 1, "k": "x"}\n', encoding="utf-8")
    (session.prefs_dir(s) / paths.CHANNEL_REL / "events-0000.txt").symlink_to(victim)
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    with pytest.raises(HarnessError) as e:
        observe.events(s.id)
    assert e.value.code == EXIT_REFUSED


def test_a_damage_wait_sends_its_filters_to_the_bridge(obs):
    # QA MU-13: wait_for must send the parsed filters, not drop them
    s, sent, answers, _ = obs
    answers.append({"met": True, "detail": {}, "frame": 1, "t": 1.0})
    game.wait_for(s.id, "damage", "target=Alpha 1,lethal=1", timeout=5)
    assert sent[0][0] == "wait" and sent[0][1]["value"] == {"target": "Alpha 1", "lethal": True}


def test_events_from_files_reports_the_oldest_record_and_skips_malformed_ones(tmp_runtime,
                                                                               monkeypatch):
    # QA MU-2 (re-run): `first` and the skip of a record with no integer index were unpinned
    s = _s()
    good = [{"i": n, "k": "message"} for n in (5, 6, 7)]
    _channel_file(s, "events-0000.txt", json.dumps({"i": "x", "k": "bad"}) + "\n"
                  + json.dumps({"i": True, "k": "bad"}) + "\n"
                  + "".join(json.dumps(r) + "\n" for r in good))
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    r = observe.events(s.id, 0, 50)
    assert [e["i"] for e in r["events"]] == [5, 6, 7] and r["first"] == 5 and r["next"] == 8
    # records 1 to 4 never reached the disk: a reader asking from the start is told so, one
    # asking from record 5 on has lost nothing
    assert r["dropped"] is True and observe.events(s.id, 5, 50)["dropped"] is False


@pytest.mark.parametrize("kind", [["death"], {}, 3, None])
def test_a_record_whose_kind_is_no_text_is_skipped_and_counts_as_missing(tmp_runtime, monkeypatch,
                                                                         kind):
    # issue #93: a build under test writes this file; a list there was a TypeError
    s = _s()
    _channel_file(s, "events-0000.txt", "".join(json.dumps(r) + "\n" for r in (
        {"i": 1, "k": "mission"}, {"i": 2, "k": kind}, {"i": 3, "k": "death"})))
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    r = observe.events(s.id, 0, 50, kinds=("death",))
    assert [e["i"] for e in r["events"]] == [3] and r["dropped"] is True


def test_a_stopped_sessions_reply_says_every_fault_so_far(tmp_runtime, monkeypatch):
    # issue #105: asked for deaths only, a reader saw none and nothing of the fault. Whatever the
    # cursor and the run: a place says its fault once a run, and a read can go on into the next
    # (QA WP-1, FR-1)
    s = _s()
    run = {"k": "mission", "hooks": {}, "mp": "SINGLEPLAYER", "poll_events": True}
    log = [{"k": "bridge_fault", "where": "timer", "error": "menu"}, run,
           {"k": "bridge_fault", "where": "On Ship Death Started", "error": "boom"},
           {"k": "hud"}, run, {"k": "hud"}, {"k": "bridge_fault", "where": "look", "error": "x"}]
    _channel_file(s, "events-0000.txt", "".join(
        json.dumps({"i": n, "t": n, **r}) + "\n" for n, r in enumerate(log, 1)))
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    everything = {"timer": "menu", "On Ship Death Started": "boom", "look": "x"}
    for since in (0, 4, 6, 8):
        r = observe.events(s.id, since, 50, kinds=["death"])
        assert (r["events"], r["bridge_faults"]) == ([], everything), since
        assert "cover" not in r and "faults" not in r
    r = observe.events(s.id, 0, 1, kinds=["hud"])
    assert r["next"] == 5 and "look" not in r["bridge_faults"], "nothing of what lies past the page"


def test_a_stopped_session_without_a_fault_says_none(tmp_runtime, monkeypatch):
    s = _s()
    _channel_file(s, "events-0000.txt", json.dumps({"i": 1, "t": 1, "k": "hud"}) + "\n")
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    r = observe.events(s.id)
    assert "bridge_faults" not in r and "faults" not in r


def test_a_live_reply_says_the_bridges_faults(obs):
    s, _, answers, _ = obs
    answers.append({"events": [], "cover": {"hooks": {}, "faults": {"look": "x"}}})
    assert observe.events(s.id)["bridge_faults"] == {"look": "x"}
    answers.append({"events": [], "cover": {"hooks": {}}})
    assert "bridge_faults" not in observe.events(s.id)


def test_a_refused_bridge_wait_is_raised_not_turned_into_polling(obs):
    # QA MU-40: only "unknown command wait" (an older bridge) falls back to polling
    s, sent, answers, _ = obs
    answers.append(HarnessError(EXIT_REFUSED, "no event named Nope", "list events"))
    with pytest.raises(HarnessError) as e:
        game.wait_for(s.id, "event_true", "Nope", timeout=5)
    assert e.value.code == EXIT_REFUSED and "Nope" in e.value.message
    assert [c[0] for c in sent] == ["wait"]                 # no check polls after the refusal


def test_replay_lists_the_holds_the_bridge_released_off_their_moment(monkeypatch):
    # QA MU-37: the kinds asked for and the fields kept
    asked = []

    def events(sid, since, limit, kinds):
        asked.append((sid, since, kinds))
        return {"events": [{"i": 4, "k": "hold_expired", "seq": 9, "t": 3.0, "f": 7},
                           {"i": 5, "k": "hold_released_by_time", "seq": 10, "hold_t": 2.5,
                            "t": 4.0}], "dropped": False, "first": 1}
    monkeypatch.setattr(observe, "events", events)
    got = record._released_late("s1")
    assert asked == [("s1", 0, ["hold_released_late", "hold_expired", "hold_released_by_time"])]
    assert got == {"released_late": [
        {"k": "hold_expired", "seq": 9, "epoch": None, "run_epoch": None, "hold_t": None,
         "t": 3.0},
        {"k": "hold_released_by_time", "seq": 10, "epoch": None, "run_epoch": None,
         "hold_t": 2.5, "t": 4.0}]}                     # the recorded time kept (FR5-2)


@pytest.mark.parametrize("err, why", [
    (HarnessError(7, "events file 0 is unusable"), "events file 0 is unusable"),
    (subprocess.TimeoutExpired("systemctl", 5), "timed out"), (OSError("gone"), "gone")])
def test_a_replay_whose_log_could_not_be_read_does_not_say_none_was_late(monkeypatch, err, why):
    def events(*_a):
        raise err
    monkeypatch.setattr(observe, "events", events)
    got = record._released_late("s1")
    assert got["released_late"] is None and why in got["released_late_unread"]


@pytest.mark.parametrize("dropped, first, n, why", [
    (False, 1, 1, None), (True, 1, 1, "lost records"), (False, 2, 1, "lost records"),
    (False, 1, 199, None), (False, 1, 200, "only the first 200")])
def test_a_replays_late_list_says_when_it_may_be_short(monkeypatch, dropped, first, n, why):
    monkeypatch.setattr(observe, "events", lambda *_a: {
        "events": [{"k": "hold_expired"}] * n, "dropped": dropped, "first": first})
    got = record._released_late("s1")
    assert len(got["released_late"]) == n
    assert (why in got["released_late_unread"]) if why else "released_late_unread" not in got


def test_a_replays_late_list_says_when_the_bridge_failed(monkeypatch):
    monkeypatch.setattr(observe, "events", lambda *_a: {
        "events": [], "dropped": False, "first": 1, "bridge_faults": {"frame": "boom"}})
    got = record._released_late("s1")
    assert got["released_late"] == [] and "frame" in got["released_late_unread"]


def _mission(mp="SINGLEPLAYER", **hooks):
    """A run's "mission" record of a session with every hook but those given otherwise."""
    return {"i": 1, "k": "mission", "mp": mp,
            "hooks": {**dict.fromkeys(set(checks._HOOK_OF.values()), "installed"), **hooks}}


GOALS = "On Mission Goal Status Changed"


@pytest.mark.parametrize("cell", [
    (None, _mission(), None, set()),
    ("client", _mission("MULTIPLAYER_CLIENT"), None, {"damage", "player_lethal_hit", "message"}),
    ("client", _mission("MULTIPLAYER_HOST"), None, {"damage", "player_lethal_hit", "message"}),
    ("host", _mission("MULTIPLAYER_MASTER"), None, {"message"}),
    ("client", _mission("MULTIPLAYER_CLIENT"), ["damage", "death"], {"damage"}),
    (None, _mission(**{"On Message Received": "not found in this build's file"}), None,
     {"message"}),
    # a standalone compares no event states; its goals come from a hook of its own
    ("standalone", {**_mission("MULTIPLAYER_MASTER", **{GOALS: "installed"}),
                    "poll_events": False}, None,
     {"message", "event", "state", "collision", "player_lethal_hit"}),
    ("standalone", {**_mission("MULTIPLAYER_MASTER", **{GOALS: "not found"}),
                    "poll_events": False}, ["goal", "event", "damage"], {"goal", "event"}),
    (None, {**_mission(), "poll_events": False}, None, {"event"}),
    # an older bridge: what it had is unknown, for the kinds `checks` would not decide either
    (None, {"i": 1, "k": "mission"}, None, {*checks._HOOK_OF, "event"}),
    (None, {"i": 1, "k": "mission"}, ["death", "collision"], {"death"})])
def test_a_stopped_sessions_events_name_the_kinds_it_could_not_write(tmp_runtime, monkeypatch,
                                                                     cell):
    role, record_, kinds, want = cell
    # issue #105: the run's own record says it; read even when the page starts after it
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    s = _s()
    s.role = role
    session.save(s)
    _channel_file(s, "events-0000.txt", json.dumps(record_) + "\n"
                  + json.dumps({"i": 2, "k": "hud"}) + "\n")
    for since in (0, 2):
        r = observe.events(s.id, since, 200, kinds)
        assert set(r.get("not_recorded", {})) == want and "cover" not in r, r
        assert ("not_recorded" in r) is bool(want)


def test_a_running_sessions_replies_name_them_too(tmp_runtime, monkeypatch):
    m = _mission("MULTIPLAYER_CLIENT", **{"On Ship Depart": "failed: x"})

    def says(cover):
        monkeypatch.setattr(observe.game, "call", lambda *_a, **_k: {
            "events": [], "next": 1, **({"cover": cover} if cover else {})})
    monkeypatch.setattr(launcher, "alive", lambda sess: True)
    s = _s()
    says({"hooks": m["hooks"], "mp": m["mp"], "poll_events": True})
    r = observe.events(s.id)
    assert set(r["not_recorded"]) == {"damage", "player_lethal_hit", "message", "depart"}
    assert "On Ship Depart hook is not installed (failed: x)" in r["not_recorded"]["depart"]
    assert "applies damage only in single player" in r["not_recorded"]["damage"]
    assert "sent only some builtin messages" in r["not_recorded"]["message"]
    assert "cover" not in r
    assert set(observe.events(s.id, kinds=["damage", "death"])["not_recorded"]) == {"damage"}
    # sitrep: of the kinds its recent list shows
    says({"hooks": dict.fromkeys(m["hooks"], "failed: x"), "mp": "SINGLEPLAYER"})
    assert set(observe.sitrep(s.id)["not_recorded"]) == {"death", "message", "player_lethal_hit",
                                                         "arrive", "depart"}
    r = observe.advance(s.id, observe.Advance(seconds=1.0))
    assert "death" in r["not_recorded"] and "cover" not in r
    # before a first run there is no `mp`: only hooks count
    says({"hooks": m["hooks"], "poll_events": True})
    assert set(observe.events(s.id)["not_recorded"]) == {"depart"}
    says(None)                                                      # an older bridge
    assert observe.events(s.id) == {"events": [], "next": 1}


def test_sitrep_asks_about_the_kinds_its_list_shows():
    lua = (Path(observe.__file__).parent / "bridge/fso_harness_bridge/data/scripts/"
           "fsoharness.lua").read_text(encoding="utf-8")
    shown = re.search(r"H\.read_events\(H\.evlog\.next - 200, 200,\s*\{([^}]*)\}", lua)
    kinds = set(re.findall(r'"(\w+)"', shown[1])) & set(checks._HOOK_OF)
    asked = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(observe, "_require_observe", lambda sid: None)
        mp.setattr(observe.game, "call", lambda *_a, **_k: {})
        mp.setattr(observe, "_say_not_recorded", lambda r, k: asked.append(set(k)) or r)
        observe.sitrep("s1")
    assert asked == [kinds]


def test_a_hook_the_run_does_not_name_reads_the_same_in_events_and_checks():
    run = [_mission()]
    del run[0]["hooks"]["On Ship Death Started"]
    assert checks.unwritten(run[0]) == {"death": checks._cannot_record({"kind": "death"}, run)}
    assert "not known to its bridge" in checks.unwritten(run[0])["death"]


def test_a_stopped_sessions_events_say_when_the_disk_copy_is_incomplete(tmp_runtime, monkeypatch):
    # QA WP-3: a gap in the record numbers (a lost chunk) or the cap's marker means dropped
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    s = _s()
    _channel_file(s, "events-0000.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (1, 2, 3)))
    assert observe.events(s.id)["dropped"] is False
    t = _s()
    _channel_file(t, "events-0000.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (1, 2, 5)))
    assert observe.events(t.id)["dropped"] is True
    u = _s()
    _channel_file(u, "events-0000.txt", json.dumps({"i": 1, "k": "m"}) + "\n"
                  + json.dumps({"i": 2, "k": "events_on_disk_full"}) + "\n")
    assert observe.events(u.id)["dropped"] is True
    # a gap before the caller's window is not this page's loss (FR6-7)
    assert observe.events(t.id, since=5)["dropped"] is False
    # where: the highest missing number, or "everything after" at the cap (issue #67 FRW67-2)
    assert observe.events(s.id)["gap_last"] is None
    assert observe.events(t.id)["gap_last"] == 4
    assert observe.events(u.id)["gap_last"] == observe._AFTER_ALL


def test_a_cut_off_copy_reads_as_dropped_for_every_window(tmp_runtime, monkeypatch):
    # QA FR7-4: full next-to-last file, no last file (the marker never landed)
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    monkeypatch.setattr(observe, "EVENT_FILES", 3)
    monkeypatch.setattr(observe, "EVENT_CHUNK", 2)
    s = _s()
    _channel_file(s, "events-0000.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (1, 2)))
    _channel_file(s, "events-0001.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (3, 4)))
    assert observe.events(s.id)["dropped"] is True
    # QA FR7-5: the marker before the window still means later records were not kept
    t = _s()
    _channel_file(t, "events-0000.txt", json.dumps({"i": 1, "k": "events_on_disk_full"}) + "\n")
    assert observe.events(t.id, since=2)["dropped"] is True
    # the window edge: a missing record exactly at `since` counts
    u = _s()
    _channel_file(u, "events-0000.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (1, 2, 3, 5)))
    assert observe.events(u.id, since=4)["dropped"] is True
    assert observe.events(u.id, since=5)["dropped"] is False


def test_the_cap_marker_past_the_page_does_not_mark_the_page(tmp_runtime, monkeypatch):
    # QA FR8-6: a marker beyond the page is not this page's loss; a gap beyond it neither
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    s = _s()
    _channel_file(s, "events-0000.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (1, 2, 3, 5))
                  + json.dumps({"i": 6, "k": "events_on_disk_full"}) + "\n")
    assert observe.events(s.id, 0, 3)["dropped"] is False
    assert observe.events(s.id, 4, 50)["dropped"] is True


def test_a_cap_marker_just_past_the_page_does_not_mark_it(tmp_runtime, monkeypatch):
    # QA FR9-2: the marker as the limit+1 record (the old order read it before the limit break)
    monkeypatch.setattr(launcher, "alive", lambda sess: False)
    s = _s()
    _channel_file(s, "events-0000.txt", "".join(json.dumps({"i": n, "k": "m"}) + "\n"
                                                  for n in (1, 2, 3))
                  + json.dumps({"i": 4, "k": "events_on_disk_full"}) + "\n")
    assert observe.events(s.id, 0, 3)["dropped"] is False
    assert observe.events(s.id, 0, 4)["dropped"] is True


def test_a_cancelled_advance_reports_what_its_late_reply_says(obs, monkeypatch):
    # issue #31 QA XFA-4: the cancel can land after the advance stopped for its own reason.
    s, _, answers, _ = obs
    late = {"ok": True, "result": {"stopped_because": "time", "mission_time": 31.0,
                                   "paused": True}}
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: late)
    answers += [_timeout(), {"cancelled": True}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "stopped (time) at mission time 31.0, paused=True" in e.value.message


def test_a_failed_cancel_does_not_wait_for_a_reply_that_cannot_come(obs, monkeypatch):
    # issue #31 QA CR-2/SL-1: the long window only after a cancel that worked.
    s, _, answers, reaped = obs
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: pytest.fail("waited for a late reply"))
    answers += [_timeout(), HarnessError(EXIT_TIMEOUT, "no reply", "h")]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "advance_cancel failed too" in e.value.message and reaped == []


def test_take_late_reply_reads_and_removes_it(tmp_runtime):
    sess = session.new_session(kind="game", binary="/x", fs2path="/g", mods=[], mission="m",
                               renderer="opengl", width=1, height=1, switches={},
                               allow_eval=False, extra_args=[])
    ch = channel.Channel(sess)
    (Path(ch.base) / channel.REL).mkdir(parents=True)
    assert ch.take_late_reply(4, within=0.1) is None
    rel = f"{channel.REL}/res-000004.json"
    safefs.write_atomic(ch.base, rel, b'{"ok": true, "result": {"paused": true}}')
    assert ch.take_late_reply(4, within=0.1) == {"ok": True, "result": {"paused": True}}
    assert ch.take_late_reply(4, within=0.1) is None


def test_a_cancel_that_found_no_advance_reports_how_the_advance_ended(obs, monkeypatch):
    # issue #31 QA FR-1: commands are read before timers run, so "no matching advance" means the
    # advance ended just before, and its reply is on disk.
    s, _, answers, _ = obs
    late = {"ok": True, "result": {"stopped_because": "condition", "mission_time": 9.5,
                                   "paused": True}}
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: late)
    answers += [_timeout(), {"cancelled": False, "reason": "no matching advance"}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "after the timeout: stopped (condition) at mission time 9.5" in e.value.message


def test_a_cancel_that_found_no_advance_and_no_reply_says_so(obs, monkeypatch):
    s, _, answers, _ = obs
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: None)
    answers += [_timeout(), {"cancelled": False, "reason": "no matching advance"}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "advance_cancel: no matching advance" in e.value.message


@pytest.mark.parametrize("late,said", [
    ({"ok": False, "error": "x failed"}, "its late reply: x failed"),
    ({"ok": True, "result": "not a table"}, "its late reply: unreadable"),
    ({}, "its late reply: unreadable"),
])
def test_a_late_reply_that_is_not_a_result_is_named_as_such(late, said):
    # QA FR-4(d)
    assert said in observe._late_advance_note(late)


def test_an_unusable_channel_is_named_not_reported_as_a_failed_cancel(obs, monkeypatch):
    # QA FR-3: a planted link or a delete the folder refuses is the channel's fault.
    s, _, answers, _ = obs

    def bad(self, seq, within):
        raise HarnessError(EXIT_TIMEOUT, "channel tampered", "h")
    monkeypatch.setattr(channel.Channel, "take_late_reply", bad)
    answers += [_timeout(), {"cancelled": True}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "cancelled; its reply could not be read: channel tampered" in e.value.message
    assert "failed too" not in e.value.message


def _late_channel(tmp_runtime):
    sess = session.new_session(kind="game", binary="/x", fs2path="/g", mods=[], mission="m",
                               renderer="opengl", width=1, height=1, switches={},
                               allow_eval=False, extra_args=[])
    ch = channel.Channel(sess)
    (Path(ch.base) / channel.REL).mkdir(parents=True)
    return ch


@pytest.mark.parametrize("data", [b"not json", b"[1, 2]"])
def test_take_late_reply_gives_an_empty_body_for_what_is_not_an_object(tmp_runtime, data):
    # QA FR-4(c)
    ch = _late_channel(tmp_runtime)
    safefs.write_atomic(ch.base, f"{channel.REL}/res-000005.json", data)
    assert ch.take_late_reply(5, within=0.1) == {}
    assert ch.take_late_reply(5, within=0.1) is None, "and it is removed"


def test_take_late_reply_waits_out_a_busy_reply_on_windows(tmp_runtime, monkeypatch):
    # QA FR-2: a file another process has open refuses a read there now and then.
    ch = _late_channel(tmp_runtime)
    safefs.write_atomic(ch.base, f"{channel.REL}/res-000006.json", b'{"ok": true}')
    real, busy = safefs.read, [2]

    def read(base, rel):
        if busy[0]:
            busy[0] -= 1
            raise PermissionError(13, "in use")
        return real(base, rel)
    monkeypatch.setattr(channel.platform, "BUSY_FILES_REFUSE", True)
    monkeypatch.setattr(channel.safefs, "read", read)
    assert ch.take_late_reply(6, within=2.0) == {"ok": True}


def test_take_late_reply_names_an_unusable_channel(tmp_runtime, monkeypatch):
    # QA FR-3: tampering is an error, not "the reply did not come".
    ch = _late_channel(tmp_runtime)

    def read(base, rel):
        raise safefs.Unsafe("a link")
    monkeypatch.setattr(channel.safefs, "read", read)
    with pytest.raises(HarnessError):
        ch.take_late_reply(7, within=0.1)


def test_a_wait_met_as_it_timed_out_reports_met(obs, monkeypatch):
    # issue #31 QA FR2-2: the bridge answers and drops the wait in one tick, so a cancel that
    # finds nothing leaves the "met" reply on disk.
    s, _, answers, _ = obs
    late = {"ok": True, "result": {"met": True, "detail": 5, "frame": 70, "t": 12.5}}
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: late)
    answers += [_timeout(), {"cancelled": False, "reason": "no matching wait"}]
    r = game.wait_for(s.id, "mission_time", 12.0, timeout=3)
    assert (r["met"], r["frame"], r["mission_time"]) == (True, 70, 12.5)
    assert "timed out" in r["note"]


def test_an_advance_that_failed_before_the_cancel_is_not_called_cancelled(obs, monkeypatch):
    # QA FR2-3
    s, _, answers, _ = obs
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: {"ok": False, "error": "Lua: boom"})
    answers += [_timeout(), {"cancelled": False, "reason": "no matching advance"}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "it ended before the cancel: Lua: boom" in e.value.message
    assert "cancelled;" not in e.value.message


def test_a_tampered_late_reply_keeps_its_kind_in_details(obs, monkeypatch):
    # QA FR2-5: machine readers key on details.kind
    s, _, answers, _ = obs

    def bad(self, seq, within):
        raise HarnessError(EXIT_REFUSED, "channel tampered", "h",
                           details={"kind": channel.TAMPERED})
    monkeypatch.setattr(channel.Channel, "take_late_reply", bad)
    answers += [_timeout(), {"cancelled": True}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert e.value.details["late_reply"] == {"source": "channel", "error": "channel tampered",
                                             "kind": channel.TAMPERED}


def test_a_bridge_error_reply_is_not_called_a_channel_fault(obs, monkeypatch):
    # QA WP-2: a bridge error reply has a "kind" too; only a channel fault goes to details
    s, _, answers, _ = obs
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: {
        "ok": False, "error": "Lua: boom", "kind": "script_error"})
    answers += [_timeout(), {"cancelled": True}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "late_reply" not in e.value.details


def test_a_cancel_that_found_nothing_on_an_unreadable_channel_keeps_its_reason(obs, monkeypatch):
    # QA WP-3: the channel's error is not how the advance ended
    s, _, answers, _ = obs

    def bad(self, seq, within):
        raise HarnessError(EXIT_REFUSED, "channel tampered", "h",
                           details={"kind": channel.TAMPERED})
    monkeypatch.setattr(channel.Channel, "take_late_reply", bad)
    answers += [_timeout(), {"cancelled": False, "reason": "no matching advance"}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert "advance_cancel: no matching advance; its reply could not be read" in e.value.message
    assert "ended before" not in e.value.message


@pytest.mark.parametrize("cancelled,within", [(True, 15.0), (False, 2.0)])
def test_the_late_read_waits_only_as_long_as_a_reply_can_take(obs, monkeypatch, cancelled,
                                                              within):
    # QA WP-10(b): a cancelled advance replies within its 61-frame bound; one already ended has
    # replied before the cancel was read
    s, _, answers, _ = obs
    asked = []
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: asked.append(within))
    answers += [_timeout(), {"cancelled": cancelled, "reason": "no matching advance"}]
    with pytest.raises(HarnessError):
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    assert asked == [within]


def test_an_advance_that_answered_late_hands_back_its_result(obs, monkeypatch):
    # QA WP-1: the result is kept, and the hint no longer says to run it again
    s, _, answers, _ = obs
    result = {"stopped_because": "time", "mission_time": 31.0, "paused": True}
    cover = {"hooks": {"On Ship Depart": "failed: x"}, "poll_events": True}
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: {
                            "ok": True, "result": {**result, "cover": cover}})
    answers += [_timeout(), {"cancelled": True}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=1, timeout=2))
    late = e.value.details["late_result"]
    assert "depart" in late.pop("not_recorded") and late == result       # and no raw cover (#105)
    assert "do not repeat" in e.value.hint and "larger timeout" not in e.value.hint


def test_a_wait_that_failed_as_it_timed_out_says_so(obs, monkeypatch):
    # QA WP-4
    s, _, answers, _ = obs
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: {
        "ok": False, "error": "Lua: bad kind"})
    answers += [_timeout(), {"cancelled": False, "reason": "no matching wait"}]
    with pytest.raises(HarnessError) as e:
        game.wait_for(s.id, "mission_time", 99.0, timeout=3)
    assert "the wait failed: Lua: bad kind" in e.value.message


@pytest.mark.parametrize("why", ["cancelled", "expired"])                  # QA FR5-3(b)
def test_a_cancelled_advance_s_hint_says_to_advance_the_rest(obs, monkeypatch, why):
    # QA FR4-3: the common case, an advance the cancel cut short
    s, _, answers, _ = obs
    result = {"stopped_because": why, "ran_seconds": 12.0, "paused": True}
    monkeypatch.setattr(channel.Channel, "take_late_reply",
                        lambda self, seq, within: {"ok": True, "result": result})
    answers += [_timeout(), {"cancelled": True}]
    with pytest.raises(HarnessError) as e:
        observe.advance(s.id, observe.Advance(seconds=60, timeout=2))
    assert "advance the rest with a larger timeout" in e.value.hint


def test_a_failed_wait_cancel_reads_nothing(obs):
    # QA FR4-8(a): no cancel, no reply to wait for
    s, _, answers, reaped = obs
    answers += [_timeout(), HarnessError(EXIT_TIMEOUT, "no reply", "h")]
    with pytest.raises(HarnessError) as e:
        game.wait_for(s.id, "mission_time", 99.0, timeout=3)
    assert reaped == [] and "wait_cancel failed" in e.value.message


@pytest.mark.parametrize("late,said", [
    (None, "wait_cancel: no matching wait, and no reply came within 1 s"),   # FR4-1
    ({}, "it ended, but its reply was not readable"),
])
def test_a_wait_that_ended_unread_is_not_called_not_met_alone(obs, monkeypatch, late, said):
    s, _, answers, _ = obs
    monkeypatch.setattr(channel.Channel, "take_late_reply", lambda self, seq, within: late)
    answers += [_timeout(), {"cancelled": False, "reason": "no matching wait"}]
    with pytest.raises(HarnessError) as e:
        game.wait_for(s.id, "mission_time", 99.0, timeout=3)
    assert said in e.value.message


def test_a_wait_s_unreadable_reply_is_a_channel_fault_in_details(obs, monkeypatch):
    # QA FR4-2/FR4-8(b)
    s, _, answers, _ = obs

    def bad(self, seq, within):
        raise HarnessError(EXIT_REFUSED, "channel tampered", "h",
                           details={"kind": channel.TAMPERED})
    monkeypatch.setattr(channel.Channel, "take_late_reply", bad)
    answers += [_timeout(), {"cancelled": False, "reason": "no matching wait"}]
    with pytest.raises(HarnessError) as e:
        game.wait_for(s.id, "mission_time", 99.0, timeout=3)
    assert "its reply could not be read: channel tampered" in e.value.message
    assert "wait_cancel: no matching wait" in e.value.message, "the cancel's answer kept (FR5-1)"
    assert e.value.details["late_reply"]["kind"] == channel.TAMPERED
    assert e.value.details["seq"] == 9 and e.value.details["wait_cancel"]["cancelled"] is False


def test_diverge_says_when_the_runs_were_handed_different_hooks(tmp_runtime):
    # QA HF-9 (hook-scan change): the run epoch follows On Mission About To End and Lua's
    # reseeding follows On Load Complete, so two runs handed different hooks can part for that
    # alone; compare and replay already say so
    most = [h for h in features.HOOKS if h not in ("On Message Received", "On Ship Damage")]
    a, b = _s(switches={"seed": 5, "hooks": most}), _s(switches={"seed": 5,
                                                                 "hooks": list(features.HOOKS)})
    _trace(a, [[_cp(2, "x", {"A": "1"})]])
    _trace(b, [[_cp(2, "y", {"A": "2"})]])
    r = observe.diverge(a.id, b.id)
    assert r["hooks_note"] == ("the runs were not handed the same engine hooks (On Message "
                               "Received, On Ship Damage in one run only): a difference may come "
                               "from that alone")
    c = _s(switches={"seed": 5, "hooks": most})
    _trace(c, [[_cp(2, "y", {"A": "2"})]])
    assert "hooks_note" not in observe.diverge(a.id, c.id)
    # a record from before the list was kept has nothing to compare
    d = _s(switches={"seed": 5})
    _trace(d, [[_cp(2, "y", {"A": "2"})]])
    assert "hooks_note" not in observe.diverge(a.id, d.id)
