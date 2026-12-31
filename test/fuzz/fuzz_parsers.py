"""Atheris harnesses for the parsers that read raw bytes from a file. Not run by the gate.

    python test/fuzz/fuzz_parsers.py {profile|manifest} [libFuzzer options]

Each target takes any bytes and lets only the documented error through; anything else is a crash.
"""

import contextlib
import io
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cct import config, pluginmanifest, privdirs  # noqa: E402
from cct.errors import CctError  # noqa: E402


def _file(d: str, name: str, data: bytes) -> pathlib.Path:
    path = pathlib.Path(d, name)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def profile(d: str, data: bytes) -> None:
    """`Config.from_env` with these bytes as the profile; HOME is the throwaway folder."""
    path = _file(d, "profile", data)
    with contextlib.suppress(CctError), contextlib.redirect_stderr(io.StringIO()):
        config.Config.from_env({"HOME": d, "CCT_PROFILE": os.fspath(path)})


def manifest(d: str, data: bytes) -> None:
    """A plugin folder with these bytes as its `plugin.json`."""
    path = _file(d, "p/plugin.json", data)
    with contextlib.suppress(pluginmanifest.ManifestError):
        pluginmanifest.load(path.parent)


TARGETS = {f.__name__: f for f in (profile, manifest)}


def main(argv: list[str], targets: dict = TARGETS) -> None:
    """Fuzz the target named first; the rest of the arguments go to libFuzzer."""
    import atheris  # only the nightly has it

    if len(argv) < 2 or argv[1] not in targets:
        name = pathlib.Path(argv[0]).name
        raise SystemExit(f"usage: {name} {{{'|'.join(targets)}}} [libFuzzer options]")
    target = targets[argv[1]]
    privdirs.add_root = lambda _path: None  # it keeps every root: memory would only grow
    with tempfile.TemporaryDirectory() as d:
        atheris.Setup([argv[0], *argv[2:]], lambda data: target(d, data))
        atheris.instrument_all()
        atheris.Fuzz()


if __name__ == "__main__":
    main(sys.argv)
