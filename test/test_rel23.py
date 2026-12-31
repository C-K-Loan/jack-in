"""#23: the one item of the grab-bag still open on main (the rest was fixed by COR)."""

import json

import pytest

pytestmark = pytest.mark.integration


def test_rel23_01_task_depends_ignores_non_ascii_digits(iso):
    """`--depends '2,²'` raised ValueError out of main(): '²'.isdigit() is true, int() fails."""
    name = iso.name("tasker")
    iso.write_mapping(name, uuid="u-tasker", project=iso.name("proj"))
    r = iso.run("task", "add", "x", "--depends", "2,²,٣", "--name", name, "--json", check=0)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["depends_on"] == [2]
