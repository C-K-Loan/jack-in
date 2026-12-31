#!/usr/bin/env python3
"""Issue #1167: the dash main tabs and the sortable session headers work from the keyboard. Real page on the fixture dash: nav is a tablist,
the ten tabs are role=tab with a roving tabindex and aria-selected, Tab reaches the selected one, arrows/Home/End move + open, Enter/Space
open, the focus ring shows; the sortable <th> are focusable, Enter/Space sort and aria-sort follows."""
from _e2e import Dash, check
import _e2e

d = Dash()
try:
    pg = d.page()
    on = lambda t: pg.evaluate("t=>document.activeElement.matches('nav .tab[data-t=' + t + ']')", t)
    tab = lambda: pg.evaluate("document.body.dataset.tab")
    attr = lambda sel, a: pg.get_attribute(sel, a)
    check("nav is a tablist", attr("nav", "role") == "tablist")
    tabs = pg.query_selector_all("nav .tab[data-t]")
    check("ten tabs, all role=tab", len(tabs) == 10 and all(t.get_attribute("role") == "tab" for t in tabs), len(tabs))
    check("the selected tab is aria-selected and the only tab stop",
          attr("nav .tab[data-t=sessions]", "aria-selected") == "true" and attr("nav .tab[data-t=sessions]", "tabindex") == "0"
          and attr("nav .tab[data-t=inbox]", "tabindex") == "-1")
    for _ in range(200):
        pg.keyboard.press("Tab")
        if on("sessions"):
            break
    check("Tab reaches the selected tab", on("sessions"))
    check("... and it shows a focus ring", pg.evaluate("getComputedStyle(document.activeElement).outlineStyle") != "none")
    pg.keyboard.press("ArrowRight")
    check("ArrowRight focuses and opens Inbox", on("inbox") and tab() == "inbox")
    check("... aria-selected and the roving tabindex follow",
          attr("nav .tab[data-t=inbox]", "aria-selected") == "true" and attr("nav .tab[data-t=sessions]", "aria-selected") == "false"
          and attr("nav .tab[data-t=inbox]", "tabindex") == "0" and attr("nav .tab[data-t=sessions]", "tabindex") == "-1")
    pg.keyboard.press("End")
    check("End goes to the last tab (Profiles)", on("profiles") and tab() == "profiles")
    pg.keyboard.press("ArrowRight")
    check("ArrowRight wraps to the first tab, skipping the hidden one", on("sessions") and tab() == "sessions")
    pg.keyboard.press("ArrowLeft")
    check("ArrowLeft wraps back to Profiles", on("profiles"))
    pg.keyboard.press("Home")
    check("Home goes to Sessions", on("sessions"))
    pg.keyboard.press("x")
    check("an unrelated key leaves the tab alone", on("sessions") and tab() == "sessions")
    pg.focus("nav .tab[data-t=saved]"); pg.keyboard.press("Enter")
    check("Enter opens a focused tab", tab() == "saved")
    pg.focus("nav .tab[data-t=logs]"); pg.keyboard.press(" ")
    check("Space opens a focused tab", tab() == "logs")
    pg.focus("nav .tab[data-t=sessions]"); pg.keyboard.press("Enter")
    check("back on Sessions", tab() == "sessions")
    th = pg.query_selector("th[data-k=engine]")
    check("sortable headers are focusable", th.get_attribute("tabindex") == "0")
    th.focus(); pg.keyboard.press("Enter")
    check("Enter sorts: aria-sort ascending, focus stays", attr("th[data-k=engine]", "aria-sort") == "ascending" and pg.evaluate("document.activeElement.dataset.k") == "engine")
    pg.keyboard.press(" ")
    check("Space reverses: descending", attr("th[data-k=engine]", "aria-sort") == "descending")
    pg.keyboard.press("x")
    check("an unrelated key on a header does nothing", attr("th[data-k=engine]", "aria-sort") == "descending")
    check("no page errors", not d.errs, d.errs)
finally:
    d.close()
raise SystemExit(1 if _e2e.bad else 0)
