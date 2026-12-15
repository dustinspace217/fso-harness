#!/usr/bin/env bash
# Register the fso-harness MCP server with Claude Code at USER scope (every project).
# Run setup.sh first. Remove again with: claude mcp remove --scope user fso-harness
#
# The harness's environment is baked into the registration with -e. WHY: Claude Code starts a
# stdio MCP server with its own process environment (read from the 2.1.296 binary), not with
# the shell you registered from. A session started from a desktop launcher or a service has no
# FS2PATH or FSO_BIN, and every tool would then fail with "FS2PATH is not set". Re-run this
# script after moving the game folder or the binaries; the old registration is replaced, so every
# optional variable below has to be set again on each run.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -x "${HERE}/.venv/bin/python" ] || { echo "run ${HERE}/setup.sh first"; exit 1; }

missing=""
[ -n "${FS2PATH:-}" ] || missing="${missing} FS2PATH"
[ -n "${FSO_BIN:-}" ] || missing="${missing} FSO_BIN"
if [ -n "${missing}" ]; then
	echo "not registered: export${missing} first (the registration stores them)" >&2
	exit 2
fi

envargs=(-e "FS2PATH=${FS2PATH}" -e "FSO_BIN=${FSO_BIN}")
stored="FS2PATH=${FS2PATH} FSO_BIN=${FSO_BIN}"
# The optional ones, each stored when it is set (the same list as register.ps1, plus four that only
# Linux has a use for: matches, the sandbox's root and mod folders, and the Vulkan driver file,
# which Windows looks up in its registry). Set in a shell only, none of them would reach a
# server Claude Code starts, and the messages that say to set one would be no help there.
for name in FSO_BIN_DEBUG QTFRED_BIN FSO_HARNESS_MAX_SESSIONS FSO_HARNESS_RUNTIME \
	FSO_HARNESS_NO_UPDATE_CHECK FSO_HARNESS_MAX_MATCHES FSO_HARNESS_SANDBOX_ROOT \
	FSO_HARNESS_MOD_FOLDERS VK_ICD_FILENAMES; do
	# ${!name} is the value of the variable whose name is in $name.
	if [ -n "${!name:-}" ]; then
		envargs+=(-e "${name}=${!name}")
		stored+=" ${name}=${!name}"
	fi
done

# Replace an existing registration so a re-run with new paths does not fail on "already exists".
claude mcp remove --scope user fso-harness >/dev/null 2>&1 || true
# The name goes BEFORE the -e list: -e takes any number of values, so a name placed after it
# is read as one more KEY=value and rejected ("Invalid environment variable format").
claude mcp add --scope user fso-harness "${envargs[@]}" -- "${HERE}/.venv/bin/python" "${HERE}/server.py"
echo "registered with ${stored}"
echo "Restart Claude Code to pick it up; check with: claude mcp list"
