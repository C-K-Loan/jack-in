"""HERDR-SPEED: `import cct.cli` must not pull the modules only a spawn / remote hop needs.

Every cct command pays the import before it does anything, so the heavy leaves (the remote
hop and its outbox chain, the launch-only inbound/clip/pty-host set) are imported where they
are used. A new top-level import of one of them is a regression on every phase of every command.
"""

import os
import subprocess
import sys

import pytest
from conftest import REPO

LAZY = (
    "cct.remote",
    "cct.netoutbox",
    "cct.outbox",
    "cct.inbound",
    "cct.clip",
    "cct.ptyhost",
    "uuid",  # drags platform in; only the id mints (db, titler, queuewatch) need it
)


def test_imp_01_the_cli_import_leaves_launch_and_remote_modules_unloaded():
    code = (
        "import sys; sys.path.insert(0, %r); import cct.cli; "
        "print(' '.join(m for m in %r if m in sys.modules))" % (REPO, LAZY)
    )
    # the gate measures subprocesses (COVERAGE_PROCESS_START): coverage itself imports uuid at
    # start-up, which says nothing about cct. Measure the bare import.
    env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_START"}
    r = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    )
    assert r.stdout.split() == [], f"eagerly imported again: {r.stdout.split()}"


@pytest.mark.parametrize("mod", LAZY)
def test_imp_02_each_lazy_module_still_imports_on_demand(mod):
    code = f"import sys; sys.path.insert(0, {REPO!r}); import {mod}"
    subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
