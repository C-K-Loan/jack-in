#!/usr/bin/env python3
"""E2E DEEP (weekly, `make deep`; NOT in the PR gate): a 400-message chat through the REAL handler and page (_e2e.py), a real transcript on disk.
Opens at the newest 150 (scrolled to the end); 'load older messages' adds 200 and the message being read does not move; scrolling to the top
loads the rest by itself; a search hit opens an ANCHORED view around that message with 'jump to live' back to the end; #chat=<name> reopens
the chat on a fresh page load. Desktop and phone (WebKit iPhone 15)."""
import datetime
import json
import os

from _e2e import Dash, check, wait_for
import _e2e

UUID = "00000000-0000-4000-8000-000000000001"  # alpha-dev-1 in the fixture
N = 400
T0 = datetime.datetime(2026, 11, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)


def ts(i):
    return (T0 + datetime.timedelta(seconds=i * 7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def write_transcript(home):
    os.makedirs(f"{home}/.claude/projects/-home-user-alpha", exist_ok=True)
    with open(f"{home}/.claude/projects/-home-user-alpha/{UUID}.jsonl", "w") as f:
        for i in range(N):
            if i % 2 == 0:
                msg = {"type": "user", "message": {"role": "user", "content": f"question number {i}"}}
            else:
                msg = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer number {i}"}]}}
            f.write(json.dumps({**msg, "timestamp": ts(i), "uuid": f"u{i}"}) + "\n")


LOG = "document.querySelector('.cw.full .cwlog')"
STATE = f"(()=>{{const l={LOG};return {{n:l.querySelectorAll('.m[data-i]:not(.more)').length,top:l.scrollTop,end:l.scrollHeight-l.scrollTop-l.clientHeight,text:l.innerText}}}})()"
# the screen position of the message that contains `t`, relative to the log's top edge
POS = f"t=>{{const l={LOG},m=[...l.querySelectorAll('.m')].find(e=>e.innerText.includes(t));return m?m.getBoundingClientRect().top-l.getBoundingClientRect().top:null}}"

d = Dash()
try:
    write_transcript(d.app.HOME)
    for phone in (False, True):
        tag = "phone" if phone else "desktop"
        pg = d.page(phone=phone, voice=True)
        d.open_chat(pg, "alpha-dev-1")
        wait_for(pg, "(()=>{const c=CH.get('alpha-dev-1');return !!c&&!c.loading&&!c.loadingOlder})()", 10000)
        # the open keeps pinning the log to its end for a moment: measure only once scrollTop has held still
        still, last = 0, None
        for _ in range(80):
            cur = pg.evaluate(f"[{LOG}.scrollTop,{LOG}.scrollHeight]")
            still = still + 1 if cur == last else 0
            if still >= 4:
                break
            last = cur
            pg.wait_for_timeout(150)
        wait_for(pg, f"{LOG}.innerText.includes('answer number 399')", 10000)
        s = pg.evaluate(STATE)
        check(f"{tag}: opens on the newest 150 messages, scrolled to the end", s["end"] < 40 and "answer number 399" in s["text"] and "question number 248" not in s["text"] and "load older messages" in s["text"], (s["n"], s["end"]))
        # the reader is mid-way up the newest 150 (message 280 at the top edge), away from the top so nothing auto-loads yet
        pg.evaluate(f"t=>{{const l={LOG};l.scrollTop+=({POS})(t)}}", "question number 280")
        pg.wait_for_timeout(400)
        before = pg.evaluate(POS, "question number 280")
        pg.evaluate(f"[...{LOG}.querySelectorAll('button')].find(b=>b.textContent.includes('load older')).click()")
        grew = wait_for(pg, f"{LOG}.innerText.includes('question number 100')", 10000)
        pg.wait_for_timeout(500)
        after = pg.evaluate(POS, "question number 280")
        check(f"{tag}: 'load older messages' adds the earlier messages", grew, pg.evaluate(STATE)["n"])
        check(f"{tag}: ... and the message being read stays where it was (±40 px)", before is not None and after is not None and abs(after - before) <= 40, (before, after))
        pg.evaluate(f"{LOG}.scrollTop=0")
        done = wait_for(pg, f"{LOG}.innerText.includes('question number 0') && !{LOG}.innerText.includes('load older messages')", 15000)
        check(f"{tag}: scrolling to the top loads the rest by itself (all {N} messages, no more button)", done, pg.evaluate(STATE)["n"])
        pg.context.close()
        # a search hit: the anchored view around message 100
        pg = d.page(phone=phone, voice=True)
        at = (T0 + datetime.timedelta(seconds=100 * 7)).timestamp()
        pg.evaluate("a=>{ANCHOR.set('alpha-dev-1',a);openFullChat('alpha-dev-1','')}", at)
        pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        ok = wait_for(pg, f"{LOG}.innerText.includes('question number 100')", 10000)
        s = pg.evaluate(STATE)
        banner = pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwanc');return !!e&&!e.hidden})()")
        check(f"{tag}: a search hit opens the view AROUND that message with the 'jump to live' banner", ok and banner and "answer number 399" not in s["text"], (ok, banner))
        anc = pg.evaluate("document.querySelector('.cw.full .cwanc').innerHTML")
        pg.evaluate("document.querySelector('.cw.full .cwanc').querySelector('button,a,.cwb')?.click()")
        live = wait_for(pg, f"{LOG}.innerText.includes('answer number 399')", 10000)
        check(f"{tag}: 'jump to live' goes back to the newest messages", live and pg.evaluate(STATE)["end"] < 40, anc[:200])
        pg.context.close()
        # the address: a fresh load of #chat=<name> reopens the chat
        pg = d.page(phone=phone, voice=True)
        pg.goto(d.base + "/#chat=alpha-dev-1")
        reopened = wait_for(pg, f"!!{LOG} && {LOG}.innerText.includes('answer number 399')", 15000)
        check(f"{tag}: #chat=<name> on a fresh page load reopens the chat at the end", reopened, pg.url)
        pg.context.close()
    check("no page errors", not d.errs, d.errs)
    check("no un-faked cct calls", not d.unfaked, d.unfaked)
finally:
    d.close()
raise SystemExit(1 if _e2e.bad else 0)
