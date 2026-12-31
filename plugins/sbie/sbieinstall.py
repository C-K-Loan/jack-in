"""Installer type detection and the silent-flag table (design section 12.2, slice W2's pure part).

`detect(head, tail, name)` decides the installer type from BYTES (a bounded search of the first
4 MiB plus the overlay tail); nothing is unpacked outside the box. `archive` (by name, or a 7z
signature in a non-.exe) is unpacked by the pinned 7-Zip in the box, see `sbieflow`. An `.exe`
with the 7z signature (the 7-Zip setup itself) is an INSTALLER, kind `sfx7z`, run with
`/S /D=<dir>`.
`command(kind, exe, target)` builds the silent argv. Pure: boxd's Windows side feeds it the
bytes and runs the argv in the box.
"""

from __future__ import annotations

from . import sbiearch

__all__ = ["FLAGS", "HEAD_BYTES", "SIGNATURES", "command", "detect"]

HEAD_BYTES = 4 << 20
OLE = b"\xd0\xcf\x11\xe0"
# kind -> byte signature searched in the head + overlay; the first match in this order wins.
# An .msi is decided before this by its OLE magic.
SIGNATURES: tuple[tuple[str, bytes], ...] = (
    ("inno", b"Inno Setup Setup Data"),
    ("nsis", b"Nullsoft"),
    ("burn", b".wixburn"),
    ("installshield", b"InstallShield"),
    ("archive", b"7z\xbc\xaf\x27\x1c"),
)
# kind -> argv template; {exe} the staged installer, {dir} the fixed target dir in the box's view
FLAGS: dict[str, tuple[str, ...]] = {
    "inno": (
        "{exe}",
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/SP-",
        "/NORESTART",
        "/NOCANCEL",
        "/DIR={dir}",
    ),
    # /D must be last and unquoted (an NSIS rule)
    "nsis": ("{exe}", "/S", "/D={dir}"),
    # a 7z SFX .exe such as the 7-Zip setup (RC7 live log H): an installer taking NSIS-style flags
    "sfx7z": ("{exe}", "/S", "/D={dir}"),
    "msi": ("msiexec", "/a", "{exe}", "/qn", "TARGETDIR={dir}"),
    "msi_fallback": (
        "msiexec",
        "/i",
        "{exe}",
        "/qn",
        "/norestart",
        "ALLUSERS=2",
        "MSIINSTALLPERUSER=1",
        "INSTALLDIR={dir}",
    ),
    "installshield": ("{exe}", "/s", '/v"/qn INSTALLDIR=\\"{dir}\\""'),
    "burn": ("{exe}", "/quiet", "/norestart"),
}


def detect(head: bytes, tail: bytes = b"", name: str = "") -> str:
    """The installer kind, or `manual` (no silent mode: launch without flags). Pure, bounded."""
    if name.lower().endswith(".msi") and head.startswith(OLE):
        return "msi"
    if sbiearch.is_archive_name(name):
        return (
            "archive"  # 7-Zip runs inside the box (pinned console, `sbiearch`), never on the host
        )
    window = head[:HEAD_BYTES] + tail
    for kind, sig in SIGNATURES:
        if sig in window:
            return "sfx7z" if kind == "archive" and name.lower().endswith(".exe") else kind
    return "manual"


def command(kind: str, exe: str, target: str, log: str | None = None) -> list[str]:
    """The argv for `kind`; `manual` (or any kind without a table row) is just the exe, no flags.

    `log` (an Inno setup only): a box-view file for `/LOG=`, read back after the exit.
    """
    row = FLAGS.get(kind, ("{exe}",))
    argv = [a.replace("{exe}", exe).replace("{dir}", target) for a in row]
    return [*argv, f"/LOG={log}"] if log and kind == "inno" else argv
