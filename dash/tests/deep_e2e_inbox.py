#!/usr/bin/env python3
"""E2E DEEP (weekly, `make deep`; NOT in the PR gate): the inbox through the REAL handler and page (_e2e.py), only `cct send` faked.
the human answers a HARD blocker (button) and a question (Ctrl+Enter): the text reaches `cct send` for THAT agent with the question quoted, the card
leaves the inbox and the badge drops. A REVIEW item whose file is on disk previews inline as rendered markdown (heading, list, table) and the
raw file is served; Desktop and phone (WebKit iPhone 15)."""
import glob
import os
import re

from _e2e import Dash, check, wait_for
from _phone import to_dashboard
import _e2e

MD = "# Plan\n\n- step one\n- step two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"


def seed_review(d, path_in_reason):
    h = d.app.HOME
    os.makedirs(f"{h}/Agent/e2e", exist_ok=True)
    open(f"{h}/Agent/e2e/plan.md", "w").write(MD)
    for f in glob.glob(f"{h}/.claude/agent-status/review-agent.json"):
        t = open(f).read()
        open(f, "w").write(re.sub(r"(?:file:)?/home/user/alpha/plan\.md|file:\S+?(?= please)", lambda _: path_in_reason.replace("HOME", h), t))


def open_inbox(pg):
    to_dashboard(pg)  # on a phone the Recent chats list is the home screen
    pg.evaluate("document.querySelector('.tab[data-t=inbox]').click()")
    wait_for(pg, "document.querySelectorAll('#inbox .qc').length>0", 10000)
    pg.evaluate("document.querySelectorAll('#inbox details').forEach(x=>x.open=true)")


d = Dash()
try:
    seed_review(d, "file:HOME/Agent/e2e/plan.md")
    for phone in (False, True):
        tag = "phone" if phone else "desktop"
        pg = d.page(phone=phone, voice=True)
        open_inbox(pg)
        n0 = pg.evaluate("document.querySelectorAll('#inbox .qc').length")
        # one server, answers persist: the desktop answers the HARD blocker (Ctrl+Enter), the phone then the question (tap)
        kind, quoted = ("q", "which signing key") if phone else ("hard", "need the signing key")
        check(f"{tag}: the inbox lists the open cards (desktop 3: HARD + question + REVIEW, phone 2 after the desktop answer)", n0 == (2 if phone else 3), n0)
        card = pg.locator(f"#inbox .qc.kind-{kind}")
        card.locator("textarea").fill("use key B")
        before = len(d.sends)
        card.locator(".qsend").click() if phone else card.locator("textarea").press("Control+Enter")
        got = wait_for(pg, f"document.querySelectorAll('#inbox .qc.kind-{kind}').length===0", 8000)
        for _ in range(60):
            if len(d.sends) > before:
                break
            pg.wait_for_timeout(100)
        sent = d.sends[before:]
        check(f"{tag}: the answer goes to beta-manager with the {kind} quoted", len(sent) == 1 and sent[0][-2] == "beta-manager" and quoted in sent[0][-1] and sent[0][-1].endswith("use key B"), sent)
        check(f"{tag}: the answered card leaves the inbox", got, pg.evaluate("document.querySelectorAll('#inbox .qc').length"))
        md = wait_for(pg, "(()=>{const e=document.querySelector('#inbox .qc.kind-review .rvmd');return !!e&&!!e.querySelector('h1')&&!!e.querySelector('table')})()", 8000)
        check(f"{tag}: the REVIEW file previews inline as rendered markdown (heading, list, table)", md, pg.evaluate("[...document.querySelectorAll('#inbox .qc.kind-review')].map(e=>e.innerText.slice(0,200))"))
        pg.context.close()
    pg = d.page(voice=True)
    open_inbox(pg)
    raw = pg.evaluate("""async()=>{const j=await (await fetch('/api/state')).json();const it=Object.values(j.inbox).flat().find(x=>x&&x.kind==='review');
      const r=await fetch(`/api/inbox/file?id=${encodeURIComponent(it.id)}&i=0`);return [r.status,(await r.text()).slice(0,12)]}""")
    check("the raw review file is served (200, the markdown)", raw == [200, "# Plan\n\n- st"], raw)
    check("no page errors", not d.errs, d.errs)
    check("no un-faked cct calls", not d.unfaked, d.unfaked)
finally:
    d.close()
raise SystemExit(1 if _e2e.bad else 0)
