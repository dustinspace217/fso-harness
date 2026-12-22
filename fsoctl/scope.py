"""Named systemd user scopes: the resource ceiling and the kill switch for every run.

WHY systemd-run --scope and not bounded-run: we need a KNOWN unit name so `stop` and `status` can
find the run later from another process; stopping the scope reaps the runner, Xvfb and the engine
together (cgroup), which a process-group kill does not guarantee. Caps follow bounded-run's idea
(a share of MemAvailable, no swap, CPU and task ceilings) plus a runtime limit.

All of them, builds and match holders included, sit in one systemd slice with a memory limit of its
own (command()): a session's or build's ceiling is a share of what was free at ITS start, so
several started together were promised more than the machine has.
"""
import errno
import os
import shutil
import subprocess
import time
from pathlib import Path

from .errors import EXIT_ENGINE, EXIT_LAUNCH, EXIT_REFUSED, HarnessError

_MEM_FLOOR_KB = 2 * 1024 * 1024
_MEM_SHARE = 0.60
_MEM_RESERVE_KB = 8 * 1024 * 1024   # left for the desktop whatever the share says
# WHY this name: a dash nests a slice, so this one is inside app.slice, where the scopes were
# before; beside app.slice it would get as much CPU as all the desktop's programs together. The
# runs now share one part of app.slice's CPU where each had its own, so when the desktop is busy
# they get less than before.
SLICE = "app-fsoharness.slice"
_CGROUPS = Path("/sys/fs/cgroup")
_LOCK_WAIT = 30.0     # seconds to wait while another start sets the shared limit (milliseconds)
_START_TIMEOUT = 10.0
_KILL_WAIT = 10.0     # seconds to wait for a SIGKILLed scope to end
POLITE_STOP_SEC = 20  # stop()'s wait for `systemctl stop` before it escalates to SIGKILL
# States in which nothing of the scope is left running, as `systemctl is-active` prints them.
_GONE_STATES = ("inactive", "failed", "unknown")


def _meminfo_kb(*fields: str) -> dict[str, int]:
    """Return the named /proc/meminfo fields in KiB; raise if any is missing."""
    found: dict[str, int] = {}
    with open("/proc/meminfo", encoding="utf-8") as f:
        for line in f:
            key = line.split(":")[0]
            if key in fields:
                found[key] = int(line.split()[1])
    missing = [k for k in fields if k not in found]
    if missing:
        raise HarnessError(EXIT_LAUNCH, f"cannot read {', '.join(missing)} from /proc/meminfo",
                           "is /proc mounted?")
    return found


def _mem_available_kb() -> int:
    """Return MemAvailable from /proc/meminfo in KiB."""
    return _meminfo_kb("MemAvailable")["MemAvailable"]


def mem_cap_kb() -> int:
    """Return the memory ceiling a new scope gets: the share of MemAvailable, never into the
    reserve."""
    avail = _mem_available_kb()
    return max(_MEM_FLOOR_KB, min(int(avail * _MEM_SHARE), avail - _MEM_RESERVE_KB))


def room_for_engine() -> str | None:
    """Return why a new run must not start now, or None when the box has room.

    The check the per-scope ceiling cannot make: the ceiling is a share of MemAvailable at launch,
    which says nothing about the desktop needing memory of its own.

    WHY available RAM only, and no test of swap: a free-swap test stood here until 2026-11-11 and
    was removed at Dustin's direction. Swap on the workstation is often nearly full while plenty of
    RAM is available, so that test refused launches the machine could carry. MemAvailable is the
    kernel's own estimate of what a new process can take without swapping.

    What this does NOT cover: on 2026-10-16 an 11 GB engine inside a correct ceiling pushed a
    full-swap box into a global OOM that killed Firefox. A ceiling of 11 GB or more means at
    least about 18 GB was available at launch, so this test would have let that launch through;
    only the removed swap test would have refused it. The check is also per launch; what all
    harness runs take together is the slice's limit (command()).
    """
    avail = _mem_available_kb()
    if avail - _MEM_RESERVE_KB < _MEM_FLOOR_KB:
        return (f"only {avail // 1048576} GB available with {_MEM_RESERVE_KB // 1048576} GB "
                "reserved for the desktop")
    return None


def caps(runtime_sec: int = 1800, cpu_cores: int = 8, tasks: int = 512,
         mem_kb: int | None = None) -> list[str]:
    """Return systemd scope properties capping memory, swap, CPU, task count and runtime."""
    if mem_kb is None:
        mem_kb = mem_cap_kb()
    return [f"MemoryMax={mem_kb}K", "MemorySwapMax=0", f"CPUQuota={cpu_cores * 100}%",
            f"TasksMax={tasks}", f"RuntimeMaxSec={runtime_sec}"]


def _slice_held_kb() -> tuple[int, int]:
    """Return what the slice holds in KiB: (what cannot be dropped at once, that without file cache
    still to be written). (0, 0) when there is no such slice or no accounting; raises when it
    cannot be read, because a limit set as if nothing were held would end what runs.

    WHY not all it holds: MemAvailable counts file cache and reclaimable kernel memory as free
    already, and the slice keeps the cache of runs long ended (4 GB of it, with none running).
    Shared memory and tmpfs files are in neither and stay in both figures.
    """
    hint = "is systemd --user running? `systemctl --user status`"
    r = subprocess.run(["systemctl", "--user", "show", SLICE, "-p", "ControlGroup", "--value"],
                       capture_output=True, text=True, timeout=10, check=False)
    if r.returncode != 0:
        raise HarnessError(EXIT_LAUNCH, f"cannot ask systemd for {SLICE}: {r.stderr.strip()}", hint)
    if not r.stdout.strip():
        return 0, 0
    group = _CGROUPS / r.stdout.strip().lstrip("/")
    try:
        held = int((group / "memory.current").read_text(encoding="utf-8"))
        stat = dict(line.split() for line in
                    (group / "memory.stat").read_text(encoding="utf-8").splitlines())
        back = sum(int(stat[k]) for k in ("inactive_file", "active_file", "slab_reclaimable"))
        unwritten = int(stat["file_dirty"]) + int(stat["file_writeback"])
    except (OSError, KeyError, ValueError) as e:
        # the group went between the question and the read, or has no memory accounting
        if isinstance(e, OSError) and e.errno in (errno.ENOENT, errno.ENODEV):
            return 0, 0
        raise HarnessError(EXIT_LAUNCH, f"cannot read what {SLICE} holds: {e!r}", hint) from e
    kept = max(0, held - back)
    return min(held, kept + unwritten) // 1024, kept // 1024


def _lock_dir() -> Path:
    """Return the user's runtime folder, the same for every runtime root and checkout."""
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


def _limit_slice() -> None:
    """Set what all harness scopes may hold together: what they hold now, plus what is free less
    the desktop's reserve. Raises when there is no room for another run, or systemd refuses.

    Set at every start, because what is free changes and systemd keeps the last value.
    - What is held is read BEFORE what is free: a run that grows in between then makes the limit
      smaller, not larger (QA XA-2).
    - Never under what cannot be dropped: set below file cache that was not on disk yet, it killed
      the process that wrote it; below cache that was, nothing happened (measured 2026-12-21).
    - One start at a time, whatever its runtime root: a figure read earlier must not be set later.
    - It stays until the next start. Memory the desktop takes after that is not taken off it, and
      memory the desktop gives back is not added.
    Over the limit the kernel ends the largest single PROCESS inside the slice (sessions and builds
    have the same oom_score_adj: runner.make_first_oom_victim, build.py). That can be an engine
    when it was a build of many small compilers that grew. Where systemd-oomd watches user slices
    (Fedora), it may end a whole scope first. The limit is there to save the desktop's programs;
    each scope's own ceiling still stands. Not in it: runs of a harness older than this, which are
    outside the slice, and memory a graphics driver does not charge to the process.
    """
    from . import session  # noqa: PLC0415 - session imports platform, which imports this module
    with session.file_lock(_lock_dir() / "fso-harness-memory.lock", _LOCK_WAIT):
        held, kept = _slice_held_kb()
        reason = room_for_engine()
        if reason:
            raise HarnessError(EXIT_REFUSED, f"no memory room for another run: {reason}",
                               "close other programs, or sessions (`fsoctl stop <id>`), and try "
                               "again")
        # at least the floor: what is free may have dropped since room_for_engine looked
        room = max(_mem_available_kb() - _MEM_RESERVE_KB, _MEM_FLOOR_KB)
        r = subprocess.run(["systemctl", "--user", "set-property", "--runtime", SLICE,
                            f"MemoryMax={max(kept + room, held)}K"],
                           capture_output=True, text=True, timeout=10, check=False)
    if r.returncode != 0:
        raise HarnessError(EXIT_LAUNCH, "cannot set the memory limit all harness runs share: "
                           f"{r.stderr.strip()}",
                           "is systemd --user running? `systemctl --user status`")


def command(unit: str, props: list[str]) -> list[str]:
    """Return the systemd-run command that runs what follows it in a new named scope, inside the
    slice all harness scopes share, whose memory limit this sets first."""
    _limit_slice()
    cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--slice={SLICE}",
           "--unit", unit]
    for p in props:
        cmd += ["-p", p]
    return cmd


def _wait_active(unit: str, proc: subprocess.Popen, log_path: Path) -> None:
    """Block (bounded) until systemd reports the scope active; raise if systemd-run exits first.

    WHY: systemd-run registers the scope over D-Bus after Popen returns, so a caller that checks
    is_active() straight away can see a live session as dead (found in Task 7's engine test).
    """
    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise HarnessError(EXIT_LAUNCH, f"systemd-run exited with status {proc.returncode}",
                               f"see {log_path}")
        if is_active(unit):
            return
        time.sleep(0.05)
    raise HarnessError(EXIT_LAUNCH, f"scope {unit} did not become active in {_START_TIMEOUT:.0f}s",
                       "is systemd --user running? `systemctl --user status`")


def start(unit: str, argv: list[str], env: dict, log_path: Path,
          props: list[str]) -> subprocess.Popen:
    """Start `argv` inside a new named scope, detached; return the Popen of `argv` itself.

    Returns only once the scope is active. systemd-run --scope runs the command in its own
    process, so the Popen's pid is the command (checked 2026-10-12: comm "sleep", cgroup
    fso-harness-<id>.scope). A caller that outlives the scope can wait() on it to reap it;
    `fsoctl launch` exits while its runner keeps going, so it simply drops it.
    """
    if shutil.which(argv[0], path=env.get("PATH")) is None:
        raise HarnessError(EXIT_LAUNCH, f"not an executable: {argv[0]}", "check the binary path")
    cmd = command(unit, props)
    log = open(log_path, "ab")  # noqa: SIM115 - handed to the child, closed by the OS on exit
    try:
        proc = subprocess.Popen(cmd + argv, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        raise HarnessError(EXIT_LAUNCH, f"systemd-run failed: {e}",
                           "is systemd --user running?") from e
    finally:
        log.close()
    _wait_active(unit, proc, log_path)
    return proc


def is_active(unit: str) -> bool:
    """Return True while the scope exists and is running."""
    r = subprocess.run(["systemctl", "--user", "is-active", "--quiet", f"{unit}.scope"],
                       timeout=10, check=False)
    return r.returncode == 0


def active_units() -> list[str]:
    """Return every harness session scope systemd has that is not yet gone, e.g.
    ["fso-harness-s1a2b3c4d.scope"]: active, activating or deactivating, from any runtime root.

    Raises EXIT_LAUNCH if systemctl fails, so callers never read "none running" from an error.
    """
    r = subprocess.run(["systemctl", "--user", "list-units", "fso-harness-s*",
                        "--state=active,activating,deactivating", "--plain", "--no-legend"],
                       capture_output=True, text=True, timeout=10, check=False)
    if r.returncode != 0:
        raise HarnessError(EXIT_LAUNCH, f"cannot list harness scopes: {r.stderr.strip()}",
                           "is systemd --user running? `systemctl --user status`")
    return [line.split()[0] for line in r.stdout.splitlines() if line.strip()]


def state(unit: str) -> str:
    """Return systemd's state word for the scope: "active", "deactivating", "inactive", ...

    `systemctl is-active` prints the state even when it exits non-zero; a unit systemd has never
    heard of (or has collected) prints "inactive" (checked 2026-10-12). Returns "" when systemctl
    printed nothing (e.g. the user manager is unreachable), which no caller treats as gone.
    """
    r = subprocess.run(["systemctl", "--user", "is-active", f"{unit}.scope"],
                       capture_output=True, text=True, timeout=10, check=False)
    return r.stdout.strip()


def is_gone(unit: str) -> bool:
    """Return True once the scope has fully ended, so nothing in it can still use its files.

    WHY not `not is_active()`: a scope whose stop is still running reports "deactivating" (and
    is-active exits non-zero); its engine and Xvfb may still be alive (QA SL-2).
    """
    return state(unit) in _GONE_STATES


def _kill(unit: str) -> None:
    """SIGKILL every process in the scope, then wait (bounded) for systemd to finish it.

    Raises EXIT_ENGINE if the scope is still not gone after _KILL_WAIT seconds.
    """
    # --kill-whom defaults to "all" (systemctl(1)). The return code is ignored on purpose: it is
    # non-zero when the unit vanished between our check and the kill, which is the outcome we want;
    # the state check below decides success either way.
    _ = subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"],
                       capture_output=True, timeout=10, check=False)
    deadline = time.monotonic() + _KILL_WAIT
    while time.monotonic() < deadline:
        if is_gone(unit):
            return
        time.sleep(0.1)
    raise HarnessError(EXIT_ENGINE, f"scope {unit} is still running after SIGKILL",
                       f"check `systemctl --user status {unit}.scope`; a process stuck in the "
                       "kernel (D state) cannot be killed until its I/O finishes")


def stop(unit: str, timeout: float = POLITE_STOP_SEC) -> None:
    """Stop the scope (kills everything in it); succeeds if it is already gone.

    Polite stop first (SIGTERM, which SDL turns into a quit event); if that does not finish within
    `timeout` seconds, or systemctl reports failure, escalate to SIGKILL. WHY escalate ourselves:
    the user manager waits DefaultTimeoutStopUSec (45 s on this machine, checked 2026-10-12)
    before its own SIGKILL, and a hung engine never processes the quit event (QA SL-4 / CR-1).
    Raises EXIT_ENGINE only if the scope survives SIGKILL; never lets TimeoutExpired escape.
    """
    if is_gone(unit):
        return
    try:
        r = subprocess.run(["systemctl", "--user", "stop", f"{unit}.scope"], capture_output=True,
                           timeout=timeout, check=False)
        stopped = r.returncode == 0
    except subprocess.TimeoutExpired:
        stopped = False
    if stopped and is_gone(unit):
        return
    _kill(unit)
