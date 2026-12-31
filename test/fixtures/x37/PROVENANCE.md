# x37 fixtures: SYNTHETIC panes

All text in this folder is made up (agent-a, host-a, /tmp/x). The files replace real captures of
2026-08-14 and keep only what the #37 tests in `test/test_cov_snd.py` need:

- `control-fresh-84x29-20260814.txt`: a claude pane, 84 columns by 29 rows, whose input box paints
  one pasted message in full: 7 wrapped rows between two borders, then the status footer.
- `control-fresh-84x29-esc-20260814.txt`: the same pane with its escape codes. No test loads it.
- `live-wedge-84x29-20260814.txt`: CAPTURE 1 is the same message with only its first 4 rows
  painted and no closing border, up to the `[pane visible` line. CAPTURE 2 shows a second paste
  below a remnant; no test reads it.

The measured facts behind them (from the real panes, now removed): a fresh pane at this size
painted all 7 rows; the wedged one painted exactly 4, because a task overlay sat above the box.
So the number of painted rows changes at run time and does not follow from the width.
