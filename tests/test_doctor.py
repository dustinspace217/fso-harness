"""doctor (issue #95): what each workflow needs, against a made-up machine whose PATH, variables
and GPU the tests decide. Both systems' tables are checked on either system."""
import subprocess

import pytest

from fsoctl import cli, display, doctor, launcher, platform

TOOLS = ("systemd-run", "Xvfb", "weston", "Xwayland", "xdotool", "import", "identify", "magick",
         "tesseract", "cmake", "ss")
BUILDS = ("FSO_BIN", "FSO_BIN_DEBUG", "QTFRED_BIN")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A Linux machine that has everything; returns a function that takes programs away."""
    bindir = tmp_path / "bin"
    for folder in (bindir, tmp_path / "fs2", tmp_path / "run" / "systemd"):
        folder.mkdir(parents=True)
    (tmp_path / "run" / "systemd" / "private").touch()
    for name in (*TOOLS, *BUILDS):
        for file in (bindir / name, bindir / f"{name}.exe"):        # .exe: found on Windows
            file.write_text("", encoding="utf-8")
            file.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setenv("FS2PATH", str(tmp_path / "fs2"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    for name in BUILDS:
        monkeypatch.setenv(name, str(bindir / name))
    monkeypatch.setattr(platform, "NAME", "linux")
    monkeypatch.setattr(platform, "PREFS_PATH_ASCII_ONLY", False)
    monkeypatch.setattr(platform.scope, "room_for_engine", lambda: None)
    monkeypatch.setattr(display, "_has_render_node", lambda: True)
    monkeypatch.setattr(display, "_has_program", lambda name: (bindir / name).exists())

    def without(*names):
        for name in names:
            (bindir / name).unlink()
            (bindir / f"{name}.exe").unlink()
    return without


def _stopped(reply):
    return {w for w, ok in reply["ready"].items() if not ok}


def test_a_machine_with_everything_is_ready_for_everything(machine):
    r = doctor.doctor()
    assert r["ready"] == dict.fromkeys(doctor.WORKFLOWS, True) and r["missing"] == []
    assert r["found"] == [need.what for need in doctor._needs()] and r["platform"] == "linux"
    assert len(r["confirm"]) == 3


@pytest.mark.parametrize("gone, stopped, limited", [
    (("xdotool",), {"compare", "fred"}, {"launch", "replay"}),
    (("import",), {"compare"}, {"launch", "fred", "replay"}),
    (("identify",), {"compare"}, {"launch", "fred", "replay"}),
    (("magick",), {"compare"}, set()),
    (("Xvfb",), {"compare"}, {"launch", "validate", "fred", "replay"}),     # Weston serves these
    (("weston",), set(), {"launch", "validate", "fred", "replay"}),
    (("Xvfb", "Xwayland"), {"launch", "compare", "validate", "fred", "replay"},
     {"launch", "validate", "fred", "replay"}),
    (("tesseract",), set(), {"fred"}),
    (("cmake",), set(), {"build"}),
    (("ss",), set(), {"launch", "compare", "validate", "replay"}),
    (("systemd-run",), set(doctor.WORKFLOWS), set())])
def test_a_missing_program_stops_or_limits_the_right_workflows(machine, gone, stopped, limited):
    machine(*gone)
    r = doctor.doctor()
    assert _stopped(r) == stopped
    assert {w for row in r["missing"] for w in row.get("limits", ())} == limited
    assert all(any(g in row["why"].lower() for g in map(str.lower, gone)) for row in r["missing"])
    assert all(row["fix"] and (row["stops"] or row["lost"]) for row in r["missing"])


@pytest.mark.parametrize("name, stopped", [
    ("FS2PATH", {"launch", "compare", "validate", "fred", "replay"}), ("FSO_BIN", {"launch"}),
    ("FSO_BIN_DEBUG", set()), ("QTFRED_BIN", {"fred"}),
    ("XDG_RUNTIME_DIR", set(doctor.WORKFLOWS))])
def test_a_variable_that_is_not_set_or_names_nothing(machine, monkeypatch, tmp_path, name, stopped):
    (tmp_path / "file").write_text("", encoding="utf-8")
    for wrong_path in ("nowhere", "file" if name == "FS2PATH" else "fs2"):     # the wrong kind
        monkeypatch.setenv(name, str(tmp_path / wrong_path))
        assert stopped <= _stopped(doctor.doctor())
        assert any(row["what"].startswith(name) or "systemd" in row["what"]
                   for row in doctor.doctor()["missing"])
    # validate takes the debug build first, so one that is set and wrong stops it
    wrong = stopped | {"validate"} if name == "FSO_BIN_DEBUG" else stopped
    assert _stopped(doctor.doctor()) == wrong
    monkeypatch.delenv(name)
    r = doctor.doctor()
    assert _stopped(r) == stopped
    assert name in r["missing"][0]["why"]


def test_every_row_says_what_to_do_and_what_is_lost(machine):
    for need in doctor._needs():
        assert need.what and need.fix and (need.stops or need.limits)
        assert bool(need.limits) == bool(need.lost), need.what


def test_replay_hears_which_recordings_it_cannot_run(machine):
    # it takes the recording's own display and falls back to no other (QA WP-1)
    machine("weston")
    r = doctor.doctor("replay")
    assert r["ready"] == {"replay": True}
    assert [row["lost"] for row in r["missing"]] == ["replays of what was recorded on Weston"]


def test_renderer_compare_wants_the_engine_variable(machine, monkeypatch):
    monkeypatch.delenv("FSO_BIN")
    r = doctor.doctor("compare")
    assert r["ready"] == {"compare": True} and "renderer_compare" in r["missing"][0]["lost"]


def test_a_run_folder_that_cannot_be_made(machine, monkeypatch, tmp_path):
    monkeypatch.setenv("FSO_HARNESS_RUNTIME", str(tmp_path / "locked" / "a" / "b"))
    (tmp_path / "locked").mkdir()
    real = doctor.os.access
    monkeypatch.setattr(doctor.os, "access", lambda p, mode: str(p) != str(tmp_path / "locked")
                        and real(p, mode))
    row, = doctor.doctor("launch")["missing"]
    assert row["what"] == "a run folder" and f"{tmp_path / 'locked'} cannot be" in row["why"]
    assert not (tmp_path / "locked" / "a").exists()


def test_a_runtime_folder_without_a_user_systemd(machine, tmp_path):
    (tmp_path / "run" / "systemd" / "private").unlink()
    r = doctor.doctor("build")
    assert r["ready"] == {"build": False} and "no systemd user session" in r["missing"][0]["why"]


def test_no_build_at_all_stops_validate(machine, monkeypatch):
    monkeypatch.delenv("FSO_BIN")
    monkeypatch.delenv("FSO_BIN_DEBUG")
    assert _stopped(doctor.doctor()) == {"launch", "validate"}


@pytest.mark.linux
def test_a_build_that_cannot_be_run(machine, tmp_path):
    (tmp_path / "bin" / "QTFRED_BIN").chmod(0o644)
    r = doctor.doctor("fred")
    assert r["ready"] == {"fred": False}
    assert r["missing"][0]["why"].endswith("may not be run (chmod +x)")


def test_one_workflow_hears_only_of_its_own_needs(machine):
    machine("xdotool", "tesseract", "magick")
    r = doctor.doctor("launch")
    assert r["ready"] == {"launch": True}
    assert [(row["what"], row["stops"], row["limits"]) for row in r["missing"]] == [
        ("xdotool", [], ["launch"])]
    r = doctor.doctor("compare")
    assert r["ready"] == {"compare": False}
    assert [(row["what"], row["stops"]) for row in r["missing"]] == [
        ("xdotool", ["compare"]), ("magick", ["compare"])]
    assert all("limits" not in row for row in r["missing"])


def test_windows_needs_no_linux_program_and_has_no_editor(machine, monkeypatch):
    machine(*(t for t in TOOLS if t not in ("magick", "cmake")))
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setattr(platform, "NAME", "windows")
    r = doctor.doctor()
    assert _stopped(r) == {"fred"} and [row["what"] for row in r["missing"]] == ["Linux"]
    assert r["found"] == ["FS2PATH", "FSO_BIN", "FSO_BIN_DEBUG or FSO_BIN", "FSO_BIN_DEBUG",
                          "a run folder", "free memory", "magick", "cmake"]
    machine("magick", "cmake")
    for name in ("FS2PATH", "FSO_BIN", "FSO_BIN_DEBUG"):
        monkeypatch.delenv(name)
    r = doctor.doctor()
    assert [(row["what"], row["stops"]) for row in r["missing"]] == [
        ("Linux", ["fred"]), ("FS2PATH", ["launch", "compare", "validate", "fred", "replay"]),
        ("FSO_BIN", ["launch"]), ("FSO_BIN_DEBUG or FSO_BIN", ["validate"]),
        ("FSO_BIN_DEBUG", []), ("magick", ["compare"]), ("cmake", [])]


def test_another_system_is_not_ready_for_anything(machine, monkeypatch):
    # sessions there fall through to the systemd modules and fail
    machine("systemd-run")
    monkeypatch.setattr(platform, "NAME", "macos")
    assert _stopped(doctor.doctor()) == set(doctor.WORKFLOWS)


def test_what_a_launch_refuses_before_it_starts_is_in_the_answer(machine, monkeypatch, tmp_path):
    # QA CR-1, CR-2: refusals that are not about a program: doctor said ready
    monkeypatch.setattr(platform, "PREFS_PATH_ASCII_ONLY", True)
    monkeypatch.setenv("FSO_HARNESS_RUNTIME", str(tmp_path / "Jos\u00e9"))
    monkeypatch.setattr(platform.scope, "room_for_engine", lambda: "only 3 GB available")
    r = doctor.doctor()
    assert _stopped(r) == set(doctor.WORKFLOWS) - {"build"}
    folder, memory = r["missing"]
    assert "outside ASCII" in folder["why"] and "FSO_HARNESS_RUNTIME" in folder["fix"]
    assert memory["why"] == "only 3 GB available"
    assert not (tmp_path / "Jos\u00e9").exists()


@pytest.mark.parametrize("error", [PermissionError(13, "Permission denied", "/run/user/1"),
                                   cli.HarnessError(6, "Permission denied")])
@pytest.mark.parametrize("module, name", [(launcher, "_check_run_folder"),
                                          (platform.scope, "room_for_engine"),
                                          (doctor.compare, "_magick")])
def test_a_check_that_may_not_look_is_a_row_not_the_end(machine, monkeypatch, module, name, error):
    # QA CR-3: on Python 3.12 a path in another user's folder raises PermissionError
    def refused():
        raise error
    monkeypatch.setattr(module, name, refused)
    row, = doctor.doctor()["missing"]
    assert "Permission denied" in row["why"] and row["stops"]


@pytest.mark.parametrize("workflow, said", [("launch", ["FS2PATH's contents"]),
                                            ("replay", ["FS2PATH's contents", "its recording"]),
                                            ("build", ["own compiler"])])
def test_it_says_what_it_did_not_look_at(machine, workflow, said):
    texts = doctor.doctor(workflow)["confirm"]
    assert len(texts) == len(said) and all(a in b for a, b in zip(said, texts, strict=True))


def test_a_workflow_it_does_not_know_is_refused(machine):
    with pytest.raises(cli.HarnessError) as e:
        cli.build_parser().parse_args(["doctor", "--for", "lunch"])
    assert "lunch" in e.value.message


def test_it_starts_nothing_and_missing_pieces_are_no_failure(machine, monkeypatch, tmp_path):
    machine("Xvfb", "magick")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started a program"))
    monkeypatch.setattr(display, "_free_video_memory_mib", lambda: pytest.fail("ran nvidia-smi"))
    before = sorted(tmp_path.rglob("*"))
    result, code = cli._run(cli.build_parser().parse_args(["doctor"]))
    assert code == 0 and result["ok"] is True and result["ready"]["compare"] is False
    assert sorted(tmp_path.rglob("*")) == before
