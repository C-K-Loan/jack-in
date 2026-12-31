#!/usr/bin/env python3
"""OPTIMIZE tier (weekly, and after any host move / cron change). Read-only. No model calls. Runs in about 2 s.

Checks the PUBLISHED burn files against themselves and against the clock: every view of one dataset must add up to the
same total, nothing may be stale, the copy that the usage site serves must be the copy that was built, the quota feed must be
live, and the % estimate must agree with the feed. Each line is PASS / WARN / FAIL with the numbers.

  python3 bench/optimize/burn/doctor.py [--pub DIR] [--served DIR] [--feed URL] [--json]

Exit 0 = no FAIL, 1 = at least one FAIL, 2 = could not read the published files.
"""
import argparse, json, os, ssl, sys, time
from datetime import datetime
from urllib.request import urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
DEF_PUB = os.environ.get("BURN_PUB") or os.path.expanduser("~/Agent/usagemeter/dashboard/public")
DEF_SERVED = os.path.expanduser("~/stacks/token-usage-analyzer/data")
MAX_AGE_MIN = {"data": 45, "codex": 45, "opencode": 45, "stats": 45, "fleets": 25, "quota": 10, "usage_summary": 10}  # cron period x2 + run time
OUT = []


def note(level, name, msg):
    OUT.append({"level": level, "check": name, "detail": msg})


def load(d, name):
    try:
        return json.load(open(os.path.join(d, name + ".json")))
    except Exception:
        return None


def gen_ts(j):
    g = j.get("generatedAt") if "generatedAt" in j else (j.get("meta") or {}).get("generatedAt")
    try:
        return float(g) if isinstance(g, (int, float)) else datetime.fromisoformat(g).timestamp()
    except Exception:
        return None


def close(a, b, tol=0.005):
    return abs(a - b) <= tol * max(abs(a), abs(b), 1e-9)


def check_freshness(files, now):
    for name, lim in MAX_AGE_MIN.items():
        j = files.get(name)
        if j is None:
            note("FAIL", f"fresh:{name}", "file missing or unreadable")
            continue
        t = gen_ts(j)
        age = (now - t) / 60 if t else None
        note("PASS" if age is not None and age <= lim else "FAIL", f"fresh:{name}", f"age {age:.0f} min (limit {lim})" if age is not None else "no generatedAt")
    g = files.get("gemini")
    if g and gen_ts(g) and now - gen_ts(g) > 45 * 60:
        note("WARN", "fresh:gemini", f"age {(now - gen_ts(g)) / 60:.0f} min: no cron job runs parse_gemini.py")
    for prov in ("data", "codex", "opencode"):
        for host, h in (((files.get(prov) or {}).get("meta") or {}).get("hosts") or {}).items():
            t = gen_ts(h) if isinstance(h, dict) else None
            if t and now - t > 3600:
                note("WARN", f"host:{prov}:{host}", f"remote parse is {(now - t) / 3600:.1f} h old (host off? its sessions are frozen at that time)")


def check_sums(files):
    for prov in ("data", "codex", "opencode", "gemini"):
        d = files.get(prov)
        if not d:
            continue
        S = d["sessions"]
        sc = sum(s["cost"] for s in S)
        views = {v: sum(x["cost"] for x in d.get(v, [])) for v in ("days", "models", "hours", "projects")}
        bad = {v: round(c, 2) for v, c in views.items() if not close(sc, c)}
        note("FAIL" if bad else "PASS", f"sums:{prov}:cost", f"sessions ${sc:,.2f}" + (f" but {bad} (a view counts sessions the list does not, or twice)" if bad else " = days = models = hours = projects"))
        bc = sum(b[1] for s in S for b in s.get("buckets", []))
        if not close(sc, bc, 0.01):
            note("FAIL", f"sums:{prov}:buckets", f"sessions ${sc:,.2f} vs minute buckets ${bc:,.2f} (the 1h/6h/24h windows are built from buckets)")
        st = sum(s["tokens"] for s in S)
        mt = d["meta"].get("totalTokens")
        if mt is not None:
            note("PASS" if close(st, mt) else "FAIL", f"sums:{prov}:totalTokens", f"meta.totalTokens {mt:,} vs sessions {st:,}")
        ids = len(S) - len({s["id"] for s in S})
        if ids and prov != "codex":  # a resumed codex thread may keep several rows
            note("FAIL", f"sums:{prov}:ids", f"{ids} duplicate session ids")


def check_stats(files):
    st = files.get("stats")
    if not st:
        return
    t = gen_ts(st)
    want = {w: 0 for w in ("1h", "6h", "24h")}
    secs = {"1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600}
    for prov in ("data", "codex", "opencode", "gemini"):
        for s in (files.get(prov) or {}).get("sessions", []):
            for b in s.get("buckets", []):
                for w, n in secs.items():
                    if 0 <= t - b[0] <= n:
                        want[w] += b[2] or 0
    for w in want:
        got = sum(a[f"tokens_{w}"] for a in st["agents"].values())
        fl = sum(f[f"tokens_{w}"] for f in st["fleets"].values())
        org = sum(o[f"tokens_{w}"] for o in st["orgs"].values())
        ok = close(got, want[w], 0.03) and got == fl == org  # 3%: the export reads the clock a few seconds before it stamps generatedAt
        note("PASS" if ok else "FAIL", f"stats:tokens_{w}", f"agents {got:,} fleets {fl:,} orgs {org:,} vs buckets {want[w]:,}")
    q = (st.get("quota") or {}).get("claude") or {}
    san = q.get("sanity") or {}
    if san.get("ok") is False:
        w = "; ".join(f"{x['window_h']}h est {x['est_pct']}% vs feed {x['real_pct']}%" for x in san.get("windows", []) if not x["ok"])
        note("FAIL", "stats:pct_sanity", f"estimated % does not match the feed's real movement ({w}); usd per 1% = {st.get('rate_usd_per_pct')}")
    else:
        note("PASS" if san.get("ok") else "WARN", "stats:pct_sanity", f"sanity ok={san.get('ok')}, usd per 1% = {st.get('rate_usd_per_pct')}")
    c24 = sum(a["cost_24h"] for a in st["agents"].values() if a["provider"] == "claude") or 1e-9
    nr = sum(a["cost_24h"] for a in st["agents"].values() if a.get("account") == "not recorded")
    note("PASS" if nr / c24 <= 0.05 else "WARN", "stats:accounts", f"{nr / c24 * 100:.1f}% of the 24h Claude cost has account 'not recorded'")
    weak = sum(f["cost_24h"] for n, f in st["fleets"].items() if n.startswith(("unmapped", "headless", "project:", "misc:")))
    tot = sum(f["cost_24h"] for f in st["fleets"].values()) or 1e-9
    note("PASS" if weak / tot <= 0.05 else "WARN", "stats:fleets", f"{weak / tot * 100:.1f}% of the 24h cost is in no real fleet (unmapped / headless / folder fallback)")
    su = files.get("usage_summary")
    if su:
        for p in su.get("providers", []):
            d = files.get({"claude": "data"}.get(p["id"], p["id"]))
            if d and gen_ts(d) and abs(gen_ts(d) - datetime.fromisoformat(p["generatedAt"]).timestamp()) < 1:
                real = sum(s["tokens"] for s in d["sessions"])
                note("PASS" if close(real, p["tokens"]) else "FAIL", f"summary:{p['id']}:tokens", f"usage_summary {p['tokens']:,} vs sessions {real:,}")


def check_alerts(files, now):
    a = files.get("alerts")
    if not a:
        return
    rec = [x for x in a.get("alerts", []) if now - x.get("ts", 0) <= 86400]
    lost = [x for x in rec if x.get("sent") and not x.get("to")]
    note("FAIL" if lost else "PASS", "alerts:recipients", f"{len(lost)} of {len(rec)} alerts in the last 24 h were logged as sent with no recipient")


def check_served(pub, served, files):
    if not served or not os.path.isdir(served):
        note("WARN", "served", f"no served dir at {served}")
        return
    for name in MAX_AGE_MIN:
        a, b = files.get(name), load(served, name)
        if a is None or b is None or gen_ts(a) is None or gen_ts(b) is None:
            note("FAIL", f"served:{name}", "missing in the served dir")
        elif gen_ts(a) - gen_ts(b) > 6 * 60:
            note("FAIL", f"served:{name}", f"served copy is {(gen_ts(a) - gen_ts(b)) / 60:.0f} min behind the built file (sync cron every 3 min)")
    if not any(o["check"].startswith("served:") for o in OUT):
        note("PASS", "served", "served copies are in step with the built files")


def check_feed(url):
    try:
        with urlopen(url, context=ssl._create_unverified_context(), timeout=8) as r:
            f = json.load(r)
    except Exception as e:
        note("FAIL", "feed", f"{url} unreachable ({type(e).__name__}): the % calibration keeps its last rate")
        return
    w = f.get("week") or {}
    if w.get("pct") is None:
        note("FAIL", "feed:week", f"no week pct (error: {f.get('error')})")
    else:
        bad = w.get("stale") or w.get("source") != "live" or (w.get("age_h") or 0) > 0.5
        note("FAIL" if bad else "PASS", "feed:week", f"{w['pct']}% source={w.get('source')} age_h={w.get('age_h')} stale={w.get('stale')} profile={w.get('profile')}")
    c = f.get("codex") or {}
    note("WARN" if not c or c.get("stale") else "PASS", "feed:codex", f"usedPercent={c.get('usedPercent')} stale={c.get('stale', False)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pub", default=DEF_PUB)
    ap.add_argument("--served", default=DEF_SERVED)
    ap.add_argument("--feed", default=os.environ.get("BURN_FEED", ""), help="usage feed URL (default: $BURN_FEED)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    files = {n: load(a.pub, n) for n in ("data", "codex", "opencode", "gemini", "stats", "fleets", "quota", "usage_summary", "alerts")}
    if not files["data"]:
        print(f"cannot read data.json in {a.pub}", file=sys.stderr)
        return 2
    now = time.time()
    check_freshness(files, now)
    check_sums(files)
    check_stats(files)
    check_alerts(files, now)
    check_served(a.pub, a.served, files)
    if a.feed:
        check_feed(a.feed)
    else:
        note("WARN", "feed", "not checked: give --feed or set BURN_FEED")
    fails = sum(o["level"] == "FAIL" for o in OUT)
    if a.json:
        print(json.dumps({"fails": fails, "warns": sum(o["level"] == "WARN" for o in OUT), "checks": OUT, "seconds": round(time.time() - now, 2)}, indent=1))
    else:
        for o in OUT:
            print(f"{o['level']:4} {o['check']:28} {o['detail']}")
        print(f"{fails} FAIL, {sum(o['level'] == 'WARN' for o in OUT)} WARN, {len(OUT)} checks, {time.time() - now:.1f} s")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
