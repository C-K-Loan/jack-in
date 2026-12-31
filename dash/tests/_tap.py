"""A SHORT tap on a hold-to-talk button (the mic, the call's talk button), for the browser tests."""


def tap(pg, sel):
    """Press and release in one page task.

    A press over 700 ms STOPS the recording on release (index.html micUp), and on a loaded host the two
    halves of pg.click() can be that far apart: the recording then starts and ends at once. The trial
    click does every click check (visible, stable, not covered) without clicking.
    """
    pg.click(sel, trial=True)
    pg.evaluate("""s=>{const m=document.querySelector(s);for(const t of ['pointerdown','pointerup'])m.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true,pointerType:'mouse',isPrimary:true}))}""", sel)
