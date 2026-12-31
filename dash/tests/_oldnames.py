"""Made-up old names for a dash test: `import _oldnames` after _bootstrap and before app.

This process then reads test/fixtures/old_names.json as cct's packed file of old names. The real one is not in the public copy, and no test may need it.
"""

import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(_ROOT)
from cct import legacy  # noqa: E402

with open(os.path.join(_ROOT, "test", "fixtures", "old_names.json"), "rb") as _fh:
    RAW = _fh.read()
OLD = json.loads(RAW)
legacy._read = lambda: RAW
legacy._load.cache_clear()
