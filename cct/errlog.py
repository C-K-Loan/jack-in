"""One structured error log per host: `<CCT_DIR>/errors.jsonl` (read with `cct errors`).

Before this, an error went wherever its code path happened to print: a pane, a systemd journal,
one of a dozen per-feature jsonl files, or nowhere. The 2026-12-08 error hunt had to read eleven
sources on three hosts to count 79 signatures. Every row here has the same five fields:

    ts (epoch seconds), host, component, signature, detail      (+ optional extras)

`signature` is the STABLE part (what went wrong, no names, ids or numbers); `detail` carries the
variable part. That split is what lets `cct errors --by-signature` count without guessing.

Stdlib only and import-free of the rest of cct ON PURPOSE: the dashboard loads this file by path
(dash/errlog.py), and a recorder must work when the thing it reports on is what is broken.
`record` never raises: a failing error log must not turn one error into two.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import socket
import time
import traceback
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "FILE",
    "by_signature",
    "generations",
    "note",
    "path",
    "read",
    "record",
    "record_exception",
    "render",
    "rotate",
    "swallow",
]

FILE = "errors.jsonl"
MAX_BYTES = 5 * 1024 * 1024  # then rotated (`rotate`): every generation is kept
OLD_GENERATIONS = 3  # `.3 .2 .1`: how a rotation named them before 2026-12 (still read, never made)
DETAIL_MAX = 2000  # a detail is a line or a traceback tail, never a transcript
_TAIL = 64 * 1024  # how far back the throttle looks for the same row


def path(cct_dir: str) -> str:
    """The error log inside CCT_DIR."""
    return os.path.join(cct_dir, FILE)


def _numbers(p: str) -> list[int]:
    """The numbers of the kept generations `<p>.NNNNNN`, oldest first; OSError when unlistable."""
    name = re.compile(re.escape(os.path.basename(p)) + r"\.(\d{6,})")
    found = [name.fullmatch(f) for f in os.listdir(os.path.dirname(p) or ".")]
    return sorted(int(m.group(1)) for m in found if m)


def generations(p: str) -> list[str]:
    """The rotated files of the log `p`, OLDEST FIRST, without `p` itself."""
    numbers: list[int] = []
    with contextlib.suppress(OSError):  # a reader shows what it can
        numbers = _numbers(p)
    old = [f"{p}.{i}" for i in range(OLD_GENERATIONS, 0, -1)]
    return [f for f in (*old, *(f"{p}.{n:06d}" for n in numbers)) if os.path.isfile(f)]


def rotate(p: str) -> bool:
    """Move the log `p` to a name of its own, `<p>.NNNNNN`; True if it did. Never raises OSError.

    For every append-only log of cct that rotates by size (errors, clip audit, the shadow logs).
    NOTHING is replaced or deleted, with or without a lock: the new name is reserved first
    (O_EXCL), so two writers that both saw a big file never share one, and the rename only takes
    the place of that empty reservation. A rotation that cannot happen leaves the log growing: the
    caller writes its row whatever the answer.
    """
    try:
        n = max(_numbers(p), default=0) + 1
        while True:
            kept = f"{p}.{n:06d}"
            try:
                os.close(os.open(kept, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                break
            except FileExistsError:
                n += 1
    except OSError:
        return False
    try:
        os.rename(p, kept)
    except OSError:  # another writer moved it first, or the disk refuses
        with contextlib.suppress(OSError):
            os.unlink(kept)  # our own empty reservation
        return False
    return True


def _is_live(fh: Any, p: str) -> bool:
    """True while the open file is still the one at `p` (no rotation while we waited)."""
    try:
        return os.path.samestat(os.fstat(fh.fileno()), os.stat(p))
    except OSError:
        return False


def _seen_recently(fh: Any, key: list[str], since: float) -> bool:
    """True when the same (component, signature, key) row is in the tail, newer than since."""
    size = fh.seek(0, os.SEEK_END)
    fh.seek(max(0, size - _TAIL))
    for line in fh.read().decode("utf-8", "replace").splitlines():
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            row = json.loads(line)
            if (
                float(row.get("ts") or 0) >= since
                and [row.get("component"), row.get("signature"), row.get("key")] == key
            ):
                return True
    return False


def record(
    cct_dir: str,
    component: str,
    signature: str,
    detail: str = "",
    *,
    host: str = "",
    throttle_s: float = 0.0,
    key: str = "",
    now: float | None = None,
    **extra: Any,
) -> bool:
    """Append one error row; True if written, False if throttled or the write failed.

    `throttle_s` > 0: the same (component, signature, key) is written at most once per window.
    `key` defaults to the detail, so a repeating identical line is one row per window while a
    different target or message still gets its own. Never raises.
    """
    try:
        t = time.time() if now is None else now
        key = key or detail[:200]
        row = {
            "ts": round(t, 3),
            "host": host or socket.gethostname(),
            "component": str(component),
            "signature": str(signature)[:300],
            "detail": str(detail)[:DETAIL_MAX],
            **({"key": key} if throttle_s > 0 else {}),
            **{k: v for k, v in extra.items() if v not in (None, "")},
        }
        p = path(cct_dir)
        os.makedirs(cct_dir, mode=0o700, exist_ok=True)  # the dash loads this file by path
        with open(p, "ab+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            if throttle_s > 0 and _seen_recently(
                fh, [row["component"], row["signature"], key], t - throttle_s
            ):
                return False
            if fh.seek(0, os.SEEK_END) > MAX_BYTES and _is_live(fh, p):
                rotate(p)  # this handle keeps writing the moved file: one last row, then done
            fh.write(json.dumps(row, default=str).encode("utf-8") + b"\n")
    except Exception:  # noqa: BLE001 -- the error log is the last place allowed to fail quietly
        return False
    return True


def record_exception(
    cct_dir: str, component: str, exc: BaseException, *, host: str = "", **extra: Any
) -> bool:
    """Record an unexpected exception: signature = its type and innermost frame, detail = tail."""
    try:
        frames = traceback.extract_tb(exc.__traceback__)
        where = f"{os.path.basename(frames[-1].filename)}:{frames[-1].name}" if frames else "?"
        tail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-DETAIL_MAX:]
        return record(
            cct_dir,
            component,
            f"{type(exc).__name__} in {where}",
            tail,
            host=host,
            **extra,
        )
    except Exception:  # noqa: BLE001 -- see record
        return False


def note(cfg: Any, component: str, signature: str, detail: str = "", **kw: Any) -> bool:
    """`record` for a caller that holds a Config (CCT_DIR and the host label come from it).

    A caller with no Config (a best-effort path handed None) has nowhere to write: False, no raise.
    """
    if not getattr(cfg, "cct_dir", ""):
        return False
    return record(
        cfg.cct_dir, component, signature, detail, host=getattr(cfg, "host_label", ""), **kw
    )


@contextlib.contextmanager
def swallow(
    cfg: Any, component: str, signature: str, *, throttle_s: float = 3600.0
) -> Iterator[None]:
    """`contextlib.suppress(Exception)` that leaves a row (error hunt group 9).

    For a best-effort step that must never fail its caller but must not vanish either. One row
    per distinct exception text per window, so a step that fails on every sweep costs one line
    an hour.
    """
    try:
        yield
    except Exception as e:  # noqa: BLE001 -- the point: never fail the caller, but say so
        note(cfg, component, signature, f"{type(e).__name__}: {e}"[:400], throttle_s=throttle_s)


def read(
    cct_dir: str, *, since: float = 0.0, component: str = "", limit: int = 0
) -> list[dict[str, Any]]:
    """Every row (oldest first) from the log and its rotated generations; bad lines are skipped.

    The files are read newest first, so `limit` > 0 can stop at the first file after which MORE
    than `limit` rows are there. The log itself is opened before the others are listed: a rotation
    in between shows it under its new name too (the same inode, read once), never under none.
    """
    rows: list[dict[str, Any]] = []
    p = path(cct_dir)
    seen: set[int] = set()
    for f in _newest_first(p):
        if limit and len(rows) > limit:
            break
        with contextlib.suppress(OSError), open(f, encoding="utf-8", errors="replace") as fh:
            st = os.fstat(fh.fileno())
            if st.st_ino in seen or st.st_mtime < since:
                continue
            seen.add(st.st_ino)
            for line in fh:
                with contextlib.suppress(ValueError):
                    row = json.loads(line)
                    if (
                        isinstance(row, dict)
                        and float(row.get("ts") or 0) >= since
                        and (not component or row.get("component") == component)
                    ):
                        rows.append(row)
    rows.sort(key=lambda r: float(r.get("ts") or 0))
    return rows


def _newest_first(p: str) -> Iterator[str]:
    yield p
    yield from reversed(generations(p))  # listed only now, after the caller has read `p`


def by_signature(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group rows by (component, signature): count, first, last, hosts, latest detail."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        k = (str(r.get("component")), str(r.get("signature")))
        ts = float(r.get("ts") or 0)
        g = groups.setdefault(
            k,
            {"component": k[0], "signature": k[1], "n": 0, "first": ts, "last": ts, "hosts": set()},
        )
        g["n"] += 1
        g["first"] = min(g["first"], ts)
        if ts >= g["last"]:
            g["last"], g["detail"] = ts, str(r.get("detail") or "")
        g["hosts"].add(str(r.get("host") or "?"))
    out = sorted(groups.values(), key=lambda g: (-g["n"], -g["last"]))
    for g in out:
        g["hosts"] = sorted(g["hosts"])
    return out


def _when(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def _one_line(text: str, width: int) -> str:
    flat = " ".join(text.split())
    last = text.strip().splitlines()[-1].strip() if text.strip() else ""
    flat = last if "Traceback" in flat and last else flat
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def render(rows: list[dict[str, Any]], *, limit: int = 20, grouped: bool = False) -> str:
    """The text view: the last `limit` rows, or the signatures by count."""
    if not rows:
        return "no errors recorded"
    lines: list[str] = []
    if grouped:
        groups = by_signature(rows)
        lines.append(f"{len(rows)} error(s), {len(groups)} signature(s)")
        lines.extend(
            f"{g['n']:5d}  {_when(g['first'])} .. {_when(g['last'])}  "
            f"{','.join(g['hosts'])}  {g['component']}: {g['signature']}\n"
            f"       latest: {_one_line(g.get('detail', ''), 150)}"
            for g in groups[:limit]
        )
        if len(groups) > limit:
            lines.append(f"       +{len(groups) - limit} more signature(s)")
        return "\n".join(lines)
    lines.extend(
        f"{_when(float(r.get('ts') or 0))}  {r.get('host', '?')}  {r.get('component')}: "
        f"{r.get('signature')}"
        + (f"\n       {_one_line(str(r['detail']), 150)}" if r.get("detail") else "")
        for r in rows[-limit:]
    )
    if len(rows) > limit:
        lines.append(
            f"(at least {len(rows) - limit} older not shown; -n N for more, --by-signature groups)"
        )
    return "\n".join(lines)
