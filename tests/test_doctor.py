"""doctor (issue #95): what each workflow needs, against a made-up machine whose PATH, variables
and GPU the tests decide. Both systems' tables are checked on either system."""
import subprocess

import pytest

from fsoctl import cli, display, doctor, platform

TOOLS = ("systemd-run", "Xvfb", "weston", "Xwayland", "xdotool", "import", "identify", "magick",
         "tesseract", "cmake")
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
    assert len(r["found"]) == len(doctor.NEEDS)


@pytest.mark.parametrize("gone, stopped, limited", [
    (("xdotool",), {"compare", "fred"}, {"launch", "replay"}),
    (("import",), {"compare"}, {"launch", "fred", "replay"}),
    (("identify",), {"compare"}, {"launch", "fred", "replay"}),
    (("magick",), {"compare"}, set()),
    (("Xvfb",), {"compare"}, set()),                                # Weston serves the others
    (("weston",), set(), {"launch", "validate", "fred", "replay"}),
    (("Xvfb", "Xwayland"), {"launch", "compare", "validate", "fred", "replay"},
     {"launch", "validate", "fred", "replay"}),
    (("tesseract",), set(), {"fred"}),
    (("cmake",), set(), {"build"}),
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
    monkeypatch.setenv(name, str(tmp_path / "nowhere"))
    # validate takes the debug build first, so one that is set and wrong stops it
    wrong = stopped | {"validate"} if name == "FSO_BIN_DEBUG" else stopped
    assert _stopped(doctor.doctor()) == wrong
    monkeypatch.delenv(name)
    r = doctor.doctor()
    assert _stopped(r) == stopped
    assert name in r["missing"][0]["why"]


def test_no_build_at_all_stops_validate(machine, monkeypatch):
    monkeypatch.delenv("FSO_BIN")
    monkeypatch.delenv("FSO_BIN_DEBUG")
    assert _stopped(doctor.doctor()) == {"launch", "validate"}


@pytest.mark.linux
def test_a_build_that_cannot_be_run(machine, tmp_path):
    (tmp_path / "bin" / "QTFRED_BIN").chmod(0o644)
    r = doctor.doctor("fred")
    assert r["ready"] == {"fred": False} and r["missing"][0]["why"].endswith("is not executable")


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


def test_it_starts_nothing_and_missing_pieces_are_no_failure(machine, monkeypatch, tmp_path):
    machine("Xvfb", "magick")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started a program"))
    before = sorted(tmp_path.rglob("*"))
    result, code = cli._run(cli.build_parser().parse_args(["doctor", "--for", "compare"]))
    assert code == 0 and result["ok"] is True and result["ready"] == {"compare": False}
    assert sorted(tmp_path.rglob("*")) == before
