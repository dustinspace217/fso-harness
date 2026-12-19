"""The session and match records' field lists, pinned (issue #31 QA CR-4).

Every checkout of fso-harness on a machine shares one runtime folder, and an older copy refuses a
record with a field it does not know (session.from_record, match._from_record). Adding a field
therefore breaks every older copy still running there: put a new value into an existing table
(Session.switches) instead. If a field really must be added, change this list on purpose and say
why in the commit.
"""
import json
from dataclasses import fields

import pytest

from fsoctl import match, paths, session
from fsoctl.errors import EXIT_REFUSED, HarnessError

SESSION_FIELDS = [
    "id", "kind", "binary", "fs2path", "mods", "mission", "renderer", "width", "height",
    "switches", "allow_eval", "extra_args", "scope", "display", "runner_pid", "runner_start",
    "engine_pid", "engine_start", "xvfb_pid", "display_server", "display_note", "weston_pid",
    "xwayland_pid", "gl_renderer", "created", "status", "exit_info", "desktop", "visible", "cwd",
    "ended_by", "runtime_sec", "memory_max", "match", "role", "port", "connect", "game_name",
    "closed", "network", "web_port", "web_user", "web_password", "sound", "sound_module",
    "window_pid", "prefs_root"]
MATCH_FIELDS = ["id", "scope", "network", "holder_pid", "holder_start", "created", "label",
                "status"]


def test_session_fields_are_pinned():
    assert [f.name for f in fields(session.Session)] == SESSION_FIELDS


def test_match_fields_are_pinned():
    assert [f.name for f in fields(match.Match)] == MATCH_FIELDS


def test_a_session_record_from_a_newer_copy_is_refused_with_its_field_named(tmp_runtime):
    s = session.new_session(kind="game", binary="/x", fs2path="/g", mods=[], mission="m",
                            renderer="opengl", width=1, height=1, switches={},
                            allow_eval=False, extra_args=[])
    f = paths.session_dir(s.id) / "session.json"
    rec = json.loads(f.read_text(encoding="utf-8"))
    rec["future"] = 1
    f.write_text(json.dumps(rec), encoding="utf-8")
    for read in (lambda: session.load(s.id), session.list_sessions):
        with pytest.raises(HarnessError) as e:
            read()
        assert e.value.code == EXIT_REFUSED and "future" in e.value.message


def test_a_match_record_from_another_copy_is_refused_with_its_field_named(tmp_runtime):
    # issue #31 QA FR-4(b)
    rec = {f: None for f in MATCH_FIELDS} | {"id": "m0000abcd", "created": 1.0, "future": 1}
    d = paths.match_dir("m0000abcd")
    d.mkdir(parents=True)
    (d / "match.json").write_text(json.dumps(rec), encoding="utf-8")
    for read in (lambda: match.load("m0000abcd"), match.list_matches):
        with pytest.raises(HarnessError) as e:
            read()
        assert e.value.code == EXIT_REFUSED and "future" in e.value.message
