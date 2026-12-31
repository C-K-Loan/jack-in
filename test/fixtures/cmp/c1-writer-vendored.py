# VENDORED verbatim from an earlier prototype's bin/cct:313-326 (log_message
# heredoc body), 2026-07-11. This is the C1 byte-writer of record. CMP-01 asserts
# the rebuild's bus appends are byte-identical to this function's output for the
# same inputs. Do not modernize (separators/ensure_ascii/field order are the contract).
import fcntl
import json
import sys
import time

log, frm, to, project, priority, kind, text = sys.argv[1:8]
rec = {
    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "from": frm,
    "to": to,
    "project": project,
    "priority": priority,
    "kind": kind,
    "text": text,
}
with open(log, "a") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX)
    fh.write(json.dumps(rec) + "\n")
