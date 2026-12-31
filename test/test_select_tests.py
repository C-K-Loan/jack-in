"""select_tests: a diff picks its tier (LOW/MEDIUM/HIGH), its tests, its bench sections; the
unknown is HIGH; the full-gate cadence and the blame ranking work. Runs against a throwaway repo."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "select_tests", Path(__file__).resolve().parent.parent / "_scripts" / "select_tests.py"
)
st = importlib.util.module_from_spec(_SPEC)
sys.modules["select_tests"] = st
_SPEC.loader.exec_module(st)


def _page(css="a{}", box="hello-box", js=""):
    return f"<style>\n{css}\n</style>\n<div id='{box}'></div>\n<script>\n{js}\n</script>\n"


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _put(repo, rel, text):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo with 12 cct modules (a, b import `core`), tests, a dash page and dash tests."""
    for i in range(st.SHARED_IMPORTERS + 1):
        _put(tmp_path, f"cct/m{i}.py", "from . import core\nX = 1\n")
    _put(tmp_path, "cct/core.py", "Y = 1\n")
    _put(tmp_path, "cct/leaf.py", '"""Doc."""\n\n\ndef f():\n    """Inner."""\n    return 1\n')
    _put(tmp_path, "cct/orphan.py", "Z = 1\n")
    _put(tmp_path, "cct/messaging.py", "M = 1\n")
    _put(tmp_path, "test/test_leaf.py", "from cct import leaf\n")
    _put(tmp_path, "test/test_qa.py", "pass\n")  # one of ALWAYS_CORE: whole-tree invariants
    _put(tmp_path, "test/test_m0.py", "import cct.m0\nGUIDE = 'GUIDE.md'\n")
    _put(tmp_path, "docs/GUIDE.md", "hi\n")
    _put(tmp_path, "dash/index.html", _page())
    _put(tmp_path, "dash/app.py", "def serve_thing():\n    return 1\n")
    _put(tmp_path, "dash/static/x.svg", "<svg/>")
    _put(tmp_path, "dash/tests/test_hello.py", "sel = '#hello-box'; name = 'x.svg'\n")
    _put(tmp_path, "dash/tests/test_other.py", "pass\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    monkeypatch.setattr(st, "ROOT", tmp_path)
    return tmp_path


def _run(repo, files, **kw):
    """Commit `files` ({path: text or None to delete}) on top of base and select against it."""
    for rel, text in files.items():
        if text is None:
            (repo / rel).unlink()
        else:
            _put(repo, rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    return st.select("HEAD~1", "HEAD", st.changed("HEAD~1", "HEAD"), **kw)


def test_st_01_a_comment_or_docstring_edit_is_low(repo):
    res = _run(repo, {"cct/leaf.py": '"""New doc."""\n# a comment\n\n\ndef f():\n    return 1\n'})
    assert res["tier"] == "LOW" and not res["full"]
    assert res["files"][0]["why"].startswith("comments")
    assert res["core_tests"] == ["test/test_leaf.py", "test/test_qa.py"]


def test_st_02_a_real_edit_of_a_leaf_module_is_medium_with_its_tests(repo):
    res = _run(repo, {"cct/leaf.py": '"""Doc."""\n\n\ndef f():\n    return 2\n'})
    assert (
        res["tier"] == "MEDIUM"
        and res["core_tests"] == ["test/test_leaf.py", "test/test_qa.py"]
        and not res["full"]
    )


def test_st_03_a_shared_core_module_a_send_path_module_or_tooling_is_high(repo):
    assert _run(repo, {"cct/core.py": "Y = 2\n"})["tier"] == "HIGH"
    assert _run(repo, {"cct/messaging.py": "M = 2\n"})["files"][0]["why"].startswith("send path")
    res = _run(repo, {"_scripts/new_tool.sh": "x\n"})  # a new tooling file: test_qa's allowlist
    assert "test/test_qa.py" in res["core_tests"] and res["tier"] == "HIGH"
    res = _run(repo, {"Makefile": "x:\n"})
    assert res["tier"] == "HIGH" and res["full"]


def test_st_04_unknown_and_untested_files_are_high(repo):
    assert _run(repo, {"cct/orphan.py": "Z = 2\n"})["files"][0]["why"] == "no test maps to it"
    assert _run(repo, {"weird/thing.bin": "x"})["files"][0]["why"] == "unmapped file"
    assert _run(repo, {"dash/odd.bin": "x"})["files"][0]["why"] == "unmapped dash file"


def test_st_05_a_wide_diff_is_high_and_an_empty_one_is_low(repo):
    files = {f"dash/w{i}.py": "W = 1\n" for i in range(st.MAX_FILES + 1)}  # each MEDIUM alone
    res = _run(repo, files)
    assert res["tier"] == "HIGH" and "more than" in res["files"][-1]["why"]
    empty = st.select("HEAD", "HEAD", [])
    assert empty["tier"] == "LOW" and empty["files"][0]["why"] == "nothing changed"


def test_st_06_tests_only_and_docs_are_low_and_select_themselves(repo):
    res = _run(repo, {"test/test_leaf.py": "from cct import leaf  # x\n", "docs/GUIDE.md": "bye\n"})
    assert res["tier"] == "LOW"
    assert res["core_tests"] == [
        "test/test_leaf.py",
        "test/test_m0.py",
        "test/test_qa.py",
    ]  # the doc a test names
    res = _run(repo, {"dash/tests/test_other.py": "pass  # x\n"})
    assert res["tier"] == "LOW" and res["dash_tests"] == ["tests/test_other.py"]
    gone = _run(repo, {"test/test_leaf.py": None, "dash/tests/test_other.py": None})
    assert gone["core_tests"] == [] and gone["dash_tests"] == []


def test_st_07_dash_css_assets_and_pages(repo):
    css = _run(
        repo,
        {"dash/index.html": _page("a{b:c}")},
    )
    assert css["tier"] == "LOW" and css["files"][0]["why"] == "css-only"
    assert css["dash_tests"] == [st.DASH_ALL]  # no changed id/selector in a pure style edit
    asset = _run(repo, {"dash/static/x.svg": "<svg><g/></svg>"})
    assert asset["tier"] == "LOW" and asset["dash_tests"] == ["tests/test_hello.py"]
    page = _run(
        repo,
        {"dash/index.html": _page("a{b:c}", js="go()")},
    )
    assert page["tier"] == "MEDIUM" and page["dash_tests"] == [st.DASH_ALL]
    box = _run(
        repo,
        {"dash/index.html": _page("a{b:c}", "hello-box2", "go()")},
    )
    assert box["dash_tests"] == ["tests/test_hello.py"]  # the OLD id (a removed line) is named
    mod = _run(repo, {"dash/app.py": "def serve_thing():\n    return 'hello-box'\n"})
    assert mod["tier"] == "MEDIUM" and mod["dash_tests"] == ["tests/test_hello.py"]


def test_st_07b_removed_app_dirs_helpers_and_wide_diffs(repo):
    # usagemeter/ moved out of this repo (#996): an unmapped path is HIGH, the safe side
    gone = _run(repo, {"usagemeter/scripts/x.py": "A = 1\n"})
    assert gone["tier"] == "HIGH" and gone["core_tests"] == []
    _put(repo, "dash/tests/_helper.py", "H = 1\n")
    _put(repo, "dash/tests/test_uses.py", "import _helper\n")
    helper = _run(repo, {"dash/tests/_helper.py": "H = 2\n"})
    assert helper["tier"] == "MEDIUM" and helper["dash_tests"] == ["tests/test_uses.py"]
    lone = _run(repo, {"dash/tests/_lonely.py": "L = 1\n"})
    assert lone["dash_tests"] == [st.DASH_ALL]
    icons = _run(repo, {f"dash/static/i{i}.svg": "<svg/>" for i in range(st.MAX_FILES + 5)})
    assert icons["tier"] == "LOW"  # 30 assets are one change, not 30


def test_st_08_the_recorded_map_and_the_heuristic_are_united_and_neighbours_are_added(
    repo, tmp_path
):
    cmap = repo / "cmap.json"
    cmap.write_text(
        json.dumps({"cct/leaf.py": ["test/test_mapped.py"], "cct/m1.py": ["test/test_n.py"]})
    )
    res = _run(
        repo, {"cct/leaf.py": '"""Doc."""\n\n\ndef f():\n    return 3\n'}, map_path=str(cmap)
    )
    # UNION: a stale map entry no longer hides the tests the grep finds (test_leaf imports leaf)
    assert res["core_tests"] == ["test/test_leaf.py", "test/test_mapped.py", "test/test_qa.py"]
    bad = repo / "bad.json"
    bad.write_text("[1]")
    assert (
        st.load_map(str(bad)) == {}
        and st.load_map(str(repo / "nope")) == {}
        and st.load_map(None) == {}
    )
    _put(repo, "cct/leaf2.py", "from . import leaf\n")
    _put(repo, "cct/leaf.py", "from . import leaf2\nQ = 1\n")  # leaf2 imports leaf: a neighbour


def test_st_09_bench_sections_follow_the_paths(repo):
    send = ["send", "burst", "busy", "sendphase", "integrity", "dialogue"]
    assert st.bench_sections(["cct/messaging.py", "x.md"]) == send
    both = st.bench_sections(["cct/netoutbox.py", "dash/index.html"])
    assert both == [
        "send",
        "queue",
        "deadlink",
        "sender",
        "integrity",
        "webui",
        "phone",
        "livereply",
    ]
    assert st.bench_sections(["dash/app.py"])[0] == "traffic"
    assert st.bench_sections(["README.md", "dash/static/x.svg"]) == ["webui", "phone", "livereply"]
    assert st.bench_sections(["cct/promptcli.py"]) == ["promptsize"]
    assert "fleetview" not in st.bench_sections(["dash/index.html"])  # Alt+R is the CLI pager
    res = st.select("HEAD", "HEAD", [("M", "cct/promptcli.py")])
    assert "promptsize[--quick]" in st.render(res)
    assert not (set(st.BENCH_FLAGS) - {s for _, ids in st.BENCH_SECTIONS for s in ids.split()})


def test_st_10_importers_and_new_and_broken_files(repo):
    imp = st.importers()
    assert len(imp["core"]) == st.SHARED_IMPORTERS + 1 and imp["leaf"] == set()
    added = _run(repo, {"cct/fresh.py": "A = 1\n"})
    assert added["files"][0]["why"] == "no test maps to it"
    assert st.comment_only("HEAD", "HEAD", "cct/missing.py") is False
    _put(repo, "cct/broken.py", "def (: unparsable_name\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "b")
    assert st.comment_only("HEAD~1", "HEAD", "cct/broken.py") is False
    assert st.tokens("HEAD~1", "HEAD", "cct/broken.py") == {"unparsable_name"}  # text, not AST


def test_st_11_render_and_cli(repo, capsys):
    _put(repo, "docs/GUIDE.md", "bye\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "doc")
    assert st.main(["select", "--base", "HEAD~1", "--head", "HEAD"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("TIER: LOW   FULL GATE: no") and "CORE_TESTS: test/test_m0.py" in out
    assert st.main(["select", "--json", "--files", "Makefile"]) == st.EXIT_FULL
    assert json.loads(capsys.readouterr().out)["tier"] == "HIGH"
    assert st.main(["select", "--bogus"]) == 2


def test_st_12_due_by_merge_count_and_by_age_and_record(repo, tmp_path, capsys):
    state = tmp_path / "state.json"
    yes, why = st.due(str(state), every=2, hours=24, head="HEAD", record=True)
    assert yes and "merge(s)" in why  # never ran: due
    assert st.due(str(state), every=2, hours=24, head="HEAD", record=False)[0] is False
    _put(repo, "docs/a.md", "1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "1")
    _put(repo, "docs/b.md", "1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "2")
    assert st.due(str(state), every=2, hours=24, head="HEAD", record=False)[0] is True
    state.write_text(json.dumps({"sha": _git(repo, "rev-parse", "HEAD").strip(), "t": 0}))
    assert st.due(str(state), every=9, hours=1, head="HEAD", record=False)[0] is True  # old
    assert st.main(["due", "--state", str(state), "--every", "9", "--hours", "1"]) == 0
    assert "FULL GATE DUE" in capsys.readouterr().out
    state.write_text(json.dumps({"sha": _git(repo, "rev-parse", "HEAD").strip(), "t": 9e12}))
    assert st.main(["due", "--state", str(state), "--every", "9"]) == 1
    assert capsys.readouterr().out.startswith("not due")


def test_st_13_blame_names_the_merge_that_touches_the_failing_tests(repo, capsys):
    good = _git(repo, "rev-parse", "HEAD").strip()
    _put(repo, "docs/x.md", "1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "innocent")
    _put(repo, "test/test_leaf.py", "from cct import leaf  # broke\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "culprit")
    cmap = repo / "m.json"
    cmap.write_text(json.dumps({"cct/leaf.py": ["test/test_leaf.py"]}))
    rows = st.blame(good, "HEAD", ["test/test_leaf.py::test_x"], str(cmap))
    assert rows[0]["subject"] == "culprit" and rows[0]["overlap"] == ["test/test_leaf.py"]
    assert rows[1]["overlap"] == []
    assert (
        st.main(["blame", "--good", good, "--bad", "HEAD", "--failed", "test/test_leaf.py::t"]) == 0
    )
    assert "culprit" in capsys.readouterr().out.splitlines()[0]
    _put(repo, "cct/leaf.py", "Q = 5\n")  # a source edit counts through the map
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "source")
    assert st.blame(good, "HEAD", ["test/test_leaf.py::x"], str(cmap))[0]["subject"] in (
        "source",
        "culprit",
    )


def test_st_14_build_map_turns_contexts_into_a_file_map(repo, tmp_path):
    coverage = pytest.importorskip("coverage")
    data = coverage.CoverageData(basename=str(tmp_path / ".cov"))
    leaf, core = repo / "cct" / "leaf.py", repo / "cct" / "core.py"
    data.set_context("test/test_leaf.py::test_a|run")
    data.add_arcs({str(leaf): {(1, 2): None}})
    data.set_context("test/test_m0.py::test_b|setup")  # a fixture phase does not count
    data.add_arcs({str(leaf): {(1, 2): None}})
    data.set_context("test/test_m0.py::test_b|run")
    data.add_arcs({str(core): {(1, 2): None}})
    data.add_arcs({str(repo / "test" / "test_qa.py"): {(1, 2): None}})  # not a cct source: ignored
    data.write()
    out = tmp_path / "map.json"
    assert st.build_map(str(tmp_path / ".cov"), str(out)) == 2
    assert json.loads(out.read_text()) == {
        "cct/core.py": ["test/test_m0.py"],
        "cct/leaf.py": ["test/test_leaf.py"],
    }


def test_st_15_a_module_run_mostly_by_subprocesses_is_high(repo, tmp_path):
    coverage = pytest.importorskip("coverage")
    data = coverage.CoverageData(basename=str(tmp_path / ".cov15"))
    leaf = repo / "cct" / "leaf.py"  # body lines 5 and 6
    data.add_arcs({str(leaf): {(5, 6): None}})  # a subprocess: no test context at all
    data.set_context("test/test_leaf.py::test_a|run")
    data.add_arcs({str(leaf): {(-4, 5): None}})  # the test itself reaches line 5 only
    data.add_arcs({str(repo / "cct" / "core.py"): {(-1, 1): None}})  # no function bodies: no share
    data.write()
    out = tmp_path / "map15.json"
    assert st.build_map(str(tmp_path / ".cov15"), str(out)) == 2
    built = json.loads(out.read_text())
    assert built["cct/leaf.py"] == ["test/test_leaf.py"]
    assert built[st.BLIND_KEY] == {"cct/leaf.py": 0.5}  # line 6 is known only to a subprocess
    assert st.load_map(str(out))[st.BLIND_KEY] == {"cct/leaf.py": 0.5}  # kept as a dict, not listed
    edit = {"cct/leaf.py": '"""Doc."""\n\n\ndef f():\n    """Inner."""\n    return 2\n'}
    res = _run(repo, edit, map_path=str(out))
    assert res["tier"] == "HIGH" and res["full"]
    why = {r["file"]: r["why"] for r in res["files"]}
    assert "only in subprocesses" in why["cct/leaf.py"]
    # a small blind share (or an older map without the key) keeps the selected-tests flow
    small = tmp_path / "small.json"
    small.write_text(
        json.dumps({"cct/leaf.py": ["test/test_leaf.py"], st.BLIND_KEY: {"cct/leaf.py": 0.04}})
    )
    edit2 = {"cct/leaf.py": '"""Doc."""\n\n\ndef f():\n    """Inner."""\n    return 3\n'}
    res2 = _run(repo, edit2, map_path=str(small))
    assert {r["file"]: r["tier"] for r in res2["files"]}["cct/leaf.py"] == "MEDIUM"
