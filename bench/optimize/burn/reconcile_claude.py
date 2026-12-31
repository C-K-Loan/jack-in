#!/usr/bin/env python3
"""OPTIMIZE tier (weekly / after a host move or parser change). Read-only. No model calls.

Independent recount of Claude tokens for a recent window, straight from the raw transcripts on THIS host,
compared with what burn published in data.json for the same window. It shares no code with parse_sessions.py
(no cache, no fork-owner order, no host merge), so a wrong cache, a missed transcript root, a merge that lets a
stale remote copy win, or a double count shows up as a difference.

  python3 bench/optimize/burn/reconcile_claude.py [--hours 6] [--tol 0.005] [--pub DIR] [--json]

Runtime: about 1 to 2 min for 6 h on host-b (reads every transcript modified in the window, ~5 GB). Run it nice'd.
Exit 0 = published local tokens within --tol of the recount, 1 = not, 2 = could not run.
"""
import argparse, glob, json, os, sys, time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DEF_PUB = os.environ.get("BURN_PUB") or os.path.expanduser("~/Agent/usagemeter/dashboard/public")
UF = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def roots():
    env = os.environ.get("BURN_PROJECTS_DIR")
    cands = env.split(os.pathsep) if env else ["~/.claude/projects"] + sorted(glob.glob(os.path.expanduser("~/.claude-*/projects")))
    out = []
    for p in cands:
        r = os.path.realpath(os.path.expanduser(p))
        if os.path.isdir(r) and r not in out:
            out.append(r)
    return out


def epoch(ts):
    try:
        dt = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except Exception:
        return None


def recount(t0, t1, root_list):
    """{message id: [session id, epoch, tokens]} for every API message stamped in [t0, t1): one entry per message id
    (a message is written as several lines and copied into forks), each usage field taken at its maximum."""
    msgs, nfiles, nbytes = {}, 0, 0
    for root in root_list:
        for fp in glob.glob(os.path.join(root, "*", "**", "*.jsonl"), recursive=True):
            try:
                if not os.path.isfile(fp) or os.path.getmtime(fp) < t0:  # a message stamped >= t0 was written at or after t0
                    continue
                nfiles += 1
                nbytes += os.path.getsize(fp)
                parent = fp.split("/subagents/")[0].rsplit("/", 1)[-1] if "/subagents/" in fp else None
                name = os.path.splitext(os.path.basename(fp))[0]
                with open(fp, "rb") as f:
                    for raw in f:
                        if b'"usage"' not in raw or not raw.endswith(b"\n"):
                            continue
                        try:
                            o = json.loads(raw)
                        except Exception:
                            continue
                        m = o.get("message") or {}
                        u = m.get("usage")
                        if not isinstance(u, dict) or m.get("model") == "<synthetic>":
                            continue
                        mid = m.get("id") or o.get("uuid")
                        vals = [u.get(k) if isinstance(u.get(k), (int, float)) else 0 for k in UF]
                        old = msgs.get(mid)
                        if old is None:
                            ts = epoch(o.get("timestamp") or "")
                            msgs[mid] = [parent or o.get("sessionId") or name, ts, vals]
                        else:
                            old[2] = [max(a, b) for a, b in zip(old[2], vals)]
            except OSError:
                continue
    out = {k: [v[0], v[1], sum(v[2])] for k, v in msgs.items() if v[1] is not None and t0 <= v[1] < t1}
    return out, nfiles, nbytes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=6)
    ap.add_argument("--tol", type=float, default=0.005)
    ap.add_argument("--pub", default=DEF_PUB)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        d = json.load(open(os.path.join(a.pub, "data.json")))
        gen = datetime.fromisoformat(d["meta"]["generatedAt"]).timestamp()
    except Exception as e:
        print(f"cannot read data.json in {a.pub}: {e}", file=sys.stderr)
        return 2
    t1 = int((gen - 300) // 60) * 60  # 5 min before the publish: nothing in the window was still being written
    t0 = t1 - int(a.hours * 3600)
    t = time.time()
    mine, nfiles, nbytes = recount(t0, t1, roots())
    by_sid = {}
    for sid, _, tok in mine.values():
        by_sid[sid] = by_sid.get(sid, 0) + tok
    pub_local = pub_other = 0
    pub_sid, other = {}, []
    for s in d["sessions"]:
        k = sum(b[2] for b in s.get("buckets", []) if t0 <= b[0] < t1)
        if not k:
            continue
        if s["id"] in by_sid:
            pub_local += k
            pub_sid[s["id"]] = (k, s.get("title") or s["id"][:8])
        else:
            pub_other += k
            other.append((k, s.get("title") or s["id"][:8]))
    total = sum(by_sid.values())
    missing = sorted(((k, sid) for sid, k in by_sid.items() if sid not in pub_sid), reverse=True)  # recounted here, absent from data.json
    diffs = sorted(((pub_sid[sid][0] - k, pub_sid[sid][1], k) for sid, k in by_sid.items() if sid in pub_sid and pub_sid[sid][0] != k), key=lambda x: -abs(x[0]))
    rel = abs(pub_local - total) / total if total else (1.0 if pub_local else 0.0)
    res = {
        "window_utc": [datetime.fromtimestamp(x, timezone.utc).isoformat(timespec="minutes") for x in (t0, t1)],
        "data_generatedAt": d["meta"]["generatedAt"], "files_read": nfiles, "gb_read": round(nbytes / 1e9, 2), "seconds": round(time.time() - t, 1),
        "recount_tokens": total, "published_tokens_same_sessions": pub_local, "rel_diff": round(rel, 5),
        "sessions_recounted": len(by_sid), "sessions_missing_from_data": len(missing), "tokens_missing_from_data": sum(k for k, _ in missing),
        "published_tokens_not_on_this_host": pub_other, "sessions_not_on_this_host": len(other),
        "top_session_diffs": [{"published_minus_recount": x, "title": t_[:60], "recount": k} for x, t_, k in diffs[:8]],
        "top_missing_from_data": [{"tokens": k, "session": sid} for k, sid in missing[:8]],
        "top_not_on_this_host": [{"tokens": k, "title": t_[:60]} for k, t_ in sorted(other, reverse=True)[:5]],
        "ok": rel <= a.tol,
    }
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        print(f"window {res['window_utc'][0]} .. {res['window_utc'][1]} UTC  (data.json published {res['data_generatedAt'][:19]}Z)")
        print(f"read {nfiles} transcripts, {res['gb_read']} GB, {res['seconds']} s")
        print(f"recount   {total:>16,} tokens in {len(by_sid)} sessions")
        print(f"published {pub_local:>16,} tokens for the same sessions   diff {rel * 100:.3f}% (tolerance {a.tol * 100:.2f}%)")
        print(f"missing from data.json: {len(missing)} sessions, {res['tokens_missing_from_data']:,} tokens")
        print(f"published but not in this host's transcripts (other hosts, bench): {len(other)} sessions, {pub_other:,} tokens")
        for x in res["top_missing_from_data"]:
            print(f"  missing      {x['tokens']:>14,}  {x['session']}")
        for x in res["top_session_diffs"]:
            print(f"  session diff {x['published_minus_recount']:>+14,}  {x['title']}")
        print("OK" if res["ok"] else "MISMATCH")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
