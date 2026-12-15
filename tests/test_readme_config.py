"""The Claude Desktop config in the README is typed in by hand, so it has to be right as printed.

Born 2026-12-14: a Windows user's hand-written config named `mcpserver.py` (one backslash short of
`mcp\\server.py`), and the README had no example to copy.
"""
import json
import re
from pathlib import Path, PureWindowsPath

REPO = Path(__file__).resolve().parent.parent


def test_the_claude_desktop_example_names_files_the_setup_makes():
    text = (REPO / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)```", text, re.S)
    configs = [json.loads(b) for b in blocks if "mcpServers" in b]   # a lone backslash fails here
    assert len(configs) == 1
    server = configs[0]["mcpServers"]["fso-harness"]

    script = PureWindowsPath(server["args"][0])
    checkout = script.parent.parent
    assert (REPO / script.relative_to(checkout).as_posix()).is_file()

    # setup.ps1 is what creates the Python the example runs; compare with the path it builds.
    setup = (REPO / "mcp" / "setup.ps1").read_text(encoding="utf-8")
    assert "Join-Path $PSScriptRoot '.venv'" in setup and r"'Scripts\python.exe'" in setup
    python = checkout / "mcp" / ".venv" / "Scripts" / "python.exe"
    assert PureWindowsPath(server["command"]) == python

    # The two values register.ps1 refuses to go on without.
    assert set(server["env"]) == {"FS2PATH", "FSO_BIN"}
