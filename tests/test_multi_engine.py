"""Engine-tier multiplayer tests: a real match (unshare/nsenter), a real standalone and client.

Security requirements from the spec (section 5) are asserted here, each one as a check that would
FAIL if containment broke: listeners from the real network, a send out of the match, +pxo, holder
death. Run: bounded-run pytest -m engine tests/test_multi_engine.py -p no:xdist
"""
import errno
import os
import re
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

from fsoctl import game, launcher, match, observe, scratch, session, vp, xwin
from fsoctl.errors import HarnessError
from fsoctl.launcher import LaunchRequest
from tests.engine_helpers import MODS, launch_in_mission, wait_hb

pytestmark = pytest.mark.engine
MP_MISSION = os.environ.get("FSO_TEST_MP_MISSION", "M-01")     # a retail coop mission


@pytest.fixture
def live_match(tmp_runtime):
    m = match.create(label="test", network="private")
    try:
        yield m
    finally:
        launcher.remove_match(m.id)


def _listeners(port: int, proto: str = "u") -> int:
    """Count sockets on `port` on the REAL network (what the LAN would see)."""
    out = subprocess.run(["ss", "-H", f"-l{proto}n", f"sport = :{port}"], capture_output=True,
                         text=True, check=False).stdout
    return len(out.strip().splitlines())


def _launch(fso, m, role, **kw):
    return launcher.launch(LaunchRequest(binary=str(fso), mods=MODS, match=m.id, role=role,
                                         skip_movies=True, dismiss_popups=True, **kw))


def _pressed_when_ready(sid: str) -> bool:
    """The bridge pressed Launch on the ready path: its event line is exactly the plain one,
    not the fallback that presses or declines after LAUNCH_READY_SEC (issue #89 QA TA-4)."""
    return any(e.endswith(": multi launch countdown started")
               for e in launcher.bridge_info(sid)["events"])


def test_match_holder_is_unprivileged_and_private(live_match):
    m = live_match
    assert match.alive(m)
    uid = match.run_inside(m, ["id", "-u"]).stdout.strip()
    assert uid == "0"                                   # root INSIDE the user namespace only
    outside = subprocess.run(["ps", "-o", "uid=", "-p", str(m.holder_pid)], capture_output=True,
                             text=True, check=False).stdout.strip()
    assert outside == str(os.getuid())                   # the plain user outside
    # spec 5.2: a send to a non-loopback address fails inside, with ENETUNREACH, not silently
    probe = textwrap.dedent("""
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto(b"x", ("8.8.8.8", 53)); print("SENT")
        except OSError as e:
            print(e.errno)
    """)
    r = match.run_inside(m, ["python3", "-c", probe])
    assert r.stdout.strip() == str(errno.ENETUNREACH)
    # spec 5.7, recorded not required: names still resolve inside (the host's resolver answers
    # over a local socket, probed 2026-10-12); pinned so a change is noticed (QA TA-6).
    r = match.run_inside(m, ["getent", "hosts", "example.com"], timeout=20)
    assert r.returncode == 0, r


def test_standalone_listens_only_inside_the_match(engine_env, live_match):
    _, fso = engine_env
    m = live_match
    before_udp, before_tcp = _listeners(7808), _listeners(8080, "t")
    r = _launch(fso, m, "standalone")
    try:
        assert r["role"] == "standalone" and r["port"] == 7808 and r["renderer"] == "none"
        st = launcher.status(r["id"])
        assert st["listening"] is True and st["match_network"] == "alive"
        assert _listeners(7808) == before_udp               # spec 5.1: nothing new on the LAN side
        assert _listeners(8080, "t") == before_tcp
        prefs = session.prefs_dir(session.load(r["id"]))
        cfg = (prefs / "data" / "multi.cfg").read_text()
        assert "+pxo" not in cfg                            # spec 5.3
        assert "+pxo" not in "".join(p.read_text(errors="replace") for p in prefs.rglob("*.cfg"))
        # the tracker flag of a PILOT lives in data/players/*.json (QA TA-11); none written here
        # because a standalone has no pilot, and the client test below checks its own
        assert not list(prefs.rglob("players/*.json"))
        # The web panel (plan A QA SA-1, TA-11), asked from inside the match: never the engine's
        # admin/admin, its own login works, and its document root is an empty folder, so the
        # filesystem is not served (with no +webui_root the engine served /etc/ with no login).
        panel = r["web_panel"]
        assert panel and panel["port"] == 8080
        mine = f"{panel['user']}:{panel['password']}"
        for path, login, want in (("/api/1/auth", "admin:admin", "401"),
                                  ("/api/1/auth", mine, "200"),
                                  ("/etc/hostname", None, "404"), ("/etc/", None, "404")):
            argv = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5"]
            argv += ["-u", login] if login else []
            got = match.run_inside(m, [*argv, f"http://127.0.0.1:8080{path}"]).stdout
            assert got == want, (path, login, got)
    finally:
        launcher.stop(r["id"])


def test_client_joins_standalone(engine_env, live_match):
    _, fso = engine_env
    m = live_match
    srv = _launch(fso, m, "standalone")
    cli = None
    try:
        cli = _launch(fso, m, "client", pilot_mode="create", pilot_name="Alpha")
        assert cli["port"] == 7809
        hb = wait_hb(cli["id"], lambda h: h.get("state") in ("GS_STATE_MULTI_HOST_SETUP",
                                                             "GS_STATE_MULTI_CLIENT_SETUP"),
                     "a multiplayer setup state", timeout=180)
        assert hb["switches"]["multi_join"] == "done" and hb["switches"]["pilot_mode"] == "done"
        pilots = "".join(p.read_text(errors="replace") for p in
                         session.prefs_dir(session.load(cli["id"])).rglob("players/*.json"))
        assert pilots and "pxo" not in pilots.lower()       # spec 5.3 for the pilot (QA TA-11)
        srv_prefs = session.prefs_dir(session.load(srv["id"]))
        logs = "".join(p.read_text(errors="replace") for p in srv_prefs.rglob("multi.log"))
        assert "Alpha" in logs
    finally:
        if cli:
            launcher.stop(cli["id"])
        launcher.stop(srv["id"])


def test_two_clients_get_distinct_ports_and_cap_counts_them(engine_env, live_match, monkeypatch):
    _, fso = engine_env
    m = live_match
    monkeypatch.setenv("FSO_HARNESS_MAX_SESSIONS", "3")
    ids = []
    try:
        ids.append(_launch(fso, m, "standalone")["id"])
        ids.append(_launch(fso, m, "client", pilot_mode="create", pilot_name="A")["id"])
        ids.append(_launch(fso, m, "client", pilot_mode="create", pilot_name="B")["id"])
        assert [session.load(i).port for i in ids] == [7808, 7809, 7810]
        with pytest.raises(HarnessError) as e:              # the cap: 3 sessions, match counts 0
            _launch(fso, m, "client", pilot_mode="create", pilot_name="C")
        assert "cap" in e.value.message
    finally:
        for i in ids:
            launcher.stop(i)


def test_the_standalone_runs_the_mission_its_client_carries(engine_env, live_match):
    """Success criterion (a): server + client reach GS_STATE_GAME_PLAY together, and the game
    is the STANDALONE's (issue #89): until 2026-12-21 the client was given -almission, started a
    game of its own, and this test passed with the standalone idle."""
    _, fso = engine_env
    m = live_match
    srv = _launch(fso, m, "standalone")
    cli = None
    try:
        cli = _launch(fso, m, "client", pilot_mode="create", pilot_name="Alpha",
                      mission=MP_MISSION, skip_command_briefing=True, skip_briefing=True)
        wait_hb(cli["id"], lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY",
                timeout=300)
        # Teeth: the mission really runs (time advances) and the server ran the same mission.
        hb = wait_hb(cli["id"], lambda h: (h.get("mission_time") or 0) >= 1, "mission time",
                     timeout=60)
        assert hb["mission"].lower().startswith(MP_MISSION.lower())
        assert hb["switches"]["multi_mission"] == "done", hb["switches"]
        assert hb["errors"] == 0, hb                 # no role mismatch, no launch fallback
        assert _pressed_when_ready(cli["id"])
        # the client is the game's HOST, not its master: the standalone is the master
        run = observe.events(cli["id"], 0, 500, ["mission"])["events"][-1]
        assert run["mp"] == "MULTIPLAYER_HOST", run
        srv_log = "".join(p.read_text(encoding="utf-8", errors="replace") for p in
                          session.prefs_dir(session.load(srv["id"])).rglob("multi.log"))
        assert f"Entering mission {MP_MISSION}.fs2\n".lower() in srv_log.lower(), srv_log[-2000:]
        # Not asserted: the standalone's web panel (its login is per session since plan A Task 3;
        # see test_standalone_listens_only_inside_the_match). Its /api/1/player,
        # /api/1/netgameInfo and /api/1/mission copies were empty or stale for a minute of
        # gameplay in three runs
        # (probe-results 21.4), so it is not an instrument. A client in GS_STATE_GAME_PLAY with
        # mission time advancing already needs the standalone (the game master) to have synced,
        # counted down and started the same mission.
    finally:
        if cli:
            launcher.stop(cli["id"])
        launcher.stop(srv["id"])
    # the standalone's own log, read once it has stopped: it ran the game, so it holds the run
    # (probe-results section 32: its hooks log; it runs no bridge frames, so no events)
    # (M-01 has no arrival in its first second, so the run's own records are what this asks for)
    kinds = {e["k"] for e in observe.events(srv["id"], 0, 1000)["events"]}
    assert {"mission", "mission_end"} <= kinds, kinds
    srv_run = observe.events(srv["id"], 0, 1000, ["mission"])["events"][-1]
    assert srv_run["mp"] == "MULTIPLAYER_MASTER" and srv_run["poll_events"] is False, srv_run
    assert srv_run["mission"].lower() == MP_MISSION.lower(), srv_run


def test_the_standalone_logs_the_goals_it_decides(engine_env, live_match):
    """Issue #89's last kind. M-01's two goals are given formulas that are met after 3 s and
    never; the standalone decides both (its own log, from the hook), and the client learns of
    them by packet and logs them from its once-a-second look: the same goals and statuses in both
    logs, once each. Tied to retail M-01's goals: another FSO_TEST_MP_MISSION fails by name."""
    fs2, fso = engine_env
    want = [("Destroy The Nosferatu", "complete"), ("Disable Nosferatu", "failed")]
    mod = _mission_copy(Path(fs2), "hgoal.fs2",
                        r"\$Formula: \( and \r\n[^#$]*?\+Score: 200[^#]*?\$Formula: \( or "
                        r"\r\n[^#$]*?\+Invalid",
                        "$Formula: ( has-time-elapsed 3 )\r\n+Score: 200\r\n\r\n"
                        "$Type: Secondary\r\n+Name: Disable Nosferatu\r\n"
                        "$MessageNew: XSTR(\"x\", -1)\r\n"
                        "$end_multi_text\r\n$Formula: ( false )\r\n")
    srv = cli = None
    try:
        srv = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                            match=live_match.id, role="standalone",
                                            skip_movies=True, dismiss_popups=True))
        cli = launcher.launch(LaunchRequest(
            binary=str(fso), mods=[mod["name"], *MODS], match=live_match.id, role="client",
            skip_movies=True, dismiss_popups=True, pilot_mode="create", pilot_name="Alpha",
            mission="hgoal.fs2", skip_command_briefing=True, skip_briefing=True))
        wait_hb(cli["id"], lambda h: (h.get("mission_time") or 0) >= 7, "7 s of mission time",
                timeout=300)
        seen = observe.events(cli["id"], 0, 500, ["goal"])["events"]
        # already on disk while the mission runs: a standalone killed now keeps them (CR-6)
        early = observe.events_from_files(srv["id"], 0, 1000, ["goal"])["events"]
        # what each log cannot hold is said beside it (issue #105)
        hurt = observe.events(cli["id"], 0, 500, ["damage", "death"])
        assert hurt["not_recorded"].keys() == {"damage"}, hurt
    finally:
        try:
            for s in (cli, srv):
                if s:
                    launcher.stop(s["id"])
        finally:
            scratch.remove(mod["name"])
    log = observe.events(srv["id"], 0, 1000, ["mission", "goal"])["events"]
    r = observe.events(srv["id"], 0, 1000, ["event", "goal", "damage"])
    hooked = log[0]["hooks"]["On Ship Damage"] == "installed"      # FSO of 2026-11-07 and later
    assert r["not_recorded"].keys() == ({"event"} if hooked else {"event", "damage"}), r
    assert log[0]["hooks"]["On Mission Goal Status Changed"] == "installed", log
    for got in (log[1:], early, seen):
        assert sorted((e["name"], e["status"]) for e in got) == sorted(want), got
    met = next(e for e in log[1:] if e["status"] == "complete")
    assert 3 <= met["t"] <= 3.5, log                # the decision's own time, not a look's


def test_holder_death_is_detected_and_containment_holds(engine_env, live_match):
    """The holder dying is a loss of the recorded handle, not of containment: the engine keeps
    its namespace alive, stays invisible from the real network, and is still stoppable through
    its own scope (QA TA-5, SL premise attack 1)."""
    _, fso = engine_env
    m = live_match
    before_udp, before_tcp = _listeners(7808), _listeners(8080, "t")
    srv = _launch(fso, m, "standalone")
    try:
        subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{m.scope}.scope"],
                       check=False)
        for _ in range(50):          # bounded: 10 s for systemd to end the holder's scope
            if not match.alive(match.load(m.id)):
                break
            time.sleep(0.2)
        assert not match.alive(match.load(m.id))
        st = launcher.status(srv["id"])
        assert st["match_network"] == "dead" and st["status"] == "dead-network"
        assert launcher.alive(session.load(srv["id"]))      # the engine itself lives on
        assert _listeners(7808) == before_udp and _listeners(8080, "t") == before_tcp
        assert match.load(m.id).status == "dead"             # written back once (QA SL-7)
        with pytest.raises(HarnessError) as e:
            _launch(fso, m, "client", pilot_mode="create", pilot_name="Z")
        assert "dead" in e.value.message
    finally:
        launcher.stop(srv["id"])
        assert not launcher.alive(session.load(srv["id"]))  # its own scope still stops it


def test_remove_match_stops_sessions_then_holder(engine_env, live_match):
    _, fso = engine_env
    m = live_match
    srv = _launch(fso, m, "standalone")
    out = launcher.remove_match(m.id)
    assert out["stopped"] == [srv["id"]]
    assert not launcher.alive(session.load(srv["id"])) and not match.alive(m)


def test_host_role_reaches_gameplay_alone(engine_env, live_match):
    """Host role on the engine (QA TA-2 / SL cell 1): a -startgame host with a mission hosts and
    enters the mission with no human; nothing new on the real network while it runs."""
    _, fso = engine_env
    m = live_match
    before_udp = _listeners(7808)
    host = _launch(fso, m, "host", pilot_mode="create", pilot_name="Hosty", mission=MP_MISSION,
                   skip_command_briefing=True, skip_briefing=True)
    try:
        assert host["port"] == 7808 and host["role"] == "host"
        assert _listeners(7808) == before_udp
        wait_hb(host["id"], lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY",
                timeout=300)
        hb = wait_hb(host["id"], lambda h: (h.get("mission_time") or 0) >= 1, "mission time",
                     timeout=60)
        assert hb["mission"].lower().startswith(MP_MISSION.lower())
        prefs = session.prefs_dir(session.load(host["id"]))
        logs = "".join(f.read_text(errors="replace") for f in prefs.rglob("multi.log"))
        assert "Starting netgame as Host/Server" in logs
        assert _pressed_when_ready(host["id"])     # alone, the master is ready at once
    finally:
        launcher.stop(host["id"])


def _all_play(engine_env, m, first: str, players: int = 2, **opts) -> dict:
    """Launch session `first` ("host", or "client" beside a running standalone) with the mission
    and --wait-for-players, then the other clients one by one, the first of them only once the
    bridge has said it is alone and 5 s have passed (far more than the 2 s after which it would
    have started without the wait); return every session's heartbeat and `mission` record once
    all have played for 3 s. Options: `mission` and `mods` in place of the usual ones; `slow`
    stalls the last client (_STALL)."""
    _, fso = engine_env
    mission, mods = opts.pop("mission", MP_MISSION), opts.pop("mods", MODS)
    slow = opts.pop("slow", False)
    assert not opts, opts
    ids: list = []

    def start(role, name, **kw):
        s = launcher.launch(LaunchRequest(
            binary=str(fso), mods=mods, match=m.id, role=role, skip_movies=True,
            dismiss_popups=True, pilot_mode="create", pilot_name=name,
            skip_command_briefing=True, skip_briefing=True, **kw))
        ids.append(s["id"])
    try:
        start(first, "Alpha", mission=mission, wait_for_players=players)
        alone = f"multi mission: 1 of {players} players are in"
        end = time.monotonic() + 60
        while not any(e.endswith(alone) for e in launcher.bridge_info(ids[0])["events"]):
            assert time.monotonic() < end, launcher.bridge_info(ids[0])["events"]
            time.sleep(0.5)
        time.sleep(5)
        hb = launcher.status(ids[0])["heartbeat"]
        assert hb["state"] == "GS_STATE_MULTI_HOST_SETUP", hb           # it really waits
        assert hb["switches"]["multi_mission"] == "picking", hb
        for n in range(1, players):
            last = slow and n == players - 1
            start("client", ("Beta", "Gamma")[n - 1], allow_eval=last)
            if last:
                game.lua(ids[-1], _STALL)
        out = {"hb": [], "run": []}
        for i in ids:
            out["hb"].append(wait_hb(i, lambda h: (h.get("mission_time") or 0) >= 3,
                                     "3 s of mission time", timeout=300))
            out["run"].append(observe.events(i, 0, 500, ["mission"])["events"][-1])
        for hb in out["hb"]:
            assert hb["state"] == "GS_STATE_GAME_PLAY" and hb["errors"] == 0, hb
            assert hb["switches"]["skip_briefing"] == "done", hb
        assert out["hb"][0]["switches"]["multi_mission"] == "done", out["hb"][0]
        assert _pressed_when_ready(ids[0])
        if slow:
            assert game.lua(ids[-1], "return FSOH_STALLED")["value"] == "true"    # it did stall
        return out
    finally:
        for i in reversed(ids):
            launcher.stop(i)


# A machine that stalls 3 s a frame between its mission's load and its briefing: it then reads
# "go to the briefing" and the host's lock in one go, and an engine that gets the lock before its
# briefing screen has set up the loadout data crashes (multi_ts_sync_interface). The host used to
# lock on its fifth briefing frame, and this client died there (2026-12-21).
_STALL = """
engine.addHook("On Frame", function()
	if ba.getCurrentGameState().Name ~= "GS_STATE_MULTI_MISSION_SYNC" then return end
	for i = 1, 12 do
		local p = ui.MultiGeneral.NetPlayers[i]
		if p:isValid() and p.State == ba.XSTR("Slot Ack", 808, false) then
			local t0 = os.clock()
			while os.clock() - t0 < 3 do end
			FSOH_STALLED = true
			return
		end
	end
end)
return "stalls"
"""


def test_client_joins_player_host(engine_env, live_match):
    """Issue #90: until 2026-12-21 a strict xfail, since a host given a mission started it at
    once (-almission) and nobody who comes later gets in."""
    out = _all_play(engine_env, live_match, "host", players=3)
    assert [r["mp"] for r in out["run"]] == ["MULTIPLAYER_MASTER", "MULTIPLAYER_CLIENT",
                                             "MULTIPLAYER_CLIENT"], out


def test_a_player_whose_machine_stalls_before_the_briefing_is_waited_for(engine_env, live_match):
    out = _all_play(engine_env, live_match, "host", slow=True)
    assert [r["mp"] for r in out["run"]] == ["MULTIPLAYER_MASTER", "MULTIPLAYER_CLIENT"], out


def test_two_players_in_a_red_alert(engine_env, live_match):
    """The red alert screen commits with no lock (the engine exempts it)."""
    fs2, _ = engine_env
    mod = _red_alert_copy(Path(fs2))
    try:
        _all_play(engine_env, live_match, "host", mission="hra.fs2", mods=[mod["name"], *MODS])
    finally:
        scratch.remove(mod["name"])


def test_two_players_in_a_standalones_game(engine_env, live_match):
    """Issue #108: both clients sat at the briefing, whose commit is refused until the ships are
    locked."""
    srv = _launch(engine_env[1], live_match, "standalone")
    try:
        out = _all_play(engine_env, live_match, "client")
        assert [r["mp"] for r in out["run"]] == ["MULTIPLAYER_HOST", "MULTIPLAYER_CLIENT"], out
    finally:
        launcher.stop(srv["id"])
    run = observe.events(srv["id"], 0, 1000, ["mission"])["events"][-1]
    assert run["mp"] == "MULTIPLAYER_MASTER", run


def _held_by(port: int, pid: int) -> bool:
    """True when `pid` holds a UDP socket on `port` on the REAL network."""
    out = subprocess.run(["ss", "-H", "-lunp", f"sport = :{port}"], capture_output=True,
                         text=True, check=False).stdout
    return f"pid={pid}," in out


def test_ordinary_sessions_are_real_by_default_and_private_is_opt_in(engine_env, tmp_runtime):
    """Plan A Task 1 (owner, 2026-10-16: "Real network. I never meant to change this about how
    the engine works."): an ordinary session binds its own UDP port on the real network, as the
    stock game does; --network private is the opt-in and binds nothing on the host."""
    _, fso = engine_env
    sid = launch_in_mission(fso)
    try:
        sess = session.load(sid)
        assert sess.network == "real" and sess.port
        assert _held_by(sess.port, sess.engine_pid)
    finally:
        launcher.stop(sid)
    sid = launch_in_mission(fso, network="private")
    try:
        sess = session.load(sid)
        assert sess.network == "private" and sess.port is None
        out = subprocess.run(["ss", "-H", "-lunp"], capture_output=True, text=True,
                             check=False).stdout
        assert f"pid={sess.engine_pid}," not in out          # nothing of it on the host
    finally:
        launcher.stop(sid)


def _window_pid(display: str, wid: str) -> str:
    out = subprocess.run(["xprop", "-display", display, "-id", wid, "_NET_WM_PID"],
                         capture_output=True, text=True, timeout=10, check=False).stdout
    return out.rsplit("=", 1)[-1].strip()


def test_private_session_display_is_reachable_from_the_host(engine_env, tmp_runtime):
    """The engine window of a private-network session (and of a match client) must be found from
    the host side on the session's display, and the pid the window carries must be the engine's
    (so the exec chain unshare -> sh -> exec kept it). Before the fix, Xvfb inside the namespace
    picked ":1" and the host-side xdotool landed on the desktop's Xwayland (probe 2026-10-13)."""
    _, fso = engine_env
    mid = None
    sids = []
    try:
        # Private on purpose: the cell under test is the namespace exec chain (plan A QA TA-1).
        mid = match.create("display reach", network="private").id
        sids.append(launch_in_mission(fso, network="private"))
        sids.append(launcher.launch(LaunchRequest(binary=str(fso), mods=MODS, skip_movies=True,
                                                  dismiss_popups=True, match=mid, role="client",
                                                  pilot_mode="create", pilot_name="Alpha"))["id"])
        for sid in sids:
            sess = session.load(sid)
            assert sess.display and sess.engine_pid
            comm = Path(f"/proc/{sess.engine_pid}/comm").read_text().strip()
            assert comm == Path(str(fso)).name[:15], comm     # the pid is the engine, not a wrapper
            deadline = time.monotonic() + 30
            wins = xwin.windows(sess.display, sess.engine_pid)
            while not wins and time.monotonic() < deadline:   # bounded: 30 s
                time.sleep(1)
                wins = xwin.windows(sess.display, sess.engine_pid)
            assert wins, f"no engine window on {sess.display} for pid {sess.engine_pid}"
            assert _window_pid(sess.display, wins[0][0]) == str(sess.engine_pid)
    finally:
        for sid in sids:
            launcher.stop(sid)
        if mid:
            launcher.remove_match(mid)


def _red_alert_copy(fs2: Path) -> dict:
    """A scratch mod holding hra.fs2: the coop mission with "+Red Alert: 1" (probe-results 28:
    that line sets the flag after +Flags is read)."""
    return _mission_copy(fs2, "hra.fs2", r"\+Red Alert: 0", "+Red Alert: 1")


def _mission_copy(fs2: Path, name: str, pattern: str, new: str) -> dict:
    """A scratch mod holding the coop mission as `name`, with the one text that matches `pattern`
    replaced by `new`. The archive entry is matched by its exact file name (QA XFA-9: a suffix
    glob could pick another mission ending in the same name)."""
    want = f"{MP_MISSION}.fs2".lower()
    for archive in sorted(p for p in fs2.iterdir() if p.suffix.lower() == ".vp"):
        for hit in vp.list_files(str(archive), f"*{MP_MISSION}.fs2")["files"]:
            if Path(hit["path"]).name.lower() != want:
                continue
            text = vp.read_file(archive, hit["path"]).decode("latin-1")
            text, n = re.subn(pattern, lambda _: new, text, flags=re.S)
            assert n == 1, f"{hit['path']} needs one match of {pattern} (FSO_TEST_MP_MISSION)"
            mod = scratch.create("multiplayer test mission")
            try:
                Path(mod["dirs"]["missions"], name).write_bytes(text.encode("latin-1"))
            except BaseException:
                scratch.remove(mod["name"])     # QA CR-11/XFA-8: no folder left on a failure
                raise
            return mod
    pytest.skip(f"{MP_MISSION}.fs2 is in no .vp archive of {fs2}")


def test_host_skips_a_red_alert_screen_the_way_its_continue_does(engine_env, live_match):
    """Issue #63: in multiplayer the red alert screen's Continue commits (multi_ts_commit_pressed),
    which the skip now does through ui.Briefing.commitToMission; the host must reach gameplay."""
    fs2, fso = engine_env
    mod = _red_alert_copy(Path(fs2))
    host = None
    try:
        host = launcher.launch(LaunchRequest(
            binary=str(fso), mods=[mod["name"], *MODS], match=live_match.id, role="host",
            skip_movies=True, dismiss_popups=True, pilot_mode="create", pilot_name="Hosty",
            mission="hra.fs2", skip_command_briefing=True, skip_briefing=True))
        hb = wait_hb(host["id"], lambda h: (h.get("mission_time") or 0) >= 1, "mission time",
                     timeout=300)
        assert hb["state"] == "GS_STATE_GAME_PLAY", hb
        assert hb["switches"]["skip_briefing"] == "done", hb
        lines = launcher.bridge_info(host["id"])["events"]
        assert any("skip red alert screen: commitToMission -> COMMIT_SUCCESS" in e
                   for e in lines), lines
        assert _pressed_when_ready(host["id"]), lines
    finally:
        try:
            if host:
                launcher.stop(host["id"])
        finally:
            scratch.remove(mod["name"])


def test_client_hosting_a_standalone_skips_a_red_alert_screen(engine_env, live_match):
    """QA CR-7/SL-9: the README's main topology. The client given --mission becomes the
    standalone's host (MULTIPLAYER_HOST, not master): its commit sends the post-briefing sync and
    its Launch the countdown packet."""
    fs2, fso = engine_env
    mod = _red_alert_copy(Path(fs2))
    srv = cli = None
    try:
        srv = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                            match=live_match.id, role="standalone",
                                            skip_movies=True, dismiss_popups=True))
        cli = launcher.launch(LaunchRequest(
            binary=str(fso), mods=[mod["name"], *MODS], match=live_match.id, role="client",
            skip_movies=True, dismiss_popups=True, pilot_mode="create", pilot_name="Alpha",
            mission="hra.fs2", skip_command_briefing=True, skip_briefing=True))
        hb = wait_hb(cli["id"], lambda h: (h.get("mission_time") or 0) >= 1, "mission time",
                     timeout=300)
        assert hb["state"] == "GS_STATE_GAME_PLAY" and hb["switches"]["skip_briefing"] == "done"
        lines = launcher.bridge_info(cli["id"])["events"]
        assert any("skip red alert screen: commitToMission -> COMMIT_SUCCESS" in e
                   for e in lines), lines
        assert _pressed_when_ready(cli["id"]), lines
    finally:
        try:
            for s in (cli, srv):
                if s:
                    launcher.stop(s["id"])
        finally:
            scratch.remove(mod["name"])
