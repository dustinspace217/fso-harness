"""Probe for issue #61: which Windows input route reaches an engine on a session's own desktop?

A Windows harness session runs on a desktop of its own (fsoctl/platform/win_desktop.py): never
shown, never the desktop the user's keyboard and mouse go to. The input verbs (keys, click, drag,
move, scroll) refuse there. The November probe (docs/research/2026-11-16-xplat-vm-results.md,
probe 9) measured only POSTED KEY messages, which reached the engine only when its window was
the foreground one. This probe measures the rest, on a real engine started by fsoctl:

    mouse_move_posted     WM_MOUSEMOVE posted to the window: io.getMouseX/Y read it back
    mouse_button_posted   WM_LBUTTONDOWN posted: io.isMouseButtonDown(MOUSE_LEFT_BUTTON) reads it
    keys_posted           WM_KEYDOWN/WM_CHAR/WM_KEYUP for a callsign and Return, posted while the
                          pilot screen is up: did a pilot get made (state -> GS_STATE_MAIN_MENU)?
    keys_after_foreground the same keys after SetForegroundWindow from a thread on the session's
                          desktop (each desktop may keep its own foreground window)
    keys_after_attach_focus  the same keys after AttachThreadInput to the engine's thread,
                          SetActiveWindow and SetFocus (the handles they return are recorded)
    sendinput             SendInput from a thread on the session's desktop (expected to reach only
                          the desktop the user sees, so it is aimed at a harmless key: F24)
    also: repeated moves, a move posted with the button held, io.forceMousePosition from Lua,
    SetCursorPos, and an On Mouse Moved hook that records every position the engine saw (the
    hook exists in the 26.x builds this was run on; addHook with a missing name ends the session)

The key routes run in this order and stop at the first that makes the pilot, because a made pilot
leaves the screen they need. Every outcome and error text goes into the JSON line on stdout. A
measurement, never a failure: exit 0 whatever it finds. Results: docs/research/
2026-11-16-xplat-vm-results.md "Probe 13".

SetCursorPos and SendInput act on the desktop the user sees if Windows allows them (it refused
both here), so run this ONLY in the test VM, on its logged-in desktop, never on a working machine:

    python probes/xplat/win_session_input.py <engine exe>
"""
import ctypes
import json
import sys
import time
from ctypes import wintypes as wt
from pathlib import Path

# The checkout under test, not an installed fsoctl: run as a script, Python puts this folder (and
# site-packages) on the path, not the repo root (record_race.py does the same).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fsoctl import channel, game, launcher, session
from fsoctl.launcher import LaunchRequest
from fsoctl.platform import win_desktop

WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
MK_LBUTTON = 0x0001
VK_RETURN, VK_F24 = 0x0D, 0x87
INPUT_KEYBOARD, KEYEVENTF_KEYUP = 1, 0x0002
READY_WAIT_S = 120          # engine start to the pilot screen, software OpenGL in a VM
EFFECT_WAIT_S = 6           # posted input to a visible effect
MOVE_TO = (321, 123)        # client pixels; distinctive, inside a 1280x720 window

u = ctypes.WinDLL("user32", use_last_error=True)
u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u.PostMessageW.restype = wt.BOOL
u.SetForegroundWindow.argtypes = [wt.HWND]
u.SetForegroundWindow.restype = wt.BOOL
u.GetForegroundWindow.restype = wt.HWND
u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
u.SetCursorPos.restype = wt.BOOL
u.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
u.MapVirtualKeyW.restype = wt.UINT
u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
u.GetWindowThreadProcessId.restype = wt.DWORD
u.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
u.AttachThreadInput.restype = wt.BOOL
u.SetActiveWindow.argtypes = [wt.HWND]
u.SetActiveWindow.restype = wt.HWND
u.SetFocus.argtypes = [wt.HWND]
u.SetFocus.restype = wt.HWND
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
WM_SETFOCUS, WM_ACTIVATE, WA_ACTIVE = 0x0007, 0x0006, 1


class KEYBDINPUT(ctypes.Structure):
    """The keyboard half of INPUT (winuser.h); dwExtraInfo is pointer-sized."""
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    """INPUT with its union padded to the size of MOUSEINPUT, the largest member on x64."""
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


u.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
u.SendInput.restype = wt.UINT


def key_lparam(vk: int, up: bool) -> int:
    """lParam for a posted key message: repeat count 1, the scan code, and for key-up the
    previous-state and transition bits (as a real key press carries them)."""
    lp = 1 | (u.MapVirtualKeyW(vk, 0) << 16)
    return lp | (0xC0000000 if up else 0)


def post_keys(hwnd: int, text: str) -> bool:
    """Post each letter of text as key-down, character, key-up, then Return. True when every
    post was accepted (accepted is not the same as acted on: that is what the probe reads)."""
    ok = True
    for ch in text.upper():
        vk = ord(ch)
        ok &= bool(u.PostMessageW(hwnd, WM_KEYDOWN, vk, key_lparam(vk, False)))
        ok &= bool(u.PostMessageW(hwnd, WM_CHAR, ord(ch.lower()), key_lparam(vk, False)))
        ok &= bool(u.PostMessageW(hwnd, WM_KEYUP, vk, key_lparam(vk, True)))
        time.sleep(0.05)
    ok &= bool(u.PostMessageW(hwnd, WM_KEYDOWN, VK_RETURN, key_lparam(VK_RETURN, False)))
    ok &= bool(u.PostMessageW(hwnd, WM_KEYUP, VK_RETURN, key_lparam(VK_RETURN, True)))
    return ok


def state(ch) -> str:
    """The game state from the bridge's heartbeat ("" before the first one)."""
    return (ch.heartbeat() or {}).get("state", "")


def wait_state(ch, want: str, seconds: float) -> bool:
    """Poll the heartbeat until the state is `want`, for at most `seconds`."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if state(ch) == want:
            return True
        time.sleep(0.25)
    return False


def lua_value(sid: str, code: str) -> str:
    """Run Lua in the engine and return its stringified value (or the error text)."""
    try:
        return game.lua(sid, code).get("value", "")
    except Exception as e:     # a measurement: recorded, never raised
        return f"error: {e}"


def on_desk(sess, fn):
    """Run fn on the session's desktop; return (value, error text or None)."""
    try:
        return win_desktop.on_desktop(sess.desktop, fn), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def try_keys(r, s, name, before=None) -> bool:
    """One key route: optional `before` on the session's desktop, then the posted callsign.
    `s` holds the session's ch/sess/hwnd. Records the outcome under r[name]; True when the pilot
    screen was left."""
    ch, sess, hwnd = s["ch"], s["sess"], s["hwnd"]
    def act():
        pre = before() if before else None
        return {"pre": pre, "posted": post_keys(hwnd, "probe")}
    val, err = on_desk(sess, act)
    left = wait_state(ch, "GS_STATE_MAIN_MENU", EFFECT_WAIT_S)
    r[name] = {"reached": left, "detail": val, "error": err, "state_after": state(ch)}
    return left


HOOK_COUNTER = ("PROBE_MOVES = {} engine.addHook('On Mouse Moved', function() "
                "PROBE_MOVES[#PROBE_MOVES + 1] = io.getMouseX() .. ',' .. io.getMouseY() end) "
                "return 'hooked'")
HOOK_READ = ("return #PROBE_MOVES .. ' ' .. "
             "table.concat(PROBE_MOVES, ' ', 1, math.min(#PROBE_MOVES, 12))")


def mouse_routes(r, sid, sess, hwnd) -> None:
    """Posted mouse move and button-down, each read back through the engine's Lua. An
    On Mouse Moved hook (the one mods like axui keep their position with) records every
    position the engine saw, so a move that is overwritten at once still shows."""
    r["hook_install"] = lua_value(sid, HOOK_COUNTER)
    r["mouse_before"] = lua_value(sid, "return io.getMouseX() .. ',' .. io.getMouseY()")
    lp = MOVE_TO[0] | (MOVE_TO[1] << 16)
    _, err = on_desk(sess, lambda: u.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp))
    time.sleep(1)
    after = lua_value(sid, "return io.getMouseX() .. ',' .. io.getMouseY()")
    r["mouse_move_posted"] = {"after": after, "error": err,
                              "reached": after not in ("", r["mouse_before"]) and
                              not after.startswith("error")}
    def moves():
        for i in range(3):
            u.PostMessageW(hwnd, WM_MOUSEMOVE, 0, (MOVE_TO[0] + i) | (MOVE_TO[1] << 16))
            time.sleep(0.1)
    on_desk(sess, moves)
    early = lua_value(sid, "return io.getMouseX() .. ',' .. io.getMouseY()")
    time.sleep(1)
    late = lua_value(sid, "return io.getMouseX() .. ',' .. io.getMouseY()")
    r["mouse_moves_repeated"] = {"early": early, "late": late}
    forced = lua_value(sid, "io.forceMousePosition(400, 200) return 'ok'")
    time.sleep(1)
    pos = "return io.getMouseX() .. ',' .. io.getMouseY()"
    r["mouse_force_lua"] = {"call": forced, "after": lua_value(sid, pos)}
    r["hook_moves_after_posts"] = lua_value(sid, HOOK_READ)

    def set_cursor():
        ctypes.set_last_error(0)       # a successful call leaves the old error in place
        ok = bool(u.SetCursorPos(500, 300))
        return {"set": ok, "last_error": ctypes.get_last_error()}
    val, err = on_desk(sess, set_cursor)
    time.sleep(0.5)
    on_desk(sess, lambda: u.PostMessageW(hwnd, WM_MOUSEMOVE, 0, 200 | (100 << 16)))
    time.sleep(1)
    r["set_cursor_pos"] = {"detail": val, "error": err, "after": lua_value(sid, pos),
                           "hook_moves": lua_value(sid, HOOK_READ)}
    # Move and button-down posted back to back: SDL's leave tracking (TrackMouseEvent, posted at
    # once when the real cursor is elsewhere) is skipped while the button holds the capture, so
    # the position may stay where the move put it until the button-up.
    tgt = 700 | (500 << 16)

    def move_down():
        return (bool(u.PostMessageW(hwnd, WM_MOUSEMOVE, MK_LBUTTON, tgt))
                and bool(u.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, tgt)))
    on_desk(sess, move_down)
    time.sleep(1)
    held = lua_value(sid, pos + " .. ' ' .. tostring(io.isMouseButtonDown(MOUSE_LEFT_BUTTON))")
    on_desk(sess, lambda: u.PostMessageW(hwnd, WM_LBUTTONUP, 0, tgt))
    time.sleep(1)
    r["move_then_down"] = {"while_held": held, "after_up": lua_value(sid, pos),
                           "hook_moves": lua_value(sid, HOOK_READ)}
    _, err = on_desk(sess, lambda: u.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp))
    time.sleep(1)
    down = lua_value(sid, "return tostring(io.isMouseButtonDown(MOUSE_LEFT_BUTTON))")
    on_desk(sess, lambda: u.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp))
    r["mouse_button_posted"] = {"reached": down == "true", "value": down, "error": err}


def sendinput_route(r, sess) -> None:
    """SendInput of F24 (no game binding, no desktop effect) from the session's desktop."""
    def send():
        keys = (INPUT * 2)()
        for i, flags in enumerate((0, KEYEVENTF_KEYUP)):
            keys[i].type = INPUT_KEYBOARD
            keys[i].ki = KEYBDINPUT(VK_F24, 0, flags, 0, 0)
        sent = u.SendInput(2, keys, ctypes.sizeof(INPUT))
        return {"sent": sent, "last_error": ctypes.get_last_error()}
    val, err = on_desk(sess, send)
    r["sendinput"] = {"detail": val, "error": err}


def _call(fn, *a):
    """fn(*a) and the error it set: cleared first, since a successful Win32 call leaves the
    previous error in place (so each recorded error is that call's own)."""
    ctypes.set_last_error(0)
    return fn(*a), ctypes.get_last_error()


def _foreground(hwnd: int) -> dict:
    """SetForegroundWindow from the session desktop's thread, and whether it took."""
    ok, err = _call(u.SetForegroundWindow, hwnd)
    return {"set": bool(ok), "error": err, "foreground_is_engine": u.GetForegroundWindow() == hwnd}


def _attach_focus(hwnd: int) -> dict:
    """Attach to the engine's input queue, then foreground, active and focus; post the activate
    and focus messages SDL re-checks focus on; detach. SetActiveWindow/SetFocus return the window
    that had it before: None is no previous window OR a failure, so each call's error goes with
    it."""
    pid = wt.DWORD(0)
    engine_tid = u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    me = k32.GetCurrentThreadId()
    att, att_err = _call(u.AttachThreadInput, me, engine_tid, True)
    fg, fg_err = _call(u.SetForegroundWindow, hwnd)
    act, act_err = _call(u.SetActiveWindow, hwnd)
    foc, foc_err = _call(u.SetFocus, hwnd)
    out = {"attached": bool(att), "attach_error": att_err,
           "foreground": bool(fg), "foreground_error": fg_err,
           "active_before": act, "active_error": act_err,
           "focus_before": foc, "focus_error": foc_err,
           "foreground_is_engine": u.GetForegroundWindow() == hwnd}
    u.PostMessageW(hwnd, WM_ACTIVATE, WA_ACTIVE, 0)
    u.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
    time.sleep(0.3)
    if att:
        u.AttachThreadInput(me, engine_tid, False)
    return out


def key_routes(r, s, hwnd: int) -> None:
    """The three key routes in order, stopping at the first that makes the pilot."""
    if try_keys(r, s, "keys_posted"):
        return
    if try_keys(r, s, "keys_after_foreground", lambda: _foreground(hwnd)):
        return
    try_keys(r, s, "keys_after_attach_focus", lambda: _attach_focus(hwnd))


def main() -> int:
    """Start a hidden session at the pilot screen, run every route, print the JSON line."""
    r: dict = {"binary": sys.argv[1]}
    sid = None
    try:
        res = launcher.launch(LaunchRequest(binary=sys.argv[1], skip_movies=True,
                                            dismiss_popups=True, allow_eval=True, runtime_sec=600))
        sid = res["id"]
        sess = session.load(sid)
        ch = channel.Channel(sess)
        r["desktop"] = sess.desktop
        if not sess.desktop:
            # on_desktop(None) runs on the desktop this process is on: the user's (QA CR-6)
            r["error"] = "the session has no desktop of its own; nothing was tried"
            return 0
        r["pilot_screen"] = wait_state(ch, "GS_STATE_INITIAL_PLAYER_SELECT", READY_WAIT_S)
        wins, err = on_desk(sess, lambda: win_desktop.windows_of(sess.engine_pid or 0))
        r["windows"], r["windows_error"] = wins, err
        if not wins:
            return 0
        hwnd = wins[0]
        mouse_routes(r, sid, sess, hwnd)
        s = {"ch": ch, "sess": sess, "hwnd": hwnd}
        key_routes(r, s, hwnd)
        sendinput_route(r, sess)
    except Exception as e:
        r["error"] = f"{type(e).__name__}: {e}"
    finally:
        if sid:
            try:
                launcher.stop(sid)
            except Exception as e:
                r["stop_error"] = f"{type(e).__name__}: {e}"
        print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
