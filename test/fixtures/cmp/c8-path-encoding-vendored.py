# VENDORED path-encoding rule + resume-cwd ancestor walk, verbatim from the live
# monolith, 2026-07-11. CMP-08 property test: 1000 random paths — the rebuild's
# encoder must agree with encode() below on every one; RSM-14 tests the walk.
#
# Sources:
#   encode():        bin/cct:348-350 (resolve_uuid heredoc) — identical copy at
#                    bin/cct:1077 (restore heredoc). Rule: [/._] -> -
#   resume_cwd_for(): bin/cct:352-364 — `claude --resume` must run from the
#                    ANCESTOR of the transcript's cwd whose encoding equals the
#                    transcript's parent-dir name (walk up, never guess).
#   acme decode side: consumes encoded dir
#   names by PREFIX: dirs matching "-home-user-Agent" exactly = root sessions;
#   "-home-user-Agent-<slug>" -> slug via .replace("-home-user-Agent-", "", 1).
#   Consequence: the encoder is lossy ("my.app", "my_app", "my-app" collide) and
#   acme's prefix-strip cannot distinguish them — which is WHY RSM-14 forbids
#   newest-transcript-wins on encoding collisions (must refuse).
import os
import re


def encode(p):
    # Claude encodes a path into a project-dir name by mapping / . _ -> -
    return re.sub(r"[/._]", "-", p)


def resume_cwd_for(jf, cwd_field):
    # `claude --resume <uuid>` finds the conversation under the project dir
    # derived from the CURRENT cwd's encoding. So we must resume from the
    # ancestor of cwd_field whose encoding == the jsonl's parent dir name.
    pdir = os.path.basename(os.path.dirname(jf))
    p = (cwd_field or "").rstrip("/")
    while p and p != "/":
        if encode(p) == pdir:
            return p
        p = os.path.dirname(p)
    if encode("/") == pdir:
        return "/"
    return cwd_field or ""


if __name__ == "__main__":
    import sys

    print(encode(sys.argv[1]))
