"""An unpacked release on disk, as `--appimage-extract` leaves it: squashfs-root/AppRun, a shell
script that execs bin/fs2_open_<ver> with $@ unquoted (the text below is the 25.0.1 release's)."""
from pathlib import Path

APPRUN = ('#!/bin/sh\nHERE=$(dirname $(readlink -f "${0}"))\n'
          'export LD_LIBRARY_PATH="${HERE}"/lib:"$LD_LIBRARY_PATH"\n'
          'exec "${HERE}"/bin/fs2_open_25_0_1_x64_SSE2 $@\n')


def release(root: Path, engine: bytes = b"\0-seed\0On Ship Damage\0",
            apprun: str = APPRUN, name: str = "AppRun") -> tuple[Path, Path]:
    """Write an unpacked release under `root` and return (launcher script, engine)."""
    (root / "bin").mkdir(parents=True, exist_ok=True)
    eng = root / "bin" / "fs2_open_25_0_1_x64_SSE2"
    eng.write_bytes(engine)
    eng.chmod(0o755)
    script = root / name
    script.write_text(apprun)
    script.chmod(0o755)
    return script, eng
