#!/usr/bin/env python3
"""The sharded dash runner keeps run_all.sh's contract: per-file `ok`/`FAIL` lines, the failure
tail, `ALL GREEN`/`SOME FAILED`, rc 0/1/2, longest-first scheduling, and per-worker TMPDIR.
Runs it against a throwaway tests dir, no browser."""
import json, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_sharded as rs
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))

costs = {"tests/test_a.py": 5.0, "tests/test_b.py": 90.0, "tests/test_c.py": 5.0}
check("longest first, unknown files (DEFAULT_COST) before the short ones, ties by name",
      rs.order(["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_new.py"], costs),
      ["tests/test_b.py", "tests/test_new.py", "tests/test_a.py", "tests/test_c.py"])
check("an unreadable or malformed durations file is no durations", (rs.load_costs("/nonexistent"), rs.load_costs(__file__)), ({}, {}))
check("a bare name or a path both become tests/<file>", rs.discover(["x/test_q.py", "tests/test_r.py"]), ["tests/test_q.py", "tests/test_r.py"])
real = rs.discover([])
check("discovery finds this very file, sorted", ("tests/test_run_sharded.py" in real, real == sorted(real)), (True, True))
seed = rs.load_costs(os.path.join(HERE, "durations.json"))
check("the seed durations are positive numbers for known test files", (bool(seed), all(v > 0 for v in seed.values()), all(k in real for k in seed)), (True, True, True))

with tempfile.TemporaryDirectory() as checkout:
    d = os.path.join(checkout, "dash"); tests = os.path.join(d, "tests"); os.makedirs(tests)  # the real layout: the home audit allows the checkout
    def put(name, body): open(os.path.join(tests, name), "w").write(body)
    put("test_good.py", "print('fine')\n")
    put("test_bad.py", "print('line1')\nraise SystemExit(1)\n")
    put("test_tmp.py", "import os, sys\nsys.exit(0 if 'cctdash-shard-' in os.environ['TMPDIR'] else 3)\n")
    put("test_slow.py", "import time; time.sleep(30)\n")
    # run the runner as a real process, pointed at the throwaway dir (its HERE/DASH come from its own path)
    import shutil
    shutil.copy(os.path.join(HERE, "run_sharded.py"), tests)
    shutil.copy(os.path.join(HERE, "_homeaudit.py"), tests)
    def run(*args, **env):
        p = subprocess.run([sys.executable, "tests/run_sharded.py", *args], cwd=d, capture_output=True, text=True, env=dict(os.environ, **env), timeout=60)
        return p.returncode, p.stdout
    rc, out = run("--jobs", "3", "tests/test_good.py", "tests/test_bad.py", "tests/test_tmp.py")
    lines = out.splitlines()
    check("a red file: rc 1, its FAIL line, its output tail, SOME FAILED", (rc, "FAIL  tests/test_bad.py" in lines, "line1" in out, lines[-1]), (1, True, True, "SOME FAILED"))
    check("a green file prints `ok` with the path the gate greps", "ok    tests/test_good.py" in lines, True)
    check("each worker has a PRIVATE TMPDIR under the shard root", "tests/test_tmp.py" in out and "FAIL  tests/test_tmp.py" not in lines, True)
    red = os.path.join(d, "red.json")
    rc, out = run("--jobs", "2", "--red", red, "tests/test_bad.py", "tests/test_good.py")
    check("--red lists the red files once all have run", (rc, json.load(open(red))), (1, ["tests/test_bad.py"]))
    rc, out = run("--jobs", "2", "tests/test_good.py", "tests/test_tmp.py")
    check("all green: rc 0 and ALL GREEN last", (rc, out.splitlines()[-1]), (0, "ALL GREEN"))
    rec = os.path.join(d, "dur.json")
    rc, out = run("--jobs", "1", "--record", rec, "tests/test_good.py")
    got = json.load(open(rec))
    check("--record writes this run's seconds per file", (rc, list(got), got["tests/test_good.py"] >= 0), (0, ["tests/test_good.py"], True))
    # G8: a file listed in tests/flaky.json is rerun ONCE; a pass on the rerun is FLAKE, not FAIL
    put("test_once.py", "import os, sys\nif os.path.exists('once.flag'):\n    sys.exit(0)\nopen('once.flag', 'w').write('x')\nsys.exit(1)\n")
    shutil.copy(os.path.join(HERE, "run_sharded.py"), tests)
    json.dump([{"test": "tests/test_o*.py", "owner": "t", "why": "t", "expires": "2999-01-01"}], open(os.path.join(tests, "flaky.json"), "w"))
    rc, out = run("tests/test_once.py")
    check("a listed file that fails once and passes again is ok + FLAKE and the run is green", (rc, "ok    tests/test_once.py" in out.splitlines(), "FLAKE tests/test_once.py" in out, out.splitlines()[-1]), (0, True, True, "ALL GREEN"))
    json.dump([{"test": "tests/test_o*.py", "owner": "t", "why": "t", "expires": "2000-01-01"}], open(os.path.join(tests, "flaky.json"), "w"))
    os.remove(os.path.join(tests, "once.flag")) if os.path.exists(os.path.join(tests, "once.flag")) else None
    os.remove(os.path.join(d, "once.flag")) if os.path.exists(os.path.join(d, "once.flag")) else None
    rc, out = run("tests/test_once.py")
    check("an EXPIRED entry is not retried: the same flake is FAIL again", (rc, "FAIL  tests/test_once.py" in out.splitlines()), (1, True))
    # CCT_DASH_FAIL_DIR: the FULL output of every failing attempt is kept (the printed tail is only the last 8 lines), so a flake can be diagnosed later
    fd = os.path.join(d, "failout")
    put("test_long.py", "for i in range(40):\n    print('long-line-%d' % i)\nraise SystemExit(1)\n")
    rc, out = run("tests/test_long.py", CCT_DASH_FAIL_DIR=fd)
    kept = sorted(os.listdir(fd)) if os.path.isdir(fd) else []
    full = open(os.path.join(fd, kept[0])).read() if kept else ""
    check("a red file leaves its FULL output in CCT_DASH_FAIL_DIR (all 40 lines, not the 8-line tail)", (rc, len(kept), "long-line-0" in full, "long-line-39" in full, "long-line-0" in out), (1, 1, True, True, False))
    os.remove(os.path.join(d, "once.flag")) if os.path.exists(os.path.join(d, "once.flag")) else None
    json.dump([{"test": "tests/test_o*.py", "owner": "t", "why": "t", "expires": "2999-01-01"}], open(os.path.join(tests, "flaky.json"), "w"))
    fd2 = os.path.join(d, "failout2")
    rc, out = run("tests/test_once.py", CCT_DASH_FAIL_DIR=fd2)
    check("a flake that passes on the rerun keeps the output of its FAILED first attempt", (rc, len(os.listdir(fd2)) if os.path.isdir(fd2) else 0), (0, 1))
    rc, out = run("tests/test_long.py")
    check("without CCT_DASH_FAIL_DIR nothing is written and the run is unchanged", (rc, "SOME FAILED" in out), (1, True))
    # skips are counted, never silent (a box without Playwright used to print ALL GREEN having run no browser test)
    put("test_nopw.py", "print('skip: no playwright')\n")
    put("test_part.py", "print('ok   something')\nprint('skip webkit: not installed')\n")
    put("test_page_assets.py", "print('skip node --check of the real script: this node is older than 14 and cannot parse it')\n")
    put("test_other.py", "print('skip node --check of the real script: this node is older than 14 and cannot parse it')\n")
    rc, out = run("--jobs", "1", "tests/test_good.py", "tests/test_nopw.py", "tests/test_page_assets.py", CCT_DASH_ALLOW_NO_BROWSER="1")
    lines = out.splitlines()
    check("opted in: a skipping file stays `ok`, one line names it and the reason, the summary counts it",
          (rc, "ok    tests/test_nopw.py" in lines, "skip  tests/test_nopw.py: skip: no playwright" in lines, lines[-2], lines[-1]),
          (0, True, True, "# skipped: 2 of 3 files printed a skip line (1 for missing Playwright): tests/test_nopw.py tests/test_page_assets.py", "ALL GREEN"))
    rc, out = run("--jobs", "1", "tests/test_good.py", CCT_DASH_ALLOW_NO_BROWSER="")
    check("no skip line: no `# skipped:` line at all", (rc, "# skipped" in out), (0, False))
    rc, out = run("--jobs", "1", "tests/test_nopw.py", "tests/test_page_assets.py", CCT_DASH_ALLOW_NO_BROWSER="")
    lines = out.splitlines()
    check("by default a Playwright skip is a FAIL that says why; the allowlisted skip stays ok",
          (rc, "FAIL  tests/test_nopw.py" in lines, "ok    tests/test_page_assets.py" in lines, "skip not allowed" in out, lines[-1]),
          (1, True, True, True, "SOME FAILED"))
    for opt in ("", "1"):
        rc, out = run("--jobs", "1", "tests/test_part.py", "tests/test_other.py", CCT_DASH_ALLOW_NO_BROWSER=opt)
        lines = out.splitlines()
        check(f"ANY other skip is a FAIL, opted in or not ({opt!r}); an allowlisted reason counts only for its own file",
              (rc, "FAIL  tests/test_part.py" in lines, "FAIL  tests/test_other.py" in lines), (1, True, True))
    # the home audit: a throwaway HOME is "real" for the child runner; the checkout is `d`, outside it
    home = tempfile.mkdtemp(); os.makedirs(os.path.join(home, ".cct"))
    put("test_reads.py", "import os, sqlite3\nsqlite3.connect(os.path.expanduser('~/.cct/x.db'))\nos._exit(0)\n")
    put("test_lists.py", "import os\ntry:\n    os.listdir(os.path.expanduser('~/.cct'))\nfinally:\n    print('read')\n")
    rc, out = run("--jobs", "1", "tests/test_reads.py", "tests/test_lists.py", "tests/test_good.py", HOME=home)
    lines = out.splitlines()
    check("a test that reads the real home is a FAIL that names the path, even when it ends by os._exit",
          (rc, "FAIL  tests/test_reads.py" in lines, "FAIL  tests/test_lists.py" in lines, "ok    tests/test_good.py" in lines, f"{os.path.realpath(home)}/.cct/x.db" in out), (1, True, True, True, True))
    import _homeaudit
    _homeaudit.KNOWN_HOME_READS["tests/test_k.py"] = {".cct/known": "why"}
    base = os.path.realpath(home)
    check("a known read passes; the same entry fails once the read is gone; another path still fails",
          (_homeaudit.judge("tests/test_k.py", [f"{base}/.cct/known"], [home]), "gone" in _homeaudit.judge("tests/test_k.py", [], [home])[0],
           "read the real home" in _homeaudit.judge("tests/test_k.py", [f"{base}/.cct/known", f"{base}/other"], [home])[0]), ([], True, True))
    _homeaudit.KNOWN_HOME_READS.clear()
    shutil.rmtree(home)
    check("skip_lines: a line that starts with skip, or says skipped outside an ok / FAIL result",
          rs.skip_lines("ok skip nothing\nok   the row is skipped\nFAIL it was skipped\n  Skip: x\nskipped 2\nnote D: level checks SKIPPED\nunskippedness\n"),
          ["Skip: x", "skipped 2", "note D: level checks SKIPPED"])
    put("test_quiet.py", "print('note D: level checks skipped')\n")
    rc, out = run("--jobs", "1", "tests/test_quiet.py")
    check("a quiet skip in the middle of a line is a FAIL too", (rc, "FAIL  tests/test_quiet.py" in out.splitlines()), (1, True))
    rc, _ = run("--bogus"); check("an unknown option is rc 2", rc, 2)
    rc, _ = run("--jobs", "0", "tests/test_good.py"); check("--jobs 0 is rc 2", rc, 2)
    rc, out = run("tests/test_slow.py", CCT_DASH_FILE_TIMEOUT="1")
    check("a file over the per-file timeout FAILs with TIMEOUT in its tail", (rc, "FAIL  tests/test_slow.py" in out, "TIMEOUT 1s" in out), (1, True, True))
    # SIGTERM: the sender is named, only OUR test process group dies, a bystander survives, rc 143
    import signal, time
    put("test_hang.py", "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60) # hung-kid-MARK'])\n"
        "open('child.pid','w').write('x'); time.sleep(60)\n")
    by = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    shard_tmp = os.path.join(d, "shard-tmp"); os.mkdir(shard_tmp)
    pr = subprocess.Popen([sys.executable, "tests/run_sharded.py", "tests/test_hang.py"], cwd=d,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=dict(os.environ, TMPDIR=shard_tmp))
    time.sleep(1.5)
    pr.send_signal(signal.SIGTERM)
    out, _ = pr.communicate(timeout=20)
    time.sleep(0.5)
    check("SIGTERM: rc 143 and the sender (this pid) is named", (pr.returncode, f"SIGTERM from pid {os.getpid()} " in out), (143, True))
    alive = lambda pid: os.path.exists(f"/proc/{pid}") and open(f"/proc/{pid}/stat").read().split(")")[-1].split()[0] != "Z"
    kids = subprocess.run(["pgrep", "-f", "^" + sys.executable + " -c .*hung-kid-MARK"], capture_output=True, text=True).stdout.split()
    check("only own workers stopped: the bystander lives, the hung test's tree is gone", (alive(by.pid), kids), (True, []))
    check("a signalled runner removes its shard dir too", os.listdir(shard_tmp), [])
    by.kill(); by.wait()
sys.exit(1 if bad else 0)
