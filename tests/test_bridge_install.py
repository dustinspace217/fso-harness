import contextlib
import errno
import os
from pathlib import Path

import pytest

from fsoctl import bridge_install, paths, session
from fsoctl.errors import EXIT_REFUSED, EXIT_TIMEOUT, HarnessError


@pytest.fixture(autouse=True)
def no_running_scopes(monkeypatch):
    """Unit tier: never ask the real systemd (an engine test elsewhere may be running)."""
    # bridge_install.scope, not fsoctl.scope: on Windows the product uses win_scope (issue #87)
    monkeypatch.setattr(bridge_install.scope, "active_units", lambda: [])


def test_install_copies_and_stamps(tmp_runtime, tmp_path):
    r = bridge_install.install(tmp_path)
    target = tmp_path / paths.BRIDGE_MOD
    assert r["updated"] is True
    assert (target / "data" / "scripts" / "fsoharness.lua").exists()
    assert (target / ".harness-version").read_text() == r["version"]


def test_install_is_noop_when_current(tmp_runtime, tmp_path):
    bridge_install.install(tmp_path)
    assert bridge_install.install(tmp_path)["updated"] is False


def test_install_replaces_stale_bridge(tmp_runtime, tmp_path):
    bridge_install.install(tmp_path)
    target = tmp_path / paths.BRIDGE_MOD
    (target / ".harness-version").write_text("old")
    # A unique marker, not a common word: the shipped Lua's own comments may say "stale".
    (target / "data" / "scripts" / "fsoharness.lua").write_text("-- FSOH-TAMPERED-7f3a")
    (target / "leftover.txt").write_text("x")
    r = bridge_install.install(tmp_path)
    assert r["updated"] is True
    assert "FSOH-TAMPERED-7f3a" not in (target / "data" / "scripts" / "fsoharness.lua").read_text()
    assert not (target / "leftover.txt").exists()


def _refuse_renames_of(monkeypatch, folder):
    """Make os.rename refuse to move `folder`, as Windows does while a file in it is open."""
    real = os.rename

    def rename(a, b):
        if Path(a) == folder:
            raise PermissionError(13, "Access is denied")
        real(a, b)
    monkeypatch.setattr(bridge_install.os, "rename", rename)


@pytest.mark.parametrize("busy_files_refuse", [True, False])
def test_a_bridge_that_is_held_open_is_not_replaced(tmp_runtime, tmp_path, monkeypatch,
                                                    busy_files_refuse):
    bridge_install.install(tmp_path)
    target = tmp_path / paths.BRIDGE_MOD
    (target / "leftover.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(bridge_install.platform, "BUSY_FILES_REFUSE", busy_files_refuse)
    monkeypatch.setattr(bridge_install.session, "_BUSY_GAP_SEC", 0)
    _refuse_renames_of(monkeypatch, target)
    # on Linux it is a real fault, and says what it is
    with pytest.raises(HarnessError if busy_files_refuse else PermissionError) as e:
        bridge_install.install(tmp_path)
    if busy_files_refuse:
        assert e.value.code == EXIT_REFUSED
        assert "FSO_HARNESS_RUNTIME" in e.value.hint
    assert (target / "leftover.txt").exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]


def _busy_at_first(monkeypatch, times, action):
    """Return `action` made to fail `times` times as a file in use does on Windows."""
    monkeypatch.setattr(bridge_install.platform, "BUSY_FILES_REFUSE", True)
    monkeypatch.setattr(bridge_install.session, "_BUSY_GAP_SEC", 0)
    left = [times]

    def tried(*a, **kw):
        if left[0]:
            left[0] -= 1
            raise PermissionError(13, "Access is denied")
        return action(*a, **kw)
    return tried


def test_a_file_in_use_for_a_moment_does_not_fail_the_refresh(tmp_runtime, tmp_path, monkeypatch):
    # a session that has just ended, or a virus scanner on files just written: each of the
    # refresh's two renames meets one
    bridge_install.install(tmp_path)
    (tmp_path / paths.BRIDGE_MOD / "leftover.txt").write_text("x", encoding="utf-8")
    real, seen = os.rename, set()

    def rename(a, b):
        if a not in seen:
            seen.add(a)
            raise PermissionError(13, "Access is denied")
        real(a, b)
    _busy_at_first(monkeypatch, 0, None)
    monkeypatch.setattr(bridge_install.os, "rename", rename)
    assert bridge_install.install(tmp_path)["updated"] is True
    assert len(seen) == 2


def test_the_hold_waits_for_a_file_in_use_and_looks_only_after_it_is_open(tmp_runtime, tmp_path,
                                                                          monkeypatch):
    bridge_install.install(tmp_path)
    order, current = [], bridge_install._current

    def opened(*a, **kw):
        order.append("open")
        return open(*a, **kw)

    def looked(*a):
        order.append("look")
        return current(*a)
    monkeypatch.setattr(bridge_install, "open", _busy_at_first(monkeypatch, 2, opened),
                        raising=False)
    monkeypatch.setattr(bridge_install, "_current", _busy_at_first(monkeypatch, 2, looked))
    with bridge_install.keep_open(tmp_path) as held:
        assert Path(held.name) == (tmp_path / paths.BRIDGE_MOD / bridge_install.VERSION_FILE)
    assert order == ["open", "look"]        # the other way round leaves a moment to replace it


def test_a_bridge_without_its_stamp_can_still_be_held(tmp_runtime, tmp_path):
    # install() takes such a folder as current (a copy made by a tool that skips dot files)
    bridge_install.install(tmp_path)
    (tmp_path / paths.BRIDGE_MOD / bridge_install.STAMP).unlink()
    assert bridge_install.install(tmp_path)["updated"] is False
    bridge_install.keep_open(tmp_path).close()


@pytest.mark.parametrize("change", ["edited", "gone"])
def test_a_bridge_replaced_while_the_session_starts_is_not_taken(tmp_runtime, tmp_path, change):
    bridge_install.install(tmp_path)
    target = tmp_path / paths.BRIDGE_MOD
    if change == "edited":
        (target / "leftover.txt").write_text("x", encoding="utf-8")
    else:
        target.rename(tmp_path / "elsewhere")
    with pytest.raises(HarnessError) as e:
        bridge_install.keep_open(tmp_path)
    assert e.value.code == EXIT_REFUSED
    assert "while this session was starting; launch again" in e.value.message
    if change == "edited":
        target.rename(tmp_path / "elsewhere")       # nothing is left open (Windows would refuse)


@pytest.mark.parametrize("busy_files_refuse", [True, False])
@pytest.mark.parametrize("current", [True, False])
def test_a_launch_holds_the_bridge_from_inside_the_install_lock(tmp_runtime, tmp_path, monkeypatch,
                                                                busy_files_refuse, current):
    if current:
        bridge_install.install(tmp_path)
    monkeypatch.setattr(bridge_install.platform, "BUSY_FILES_REFUSE", busy_files_refuse)
    keep_open, files = bridge_install.keep_open, []

    def kept(fs2):
        # another launch cannot come in between: the lock is still held
        with pytest.raises(HarnessError) as e, \
                session.file_lock(bridge_install._lock_path(fs2), 0):
            pass
        assert e.value.code == EXIT_TIMEOUT
        files.append(keep_open(fs2))
        return files[-1]
    monkeypatch.setattr(bridge_install, "keep_open", kept)
    with contextlib.ExitStack() as held:
        assert bridge_install.install(tmp_path, held)["updated"] is not current
        assert [f.closed for f in files] == ([False] if busy_files_refuse else [])
    assert all(f.closed for f in files)


def test_a_bridge_that_goes_while_it_is_read_is_not_current(tmp_runtime, tmp_path, monkeypatch):
    # seen on Windows with two launches at once from two state folders (each has its own lock)
    version = bridge_install.install(tmp_path)["version"]
    target = tmp_path / paths.BRIDGE_MOD

    def gone(root):
        raise FileNotFoundError(2, "No such file or directory", str(root))
    assert bridge_install._current(target, version) is True
    monkeypatch.setattr(bridge_install, "_tree_hash", gone)
    assert bridge_install._current(target, version) is False


@pytest.mark.parametrize("error", [FileNotFoundError(2, "gone"), FileExistsError(17, "there"),
                                   OSError(errno.ENOTEMPTY, "not empty")])
@pytest.mark.parametrize("which", ["the old one away", "the new one in"])
def test_two_refreshes_at_once_end_in_a_refusal_that_says_so(tmp_runtime, tmp_path, monkeypatch,
                                                             error, which):
    # two state folders, so two locks: the other launch moved the folder first
    bridge_install.install(tmp_path)
    target = tmp_path / paths.BRIDGE_MOD
    (target / "leftover.txt").write_text("x", encoding="utf-8")
    real = os.rename

    def rename(a, b):
        if Path(a if which == "the old one away" else b) == target and Path(a).name != "old":
            raise error
        real(a, b)
    monkeypatch.setattr(bridge_install.os, "rename", rename)
    with pytest.raises(HarnessError) as e:
        bridge_install.install(tmp_path)
    assert e.value.code == EXIT_REFUSED
    assert "another launch replaced the bridge" in e.value.message
    assert (target / "leftover.txt").exists()           # the old one is back, or never left
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]


def test_the_same_version_put_there_by_another_launch_is_not_a_failure(tmp_runtime, tmp_path,
                                                                       monkeypatch):
    bridge_install.install(tmp_path)
    extra = tmp_path / paths.BRIDGE_MOD / "leftover.txt"
    extra.write_text("x", encoding="utf-8")

    def replaced_by_another(*a):
        extra.unlink()          # now it is the shipped one, installed and held by the other
        raise HarnessError(EXIT_REFUSED, "a file in it is in use", "")
    monkeypatch.setattr(bridge_install, "_replace", replaced_by_another)
    assert bridge_install.install(tmp_path)["updated"] is False


def test_a_temporary_folder_that_stays_does_not_hide_the_result(tmp_runtime, tmp_path, monkeypatch,
                                                                capsys):
    def busy(path):
        raise PermissionError(13, "Access is denied", str(path))
    monkeypatch.setattr(bridge_install.shutil, "rmtree", busy)
    assert bridge_install.install(tmp_path)["updated"] is True
    assert "could not remove the temporary folder" in capsys.readouterr().err


def test_a_version_file_that_is_not_text_is_replaced(tmp_runtime, tmp_path):
    bridge_install.install(tmp_path)
    (tmp_path / paths.BRIDGE_MOD / bridge_install.VERSION_FILE).write_bytes(bytes([0xFF, 0xFE, 0]))
    assert bridge_install.install(tmp_path)["updated"] is True
