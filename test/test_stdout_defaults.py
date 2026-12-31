"""No cct function may bind sys.stdout / sys.stderr as a default argument.

A default is evaluated at IMPORT time: under pytest (or the daemon) that is a stream that is
closed or dead by the time a later call prints to it ("I/O operation on closed file", or 0 bytes
rc 0). Declare `out: TextIO | None = None` and resolve `sys.stdout` inside the function.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

import cct

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`


def _std_defaults(tree: ast.AST) -> list[int]:
    bad = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for d in [*fn.args.defaults, *fn.args.kw_defaults]:
                if (
                    isinstance(d, ast.Attribute)
                    and isinstance(d.value, ast.Name)
                    and d.value.id == "sys"
                    and d.attr in ("stdout", "stderr")
                ):
                    bad.append(d.lineno)
    return bad


def test_sdf_01_no_function_binds_a_std_stream_default_at_import():
    root = pathlib.Path(cct.__file__).parent
    found = {
        f"{p.name}:{n}": None
        for p in sorted(root.rglob("*.py"))
        for n in _std_defaults(ast.parse(p.read_text()))
    }
    assert not found, f"import-time sys.std* default argument: {sorted(found)}"


def test_sdf_02_the_scan_sees_a_bad_default():
    tree = ast.parse("import sys\ndef f(out=sys.stdout, *, err=sys.stderr, ok=None): ...\n")
    assert _std_defaults(tree) == [2, 2]


def test_sdf_03_a_default_stream_is_resolved_at_the_call(capsys):
    from cct import archive
    from cct.config import Config  # noqa: F401  (signature only)

    assert archive.run.__kwdefaults__["out"] is None
    assert archive.listing.__kwdefaults__["out"] is None
