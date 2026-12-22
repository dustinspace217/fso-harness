#!/bin/bash
# Run mutation tests where a mutant can harm nothing but mutants/.
#   bounded-run tests/mutate.sh "fsoctl.scope.*"
#
# A mutant is deliberately broken code. Unjailed, mutation runs have emptied a working folder,
# written into the user's real cache, and (2026-12-21) made systemd stop the user's desktop. In here:
#   --unshare-pid        the user's programs do not exist, so no signal can reach them
#   --tmpfs /run         no systemd, D-Bus, login manager, Wayland or sound socket
#   --unshare-net        no abstract sockets (X11's), no ports of the host, no network
#   --ro-bind / /        nothing on disk can change, except mutants/ and private /tmp and ~/.cache
#   --dir /run/fso-...   the mark tests/seal.py asks for: it refuses to run mutants without it
#   --die-with-parent    no mutant outlives the run; so a run started with & ends with its shell
# /tmp/.X11-unix has to exist with those permissions: Xvfb creates it only as root.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
command -v bwrap >/dev/null || { echo "mutate.sh: needs bubblewrap (bwrap)" >&2; exit 2; }
command -v mutmut >/dev/null || { echo "mutate.sh: needs mutmut" >&2; exit 2; }
# A mutant can also turn a bounded loop into one that takes all memory, and the kernel then ends
# desktop programs: start only under a memory limit (bounded-run sets one on its cgroup). A limit
# further up counts too, so where the desktop's own slice has one this does not notice.
limited() {
	local group
	group="/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)"
	while [ "$group" != /sys/fs/cgroup ] && [ "$group" != / ]; do
		[ "$(cat "$group/memory.max" 2>/dev/null || echo max)" = max ] || return 0
		group="${group%/*}"
	done
	return 1
}
if [ -z "${FSO_HARNESS_MUTATE_UNLIMITED:-}" ] && ! limited; then    # the switch: the tests of this script
	echo "mutate.sh: no memory limit here; start it as: bounded-run tests/mutate.sh $*" >&2
	exit 2
fi
# The jail has no graphics card, and NVIDIA's EGL library crashes Xvfb without one (seen 2026-12-22),
# so name Mesa's, which draws in software. Where that file is missing the system's choice stands.
mesa=/usr/share/glvnd/egl_vendor.d/50_mesa.json
if [ -r "$mesa" ]; then export __EGL_VENDOR_LIBRARY_FILENAMES="$mesa"; fi
mkdir -p "$root/mutants/mcp" "$HOME/.cache"    # mutants/mcp: see also_copy in pyproject.toml
exec bwrap --ro-bind / / --dev /dev --proc /proc \
	--tmpfs /tmp --perms 1777 --tmpfs /tmp/.X11-unix --tmpfs /run --dir /run/fso-harness-mutation-jail \
	--tmpfs "$HOME/.cache" \
	--ro-bind "$root" "$root" --bind "$root/mutants" "$root/mutants" \
	--unshare-user --unshare-pid --unshare-ipc --unshare-net --die-with-parent --new-session \
	--unsetenv DISPLAY --unsetenv WAYLAND_DISPLAY --unsetenv XAUTHORITY \
	--chdir "$root" mutmut run "$@"
