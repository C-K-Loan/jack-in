"""cct-45: token budget caps, in % of one weekly limit (never dollars). Warn-only.

Numbers come from the burn exporter's `stats.json` (the usage exporter owns it):

  * `quota.claude.measured.week_pct`  the weekly quota used on the ONE account the live feed
    reads. None when the feed was offline at export: that is "unknown", never 0.
  * `agents[name].pct_24h`  cost-weighted share of one weekly limit used in the last 24h (of
    the MONTHLY limit for codex agents; None for opencode/gemini). Export lags live by ~20 min.

Limits: `<cct_dir>/budget.json` `{"day_pct": 15, "week_warn_pct": 70, "agents": {"name": 25}}`,
overridden by env CCT_BUDGET_DAY_PCT / CCT_BUDGET_WEEK_WARN. `CCT_BUDGET=off` silences the
monitor hook. Nothing here blocks a send or kills a session.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import TYPE_CHECKING, Any, TextIO

from . import privdirs
from .bus import log_message
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config

__all__ = ["DEFAULT_DAY_PCT", "DEFAULT_WEEK_WARN", "evaluate", "fetch_stats", "limits", "sweep"]

DEFAULT_DAY_PCT = 15.0  # one agent should not eat the week
DEFAULT_WEEK_WARN = 70.0
CHECK_EVERY = 1800  # the monitor looks at most every 30 min


def _get(url: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=4) as r:  # noqa: S310  # fixed https/http urls
            doc = json.load(r)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def fetch_stats(cfg: Config) -> dict[str, Any] | None:
    """The exporter's stats.json, or None when unreachable (tailnet only)."""
    given = tuple(u.strip() for u in (cfg.env.get("CCT_BURN_URL") or "").split(",") if u.strip())
    urls = given  # no exporter configured = no request at all (set CCT_BURN_URL)
    return next((d for d in map(_get, urls) if d is not None), None)


def _first(*values: Any) -> float:
    """The first value that is set (0 is a value: a cap of nothing), as a float."""
    return float(next(v for v in values if v not in (None, "")))


def limits(cfg: Config) -> tuple[float, float, dict[str, float]]:
    """(daily cap %, weekly warning %, per-agent daily caps) from the file, then env."""
    doc = read_json(os.path.join(cfg.cct_dir, "budget.json"), {})
    doc = doc if isinstance(doc, dict) else {}
    env = cfg.env
    day = _first(env.get("CCT_BUDGET_DAY_PCT"), doc.get("day_pct"), DEFAULT_DAY_PCT)
    week = _first(env.get("CCT_BUDGET_WEEK_WARN"), doc.get("week_warn_pct"), DEFAULT_WEEK_WARN)
    per = doc.get("agents")
    agents = {str(k): float(v) for k, v in per.items()} if isinstance(per, dict) else {}
    return day, week, agents


def evaluate(cfg: Config, stats: dict[str, Any]) -> dict[str, Any]:
    """Weekly status and the agents over their daily cap, worst first."""
    day, week_warn, per = limits(cfg)
    claude = (stats.get("quota") or {}).get("claude") or {}
    measured = claude.get("measured") or {}
    week_pct = measured.get("week_pct")  # None = feed offline: unknown, not 0
    over = []
    for name, a in (stats.get("agents") or {}).items():
        pct = a.get("pct_24h")
        cap = per.get(name, day)
        if pct is not None and pct > cap:
            over.append(
                {
                    "name": name,
                    "pct_24h": pct,
                    "cap": cap,
                    "of": "monthly" if a.get("provider") == "codex" else "weekly",
                }
            )
    over.sort(key=lambda r: -r["pct_24h"])
    return {
        "week": {
            "pct": week_pct,
            "warn_at": week_warn,
            "warn": week_pct is not None and week_pct >= week_warn,
            "resets": claude.get("resets"),
        },
        "day_cap": day,
        "over": over,
        "as_of": stats.get("dataAsOf"),
    }


def sweep(cfg: Config, out: TextIO, now: float | None = None) -> None:
    """Monitor hook: at most every CHECK_EVERY, say ONCE per window what crossed a line.

    The weekly warning repeats only after the quota resets; an agent over its cap is reported
    once per calendar day. Unreachable exporter: say nothing, try again next time.
    """
    now = time.time() if now is None else now
    if cfg.env.get("CCT_BUDGET") == "off" or not cfg.env.get("CCT_BURN_URL"):
        return
    path = os.path.join(cfg.mon_dir, "budget-state.json")
    st = read_json(path, {})
    st = st if isinstance(st, dict) else {}
    if now - float(st.get("checked") or 0) < CHECK_EVERY:
        return
    st["checked"] = now
    stats = fetch_stats(cfg)
    if stats is not None:
        rep = evaluate(cfg, stats)
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        wk = rep["week"]
        if wk["warn"] and st.get("week_warned") != wk["resets"]:
            st["week_warned"] = wk["resets"]
            _say(cfg, out, f"weekly quota at {wk['pct']:g}% (warning at {wk['warn_at']:g}%)")
        told = st.get("day_told") if st.get("day_told", {}).get("date") == today else None
        told = told or {"date": today, "names": []}
        for r in rep["over"]:
            if r["name"] not in told["names"]:
                told["names"].append(r["name"])
                _say(
                    cfg,
                    out,
                    f"'{r['name']}' used {r['pct_24h']:g}% of one {r['of']} limit in 24h "
                    f"(cap {r['cap']:g}%)",
                )
        st["day_told"] = told
    privdirs.makedirs(cfg.mon_dir)
    write_json_atomic(path, st)


def _say(cfg: Config, out: TextIO, text: str) -> None:
    print(f"  ↳ budget: {text}", file=out)
    log_message(cfg, "cct-monitor", "global", "global", "normal", "budget", text)
