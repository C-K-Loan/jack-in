#!/usr/bin/env python3
"""Rebuild the two Latin subsets of JetBrains Mono the page loads first (fonts/JetBrainsMono-{Regular,Bold}-latin.woff2). The full files stay next to them and are only downloaded when a character outside
the subset's unicode-range appears (Greek, Cyrillic, more symbols): see the @font-face rules in index.html. OFL 1.1: fonts/OFL.txt applies to the subsets too (the notice names no reserved font name).
fonttools + brotli are NOT in the dash environments: run this in a throwaway venv (python3 -m venv /tmp/fv && /tmp/fv/bin/pip install fonttools brotli && /tmp/fv/bin/python tools/font_subset.py)."""
import os, subprocess, sys
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# keep in step with the unicode-range of the subset @font-face rules in index.html
RANGE = "U+0020-007E,U+00A0-017F,U+2010-2027,U+2030-203A,U+2190-21FF,U+2500-25FF,U+2713-2718,U+276F,U+27E8-27E9,U+2318,U+2325,U+2303,U+2304,U+2328,U+22EF,U+2260,U+221E,U+2197,U+26A0,U+26A1,U+2736,U+0192"
for w in ("Regular", "Bold"):
    src, out = f"{HERE}/fonts/JetBrainsMono-{w}.woff2", f"{HERE}/fonts/JetBrainsMono-{w}-latin.woff2"
    subprocess.run([os.path.join(os.path.dirname(sys.executable), "pyftsubset"), src, f"--unicodes={RANGE}", "--layout-features=*", "--flavor=woff2", f"--output-file={out}"], check=True)
    print(out, os.path.getsize(out), "bytes (full:", os.path.getsize(src), ")")

# the unicode-range of the FULL-font rules = the font's cmap minus RANGE (so a character the font lacks never downloads the big file); print it for index.html
from fontTools.ttLib import TTFont
sub = set()
for part in RANGE.split(","):
    a = part[2:]
    if "-" in a:
        lo, hi = a.split("-"); sub |= set(range(int(lo, 16), int(hi, 16) + 1))
    else:
        sub.add(int(a, 16))
rest = sorted((set(TTFont(f"{HERE}/fonts/JetBrainsMono-Regular.woff2").getBestCmap()) | set(TTFont(f"{HERE}/fonts/JetBrainsMono-Bold.woff2").getBestCmap())) - sub)
rs, s, p = [], None, None
for x in rest:
    if s is None: s = p = x
    elif x == p + 1: p = x
    else: rs.append((s, p)); s = p = x
rs.append((s, p))
print("full-font unicode-range:", ",".join(f"U+{a:X}" if a == b else f"U+{a:X}-{b:X}" for a, b in rs))
