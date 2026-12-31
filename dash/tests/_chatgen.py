"""SYNTHETIC claude transcripts for the chat-open bench: mixed prose / tool rows, never real data. write(path, bytes, lines) streams the file."""

import json, random

WORDS = "the parser keeps a cursor over the tail of the file and reads only what the page shows next build test gate merge lane".split()


def _prose(rng, n):
    return " ".join(rng.choice(WORDS) for _ in range(n))


def _md(rng, sections):
    """A report-like reply: headings, prose, a list, a table, a code block."""
    out = []
    for _ in range(rng.randint(1, sections)):
        out.append(
            "## "
            + _prose(rng, 4)
            + "\n\n"
            + _prose(rng, rng.randint(15, 70))
            + " **"
            + _prose(rng, 2)
            + "** `"
            + _prose(rng, 1)
            + "`\n\n- "
            + _prose(rng, 8)
            + "\n- "
            + _prose(rng, 9)
        )
        if rng.random() < 0.4:
            out.append(
                "| a | b | c |\n|---|---|---|\n"
                + "\n".join(
                    "| %s | %s | %s |" % (_prose(rng, 2), _prose(rng, 3), _prose(rng, 1))
                    for _ in range(4)
                )
            )
        if rng.random() < 0.3:
            out.append("```python\n" + "\n".join(_prose(rng, 6) for _ in range(8)) + "\n```")
    return "\n\n".join(out)


def _row(kind, i, content, **extra):
    ts = "2026-11-01T%02d:%02d:%02d.000Z" % (i // 3600 % 24, i // 60 % 60, i % 60)
    return json.dumps(
        {
            "type": kind,
            "uuid": "u%08d" % i,
            "timestamp": ts,
            "message": {"role": kind, "content": content, "model": "claude-sonnet-5-5"},
            **extra,
        },
        separators=(",", ":"),
    )


def _pool(rng, avg):
    """(kind, content, big) templates cycled through the file; `avg` is the wanted mean line length in bytes (tool results carry the slack)."""
    pool = []
    for k in range(64):
        out = _prose(rng, max(2, int(avg * (0.1 if k % 16 else 8) * rng.uniform(0.4, 1.6)) // 5))
        pool.append(("user", _prose(rng, rng.randint(5, 60))))
        pool.append(("assistant", [{"type": "text", "text": _md(rng, 12 if k % 8 == 0 else 3)}]))
        pool.append(
            (
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": "grep -n %s file.py" % _prose(rng, 3),
                            "description": _prose(rng, 8),
                        },
                    }
                ],
            )
        )
        pool.append(("user", [{"type": "tool_result", "content": out + "\n" + out * 9}]))
    return pool


def write(path, size, lines, seed=7):
    """About `size` bytes in about `lines` JSONL lines; returns (bytes, lines)."""
    rng = random.Random(seed)
    pool = _pool(rng, size / max(1, lines))
    mean = sum(len(_row(k, 0, c)) for k, c in pool) / len(pool)
    scale = (size / lines) / mean
    pool = [
        (
            k,
            [{**c[0], "content": c[0]["content"][: max(20, int(len(c[0]["content"]) * scale))]}]
            if isinstance(c, list) and c[0]["type"] == "tool_result"
            else c,
        )
        for k, c in pool
    ]
    n = total = 0
    with open(path, "w") as fh:
        while total < size:
            k, c = pool[n % len(pool)]
            row = _row(k, n, c) + "\n"
            fh.write(row)
            total += len(row)
            n += 1
    return total, n
