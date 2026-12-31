"""The harness removes the temp dirs a test made, and refuses an unsafe temp dir."""

from __future__ import annotations

import os
import tempfile

import conftest as C
import pytest
import tmpown

HERE = os.path.dirname(os.path.abspath(__file__))


def test_a_failing_block_leaves_no_dir_and_others_dirs_stay(tmp_path):
    real = tempfile.mkdtemp
    made = []

    def failing_test() -> None:
        with tmpown.owned(HERE):
            made.append(tempfile.mkdtemp(dir=tmp_path))
            with tempfile.TemporaryDirectory(dir=tmp_path) as own:
                made.append(own)
            raise RuntimeError("the test failed")

    with pytest.raises(RuntimeError):
        failing_test()
    assert tempfile.mkdtemp is real
    assert [os.path.exists(p) for p in made] == [False, False]


def test_a_dir_made_by_other_code_is_left_alone(tmp_path):
    with tmpown.owned(os.path.join(HERE, "nowhere", "")):
        theirs = tempfile.mkdtemp(dir=tmp_path)
    assert os.path.isdir(theirs)


def test_the_autouse_fixture_is_on():
    assert tempfile.mkdtemp.__qualname__.startswith("tracking.")


def test_unsafe_parent_names_a_shared_folder_without_the_sticky_bit(tmp_path):
    shared = tmp_path / "shared"
    inner = shared / "inner"
    inner.mkdir(parents=True)
    inner.chmod(0o755)
    shared.chmod(0o755)
    assert tmpown.unsafe_parent(str(inner)) == ""
    shared.chmod(0o1777)
    assert tmpown.unsafe_parent(str(inner)) == ""
    for mode in (0o777, 0o775):
        shared.chmod(mode)
        assert tmpown.unsafe_parent(str(inner)).startswith(f"{os.path.realpath(shared)} (mode ")


def test_pytest_refuses_an_unsafe_temp_dir_with_one_line(monkeypatch):
    monkeypatch.setattr(C.tmpown, "unsafe_parent", lambda _p: "/x (mode 777, uid 0)")
    with pytest.raises(pytest.UsageError, match="unsafe temp dir"):
        C._refuse_unsafe_tmpdir()
    monkeypatch.setattr(C.tmpown, "unsafe_parent", lambda _p: "")
    assert C._refuse_unsafe_tmpdir() is None
