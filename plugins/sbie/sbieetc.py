r"""`python -m plugins.sbie.sbieetc render --out DIR`: the Windows-side files, names filled in.

The files in `etc/` hold `@DATA@`, `@PIPE@`, `@TASK@` and `@BOXD_TASK@` where this tree's names go
(`sbienames`). Deploy the rendered copies, never the files of `etc/` themselves: a raw one points to
a path that does not exist and does nothing. Placeholders in angle brackets, like `<USER_SID>`, stay
for the admin. `Cell.ini.template` has its own render (`sbieiso`). Writes files, installs nothing.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from . import sbienames

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["ETC", "main", "render_file"]

ETC = Path(__file__).resolve().parent / "etc"
OWN_RENDER = "Cell.ini.template"
_LEFT = re.compile(rb"@[A-Z_]+@")


def render_file(raw: bytes, names: sbienames.Names) -> bytes:
    """`raw` with the names filled in and nothing else changed; ValueError for one left over."""
    for key, value in (
        (b"@DATA@", names.data_root),
        (b"@PIPE@", names.pipe),
        (b"@TASK@", names.firewall_task),
        (b"@BOXD_TASK@", names.boxd_task),
    ):
        raw = raw.replace(key, value.encode())
    left = _LEFT.search(raw)
    if left:
        raise ValueError(f"not filled in: {left[0].decode()}")
    return raw


def main(argv: list[str], out: Callable[[str], object], etc: Path = ETC) -> int:
    """Write every file into a new or empty folder; 0 done, 2 refused (then nothing is written)."""
    ap = argparse.ArgumentParser(prog="python -m plugins.sbie.sbieetc", exit_on_error=False)
    ap.add_argument("verb", choices=["render"])
    ap.add_argument("--out", required=True, type=Path, help="a new or empty folder")
    try:
        args = ap.parse_args(argv)
        names = sbienames.load()
        done = {
            f.name: render_file(f.read_bytes(), names)
            for f in sorted(etc.iterdir())
            if f.name != OWN_RENDER
        }
        args.out.mkdir(exist_ok=True)
        if any(args.out.iterdir()):
            raise ValueError("the folder is not empty")  # noqa: TRY301
        for name, raw in done.items():
            (args.out / name).write_bytes(raw)  # bytes: Windows must not change the line ends
    except (argparse.ArgumentError, SystemExit, ValueError, OSError) as exc:
        out(f"render: {exc}")
        return 2
    out("\n".join(done))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], print))
