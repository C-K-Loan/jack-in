"""P1 cell profiles S9: the tools catalog, the image recipe, the mirror presets, the proxy config.

PURE tables and text except the image-step runs: those execute the emitted provisioning shell
against temp files with FAKES for podman, sudo, stat and install in a stub PATH (never the real
binaries, never a real host path), plus `sed`/`sh` on temp files to prove the Containerfile's own
sed line behaves. No network, nothing outside tmp_path is read or written."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess

import pytest

from cct import dbcli, egressbroker, isolation, orgs, runnerplan, settings, toolscatalog
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.usefixtures("no_ambient_secrets")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTAINERFILE = os.path.join(ROOT, "etc", "org-agent", "Containerfile")


@pytest.fixture(autouse=True)
def _no_host_org_agent_tree(tmp_path, monkeypatch):
    """No test in this file reads the checkout's etc/org-agent (gate bounce 325: host
    litter in the real tree bricked every plan() call): the image key is always built
    from this fixed tmp tree. Tests (and the _ImgBox) that set their own _ETC_DIR
    override it."""
    d = tmp_path / "etc-fixture" / "org-agent"
    d.mkdir(parents=True)
    (d / "Containerfile").write_text("FROM scratch\n")
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(d.parent))


# node:22-bookworm-slim ships this as /etc/apt/sources.list.d/debian.sources (http)
BOOKWORM_SOURCES = """\
Types: deb
URIs: http://deb.debian.org/debian
Suites: bookworm bookworm-updates
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: http://deb.debian.org/debian-security
Suites: bookworm-security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
"""


def _cfg(tmp_path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})


def _human(monkeypatch, why=""):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: why)


# ---- the catalog -> build args (golden) -------------------------------------------------------


@pytest.mark.parametrize(
    ("tools", "apt", "pip"),
    [
        ([], "", ""),
        (["build"], "build-essential pkg-config", ""),
        # catalog order, not input order
        (["media", "build"], "build-essential pkg-config imagemagick", ""),
        (["build", "build", "sqlite"], "build-essential pkg-config sqlite3", ""),  # once each
        (
            list(toolscatalog.TOOLS),
            "build-essential pkg-config sqlite3 imagemagick",
            "pyserial protobuf flipperzero-protobuf",  # the flipper row is pip-only
        ),
    ],
)
def test_tc_01_catalog_to_build_args_golden(tools, apt, pip):
    assert toolscatalog.build_args(tools) == {"CCT_APT": apt, "CCT_PIP": pip, "CCT_NPM": ""}


def test_tc_01b_the_flipper_row_is_pip_only_and_reaches_the_build():
    # the devices plugin's cell tooling: pyserial + protobuf + the official RPC definitions
    got = toolscatalog.build_args(["flipper"])
    assert got["CCT_APT"] == "" and got["CCT_NPM"] == ""
    assert got["CCT_PIP"] == "pyserial protobuf flipperzero-protobuf"
    # and the full-catalog golden carries it in the pip column, apt untouched
    assert toolscatalog.build_args(list(toolscatalog.TOOLS))["CCT_PIP"] == (
        "pyserial protobuf flipperzero-protobuf"
    )


def test_tc_02_unknown_names_and_free_text_never_reach_the_build():
    for bad in (["build", "curl"], ["$(id)"], ["sqlite; rm -rf /"], [""]):
        with pytest.raises(ValueError, match="not in the tools catalog"):
            toolscatalog.build_args(bad)
    assert tuple(toolscatalog.TOOLS) == isolation.CATALOG  # one table, two views
    assert toolscatalog.TOOLS
    for name in toolscatalog.TOOLS:  # every catalog package is a plain Debian package name
        assert len(toolscatalog.TOOLS[name]) == 3 and any(toolscatalog.TOOLS[name]), name
        for pkgs in toolscatalog.TOOLS[name]:
            assert all(re.fullmatch(r"[a-z0-9][a-z0-9+._-]*", p) for p in pkgs)


def test_tc_03_tools_hash_is_stable_and_order_free():
    assert toolscatalog.tools_hash([]) == "none"
    h = toolscatalog.tools_hash(["build", "sqlite"])
    assert h == toolscatalog.tools_hash(["sqlite", "build"]) and re.fullmatch(r"[0-9a-f]{12}", h)
    assert h != toolscatalog.tools_hash(["build"])


def test_tc_04_build_command_golden_per_tools_set():
    pre = "sudo -u u env XDG_RUNTIME_DIR=/run/user/$(id -u u) podman build "
    post = "-t cct-org-agent -f $d/Containerfile $d"
    assert toolscatalog.build_command("u", []) == f"{pre}--label cct.tools=none {post}"
    got = toolscatalog.build_command("u", ["build", "sqlite"])
    assert got == (
        f"{pre}--build-arg CCT_APT='build-essential pkg-config sqlite3' "
        f"--label cct.tools={toolscatalog.tools_hash(['build', 'sqlite'])} {post}"
    )
    assert shlex.split(got)[:3] == ["sudo", "-u", "u"]  # the quoting parses: one arg per value


# ---- mirror presets ---------------------------------------------------------------------------


def test_tc_05_preset_expansion():
    assert toolscatalog.expand_allow(["@pkg-mirrors"]) == [
        "deb.debian.org:443",
        "pypi.org:443",
        "files.pythonhosted.org:443",
        "registry.npmjs.org:443",
    ]
    got = toolscatalog.expand_allow(["a.io:443", " @PKG-mirrors ", "pypi.org:443", "@git-mirrors"])
    assert got[0] == "a.io:443" and got.count("pypi.org:443") == 1
    assert "github.com:443" in got and "release-assets.githubusercontent.com:443" in got
    with pytest.raises(ValueError, match="unknown preset '@nope'"):
        toolscatalog.expand_allow(["@nope"])


def test_tc_06_preset_gates_are_the_human_only_allow_gates(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _human(monkeypatch)
    assert (
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "on", "allow=@pkg-mirrors"])
        == 0
    )
    assert isolation.effective_sandbox(cfg, "acme", "f1")["allow"] == list(
        toolscatalog.MIRRORS["@pkg-mirrors"]
    )
    assert (
        dbcli.cmd_org(cfg, ["set-net", "acme", "--fleet", "f1", "allowlist", "allow=@git-mirrors"])
        == 0
    )
    assert egressbroker.effective(cfg, "acme", "f1") == {
        "mode": "allowlist",
        "allow": list(toolscatalog.MIRRORS["@git-mirrors"]),
    }
    capsys.readouterr()
    _human(monkeypatch, "under an agent")  # adding a preset widens: refused for a non-human
    with pytest.raises(CctError, match=r"adds .*deb\.debian\.org:443"):
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f2", "on", "allow=@pkg-mirrors"])
    with pytest.raises(CctError, match="refused"):
        dbcli.cmd_org(cfg, ["set-net", "acme", "--fleet", "f1", "allowlist", "allow=@pkg-mirrors"])
    for verb in (
        ["set-isolation", "acme", "allow=@nope"],
        ["set-net", "acme", "allowlist", "allow=@nope"],
    ):
        with pytest.raises(CctError, match="unknown preset"):
            dbcli.cmd_org(cfg, verb)


def test_tc_07_builder_preset_prints_the_mirror_preset(tmp_path, capsys):
    assert dbcli.cmd_org(_cfg(tmp_path), ["cell-profile", "show", "builder", "acme"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "cct org set-isolation acme root=on",
        "cct org set-net acme allowlist allow=@pkg-mirrors",
    ]


# ---- the image: Containerfile text, the proxy config files, the sources file -------------------


def _containerfile():
    with open(CONTAINERFILE, encoding="utf-8") as fh:
        return fh.read()


def test_tc_08_containerfile_args_come_only_from_the_catalog_vars():
    text = _containerfile()
    assert re.findall(r"^ARG (CCT_\w+)=", text, re.MULTILINE) == [
        *("CCT_APT", "CCT_PIP", "CCT_NPM"),
        *(
            "CCT_BROWSER",
            "CCT_DESKTOP",
        ),  # an epoch, and on, made by cct (toolscatalog.BROWSER_EPOCH)
    ]
    assert text.index('ARG CCT_APT=""') < text.index("apt-get install")
    assert "${CCT_APT}" in text and "${CCT_PIP}" in text and "${CCT_NPM}" in text


def test_tc_09_proxy_config_files_point_at_the_cells_broker():
    text = _containerfile()
    proxy = "http://127.0.0.1:3128"
    for needle in (
        f'Acquire::http::Proxy "{proxy}";',
        f'Acquire::https::Proxy "{proxy}";',
        "/etc/apt/apt.conf.d/90cct-proxy",
        f"proxy = {proxy}",
        "/etc/pip.conf",
        f"proxy={proxy}",
        f"https-proxy={proxy}",
        "/usr/local/etc/npmrc",
        "/etc/gitconfig",
        "[http]",
    ):
        assert needle in text, needle
    assert text.index("apt-get install") < text.index("90cct-proxy")  # build has direct network
    assert "break-system-packages" in text


def test_tc_10_apt_sources_go_https_and_deb_debian_org_covers_security(tmp_path):
    text = _containerfile()
    pat = r"RUN (sed -i 's\|http://[^']+' /etc/apt/sources\.list\.d/debian\.sources)"
    sed = re.search(pat, text)
    assert sed, "the https switch of the apt sources is gone"
    f = tmp_path / "debian.sources"
    f.write_text(BOOKWORM_SOURCES)
    cmd = sed[1].replace("/etc/apt/sources.list.d/debian.sources", str(f))
    subprocess.run(["sh", "-c", cmd], check=True)
    uris = re.findall(r"^URIs: (\S+)", f.read_text(), re.MULTILINE)
    assert uris == ["https://deb.debian.org/debian", "https://deb.debian.org/debian-security"]
    hosts = {u.split("//")[1].split("/")[0] + ":443" for u in uris}
    assert hosts <= set(toolscatalog.MIRRORS["@pkg-mirrors"])  # no security.debian.org needed
    assert "security.debian.org" not in " ".join(toolscatalog.MIRRORS["@pkg-mirrors"])


# ---- provisioning: the build step and the stamp -----------------------------------------------


def _build_step(monkeypatch, tmp_path, tools, stamp=""):
    """The image step, with the shared image archive rooted in tmp (never the real /srv)."""
    monkeypatch.setattr(runnerplan, "IMAGE_ARCHIVE_ROOT", str(tmp_path / "img-archive"))
    steps = runnerplan.plan("ghost", "/o/ghost", [], "user", 200000, tools=tools, stamp=stamp)
    (cmd,) = [c for t, c in steps if t.startswith("build the org image")]
    title = [t for t, c in steps if c is cmd][0]
    return title, cmd


def test_tc_11_the_build_step_carries_args_label_and_stamp(tmp_path, monkeypatch):
    title, cmd = _build_step(
        monkeypatch, tmp_path, ["build", "sqlite"], "/h/.cct/egress/ghost.image"
    )
    assert "tools build,sqlite" in title and "--build-arg CCT_APT=" in cmd
    assert f"--label cct.tools={toolscatalog.tools_hash(['build', 'sqlite'])}" in cmd
    assert cmd.endswith("\nprintf '%s\\n' build,sqlite > /h/.cct/egress/ghost.image")
    title, cmd = _build_step(monkeypatch, tmp_path, [])  # no tools, no stamp: plan() caller
    assert "tools " not in title and "--build-arg" not in cmd and "ghost.image" not in cmd
    # the stamp write is the only thing after rc
    assert cmd.splitlines()[-1].startswith("[ $rc = 0 ] || exit $rc")
    assert "--label cct.tools=none" in cmd


def test_tc_12_a_failed_build_stops_the_script_and_writes_no_stamp(tmp_path, monkeypatch):
    etc = tmp_path / "etc" / "org-agent"
    etc.mkdir(parents=True)
    (etc / "Containerfile").write_text("FROM scratch\n")
    stamp = tmp_path / "egress" / "ghost.image"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "sudo"  # the cell-user hop: exits per $BUILD_RC
    fake.write_text('#!/bin/sh\nexit "${BUILD_RC:-0}"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(tmp_path / "etc"))
    _, cmd = _build_step(monkeypatch, tmp_path, ["sqlite"], str(stamp))
    env = {**os.environ, "PATH": f"{bindir}:/usr/bin:/bin", "BUILD_RC": "3"}
    # inside the real script other steps follow: they must not run after a failed build
    text = runnerplan.script("ghost", [("image", cmd), ("next", "echo NEXT-STEP")], probe=False)
    bad = subprocess.run(["sh", "-c", text], env=env, capture_output=True, text=True, check=False)
    assert bad.returncode == 3 and not stamp.exists()
    assert "== 1/2: image" in bad.stdout and "NEXT-STEP" not in bad.stdout
    ok = subprocess.run(
        ["sh", "-euc", cmd], env={**env, "BUILD_RC": "0"}, capture_output=True, check=False
    )
    assert ok.returncode == 0 and stamp.read_text() == "sqlite\n"


def test_tc_13_plan_steps_read_tools_from_the_cell_setting(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    _human(monkeypatch)
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "on", "tools=sqlite,build"])
    monkeypatch.setattr(runnerplan, "_refuse_dev_tree", lambda cfg: None)
    steps = runnerplan._plan_steps(
        cfg, "acme", "f1", "acme", "acme--f1", [], "user", 200000, runnerplan.Env()
    )
    (cmd,) = [c for t, c in steps if t.startswith("build the org image")]
    assert "CCT_APT='build-essential pkg-config sqlite3'" in cmd
    assert isolation.image_stamp_path(cfg, "acme", "f1") in cmd


# ---- status: image stale / ok ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tools", "stamp", "want"),
    [
        ([], None, ""),
        ([], "\n", ""),
        (["sqlite"], None, "stale"),
        (["sqlite"], "build\n", "stale"),
        (["sqlite", "build"], "build,sqlite\n", "ok"),  # a stamp is canonical; so is the setting
        ([], "sqlite\n", "stale"),  # a tool was dropped from the setting: the image still has it
    ],
)
def test_tc_14_image_state_table(tools, stamp, want):
    assert toolscatalog.image_state(tools, stamp) == want


def test_tc_15_cct_org_isolation_shows_image_state(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _human(monkeypatch)
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "tools=sqlite"])
    capsys.readouterr()
    assert dbcli.cmd_org(cfg, ["isolation", "acme"]) == 0
    assert "tools=sqlite (image stale: rebuild)" in capsys.readouterr().out
    stamp = isolation.image_stamp_path(cfg, "acme")
    os.makedirs(os.path.dirname(stamp))
    with open(stamp, "w", encoding="utf-8") as fh:
        fh.write("sqlite\n")
    assert dbcli.cmd_org(cfg, ["isolation", "acme"]) == 0
    assert "tools=sqlite (image ok)" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["isolation", "acme", "--json"]) == 0
    assert '"image": "ok"' in capsys.readouterr().out
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "off"})  # no tools, no image
    os.remove(stamp)
    assert dbcli.cmd_org(cfg, ["isolation", "acme"]) == 0
    assert "image" not in capsys.readouterr().out


# ---- image reuse: the content key, the builder script, the fail-closed load --------------------

_FAKE_DIGEST = (
    "sha256:" + "c" * 64
)  # what a fake `podman image inspect --format {{.Digest}}` answers
_FAKE_ID = "sha256:" + "e" * 64  # ... and --format {{.Id}}: what the builder saves BY, never by tag
_CELL_BUILD_RE = (  # the cell's local build call ($d expands to the run's own mktemp dir)
    r"cct-org-ghost build --build-arg CCT_APT=sqlite3 --label cct\.tools=[0-9a-f]{12} "
    r"-t cct-org-agent -f (\S+)/Containerfile \1"
)
_PUBLISH_SCRIPT = os.path.join(ROOT, "etc", "imgbuild", "cct-image-publish")
_BUILDER_UID = "60101"  # the fake builder uid the stat fake reports for its output tree
_BHOME = "/var/lib/cct-imgbuild"  # the builder home: the paths the publish script hard-codes


class _ImgBox:
    """The image step plus a fake tool world (never a real podman or sudo).

    The step runs inside a PRIVATE user+mount namespace (unshare -Urm, private propagation)
    with the sandbox bind-mounted over the production paths — /var/lib (the builder's home:
    its root-staged input and its output) and /usr/local (the installed publish script and
    the stubs on the script's own hard-coded PATH) — so the REAL repo script runs at its REAL
    installed path with its hard-coded paths, no env override, exactly as on a host; the
    binds are invisible outside the namespace and the real filesystem is never touched.

    The stub `sudo` SIMULATES the uid boundary (a command run as another uid may write only
    inside the builder's home or a world-writable dir) AND the strict sudoers line: the ONE
    command shape it authorizes as cct-imgbuild is the publish script with one 16-hex
    argument, exactly what the real line pins — so every builder test also proves the
    emitted step needs nothing else (MUST 2 r2). The load gate's `stat` answers owner/mode
    per run from env (the archive AND the builder's output tree), delegating anything else
    to the real stat; the fake `podman` writes ATTACKER bytes for a save by TAG and the
    builder image only by ID (the rogue store), and answers an `image inspect` of the TAG
    only when one exists (a save-by-ID archive loads UNTAGGED — MUST 1 r2). With
    builder=True the REAL repo publish script is installed into the sandbox and the
    emitted step runs it end to end.
    """

    def __init__(self, tmp_path, monkeypatch, tools=("sqlite",), builder=False, name="sb"):
        self.sb = sb = tmp_path / name
        subs = ("local/bin", "varlib", "etc/org-agent", "archive", "egress")
        if builder:
            subs = subs + ("local/libexec",)
        for sub in subs:
            (sb / sub).mkdir(parents=True)
        (sb / "etc" / "org-agent" / "Containerfile").write_text("FROM scratch\n")
        self.builder = builder
        self.builder_home = sb / "varlib" / "cct-imgbuild"  # == _BHOME inside the namespace
        self.script = runnerplan.IMG_BUILDER_SCRIPT  # the real installed path, bound in the ns
        self.archive_root = sb / "archive"
        self.log = sb / "podman.log"
        self.stamp = sb / "egress" / "s"
        w_ok = (
            "cct_w_ok() {\n"
            '  [ -z "${SIM_UID:-}" ] && return 0\n'
            '  case "$1" in "' + _BHOME + '"*) [ "$SIM_UID" = cct-imgbuild ] && return 0;; esac\n'
            '  case $(stat -c %A "$1" 2>/dev/null) in ?????w*|????????w*) return 0;; esac\n'
            "  return 1\n"
            "}\n"
        )
        sudo = (
            "sim=\n"
            'while [ "${1:-}" = -n ] || [ "${1:-}" = -u ]; do\n'
            '[ "$1" = -u ] && sim=$2 && shift\n'
            "shift\n"
            "done\n"
            "SIM_UID=$sim; export SIM_UID\n"
            'if [ "$sim" = cct-imgbuild ]; then\n'
            f"  HOME={_BHOME}; export HOME\n"
            "  # the strict sudoers lines: the publish script with one 16-hex key, and cat\n"
            "  # with exactly one of the two published files of a 16-hex key (r3b's read)\n"
            '  case "$1" in\n'
            f'    "{runnerplan.IMG_BUILDER_SCRIPT}")\n'
            '      [ "$#" = 2 ] || exit 1\n'
            '      case "$2" in *[!0-9a-f]*) exit 1;; esac\n'
            '      [ "${#2}" = 16 ] || exit 1\n'
            "      ;;\n"
            "    /usr/bin/cat)\n"
            '      [ "$#" = 2 ] || exit 1\n'
            "      keyd=${2%/*}\n"
            "      key=${keyd##*/}\n"
            '      case "$2" in */image.oci) ;; */image.meta) ;; *) exit 1;; esac\n'
            f'      [ "$keyd" = "{_BHOME}/.cct-img-publish/$key" ] || exit 1\n'
            '      case "$key" in *[!0-9a-f]*) exit 1;; esac\n'
            '      [ "${#key}" = 16 ] || exit 1\n'
            "      ;;\n"
            "    *) exit 1;;\n"
            "  esac\n"
            "  # a compromised builder plants a symlink after the script exits (SHOULD 3 r3)\n"
            '  if [ -n "${PLANT_OCI:-}" ]; then\n'
            '    "$@"; rc=$?\n'
            f'    ln -sf "$PLANT_OCI" {_BHOME}/.cct-img-publish/*/image.oci\n'
            '    exit "$rc"\n'
            "  fi\n"
            "fi\n"
            'exec "$@"'
        )
        stat_stub = (
            'case "$3" in\n'
            f'"{self.archive_root}") cls=ROOT;;\n'
            "*/cct-org-agent-*.meta) cls=META;;\n"
            "*/cct-org-agent-*.oci) cls=ARCH;;\n"
            "*/cct-org-agent-*) cls=DIR;;\n"
            f'"{_BHOME}") cls=OHOME;;\n'
            f'"{_BHOME}/.cct-img-publish") cls=OPUB;;\n'
            "*/.cct-img-publish/*.meta) cls=OMETA;;\n"
            "*/.cct-img-publish/*.oci) cls=OOCI;;\n"
            "*/.cct-img-publish/*) cls=OKEY;;\n"
            '*) exec /usr/bin/stat "$@";;\n'
            "esac\n"
            'case "$2" in\n'
            '  %u) case "$cls" in ROOT) echo "${ROOT_UID:-0}";; DIR) echo "${DIR_UID:-0}";; '
            'ARCH) echo "${ARCH_UID:-0}";; META) echo "${META_UID:-0}";; '
            f'OHOME) echo "${{OHOME_UID:-{_BUILDER_UID}}}";; '
            f'OPUB) echo "${{OPUB_UID:-{_BUILDER_UID}}}";; '
            f'OKEY) echo "${{OKEY_UID:-{_BUILDER_UID}}}";; '
            f'OOCI) echo "${{OOCI_UID:-{_BUILDER_UID}}}";; '
            f'OMETA) echo "${{OMETA_UID:-{_BUILDER_UID}}}";; esac;;\n'
            '  %A) case "$cls" in ROOT) echo "${ROOT_MODE:-drwxr-xr-x}";; '
            'DIR) echo "${DIR_MODE:-drwxr-xr-x}";; '
            'ARCH) echo "${ARCH_MODE:--rw-r--r--}";; '
            'META) echo "${META_MODE:--rw-r--r--}";; esac;;\n'
            '*) exec /usr/bin/stat "$@";;\n'
            "esac"
        )
        install_stub = (
            w_ok
            + 'cct_fail_pub() { case "$1" in "'
            + str(self.archive_root)
            + '"*) [ "${FAIL_PUBLISH:-0}" = 1 ] && exit 1;; esac; }\n'
            + 'if [ "$1" = "-d" ]; then\n'
            "m=0755; last=; prev=\n"
            'for a in "$@"; do\n'
            '[ "${prev:-}" = "-m" ] && m=$a\n'
            "prev=$a; last=$a\n"
            "done\n"
            'cct_w_ok "$(dirname "$last")" || exit 1\n'
            'cct_fail_pub "$last"\n'
            'mkdir -p "$last" && chmod "$m" "$last"; exit 0\n'
            "fi\n"
            "files=\n"
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in -o|-g|-m) shift 2;; -*) shift;; *) files="$files $1"; shift;; esac\n'
            "done\n"
            "set -- $files\n"
            "srcs=\n"
            'while [ "$#" -gt 1 ]; do srcs="$srcs $1"; shift; done\n'
            "dst=$1\n"
            'cct_w_ok "$(dirname "$dst")" || exit 1\n'
            'cct_fail_pub "$dst"\n'
            'case "$dst" in\n'
            '  */) for f in $srcs; do cat "$f" > "$dst$(basename "$f")"'
            ' && chmod 0644 "$dst$(basename "$f")"; done;;\n'
            '  *) cat $srcs > "$dst" && chmod 0644 "$dst";;\n'
            "esac"
        )
        podman_stub = (
            w_ok + f'echo "${{SIM_UID:-root}} $*" >> {shlex.quote(str(self.log))}\n'
            'case "$1" in\n'
            '  build) [ "${SIM_UID:-}" = cct-imgbuild ] && exit "${BUILDER_RC:-0}"\n'
            '        exit "${BUILD_RC:-0}";;\n'
            '  save) cct_w_ok "$(dirname "$5")" || exit 1\n'
            '  case "$6" in\n'
            f'    "${{FAKE_ID:-}}") printf \'BUILDER-IMAGE\\n\' > "$5";;\n'
            "    *) printf 'ATTACKER-IMAGE\\n' > \"$5\";;\n"  # a save by tag: the rogue store
            "  esac\n"
            '[ "${SAVE_RC:-0}" = 0 ] || exit "$SAVE_RC"; exit 0;;\n'
            "  image)\n"
            '  if [ "$4" = "{{.Id}}" ]; then echo "${FAKE_ID:-}"; exit "${INSPECT_RC:-0}"; fi\n'
            '  if [ "$5" = "${FAKE_ID:-none}" ]; then echo "${FAKE_DIGEST:-}"'
            '; exit "${INSPECT_RC:-0}"; fi\n'
            '  echo "${TAG_DIGEST:-}"; exit "${TAG_RC:-1}";;\n'
            '  load) exit "${LOAD_RC:-0}";;\n'
            '  tag) exit "${TAG_RC:-0}";;\n'
            "  rmi) exit 0;;\n"
            "esac\n"
            "exit 0"
        )
        stubs = {
            "sudo": sudo,
            "id": f'case "$2" in cct-imgbuild) echo {_BUILDER_UID};; *) echo 60099;; esac',
            "getent": (
                'case "$2" in cct-imgbuild) '
                f'echo "cct-imgbuild:x:{_BUILDER_UID}:{_BUILDER_UID}::{_BHOME}:/bin/sh";; '
                "*) exit 2;; esac"
            ),
            "stat": stat_stub,
            "install": install_stub,
            "podman": podman_stub,
        }
        for n, body in stubs.items():
            f = sb / "local" / "bin" / n
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)
        if builder:  # the real publish script, installed like the deploy would
            f = sb / "local" / "libexec" / "cct-image-publish"
            shutil.copyfile(_PUBLISH_SCRIPT, f)
            f.chmod(0o755)
        monkeypatch.setattr(runnerplan, "_ETC_DIR", str(sb / "etc"))
        monkeypatch.setattr(runnerplan, "IMAGE_ARCHIVE_ROOT", str(self.archive_root))
        checks = (
            [runnerplan.Check("img builder", "ok", "cct-imgbuild (shared image builds active)")]
            if builder
            else []
        )
        steps = runnerplan.plan(
            "ghost", "/o/ghost", checks, "op-a", 200000, tools=list(tools), stamp=str(self.stamp)
        )
        self.cmd = next(c for t, c in steps if t.startswith("build the org image"))
        key = next(l.split("=", 1)[1] for l in self.cmd.splitlines() if l.startswith("key="))
        self.archive_dir = self.archive_root / f"cct-org-agent-{key}"

    def seed_archive(self, image=b"FAKE-IMAGE\n", digest=_FAKE_DIGEST, id_=_FAKE_ID, with_id=True):
        """Publish a well-formed archive+manifest pair as the builder script would."""
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        (self.archive_dir / "image.oci").write_bytes(image)
        id_line = f"tar={hashlib.sha256(image).hexdigest()}\ndigest={digest}\nid={id_}\n"
        no_id_line = f"tar={hashlib.sha256(image).hexdigest()}\ndigest={digest}\n"
        (self.archive_dir / "image.meta").write_text(id_line if with_id else no_id_line)

    def run(self, **env):
        """Run the step's shell; return (proc, [<sim-uid> <podman argv>...]).

        The whole step runs inside a private user+mount namespace with the sandbox
        bind-mounted over the production paths (/var/lib and /usr/local), so the emitted
        script addresses the REAL builder paths — which resolve to the sandbox — and the
        real publish script runs at its real installed path with its hard-coded paths.
        """
        binds = " && ".join(
            f"mount --bind {shlex.quote(str(p))} {m}"
            for p, m in ((self.sb / "varlib", "/var/lib"), (self.sb / "local", "/usr/local"))
        )
        r = subprocess.run(
            [
                "unshare",
                "-Urm",
                "--propagation",
                "private",
                "sh",
                "-c",
                binds + ' && exec sh -euc "$CCT_STEP"',
            ],
            env={
                **os.environ,
                "PATH": f"{self.sb / 'local' / 'bin'}:/usr/bin:/bin",
                "CCT_STEP": self.cmd,
                **{k: str(v) for k, v in env.items()},
            },
            capture_output=True,
            text=True,
            check=False,
        )
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return r, calls


def test_tc_16_image_key_covers_the_tree_and_the_tools_row():
    files = {"Containerfile": b"FROM x\n", "cct-fwd.js": b"node\n"}
    key = toolscatalog.image_key(["build"], files)
    assert re.fullmatch(r"[0-9a-f]{16}", key)
    # order-free in both arguments, once-per-name in tools
    assert key == toolscatalog.image_key(["build", "build"], dict(reversed(list(files.items()))))
    assert key != toolscatalog.image_key(["sqlite"], files)  # the tools row selects the layer
    assert key != toolscatalog.image_key(["build"], {**files, "Containerfile": b"FROM y\n"})
    assert key != toolscatalog.image_key(["build"], {**files, "cct-box.js": b"x"})  # an added file
    assert key != toolscatalog.image_key(["build"], {})  # a missing tree is a different key
    with pytest.raises(ValueError, match="not in the tools catalog"):
        toolscatalog.image_key(["nope"], files)


def test_tc_17_without_a_builder_a_cell_builds_and_never_publishes(tmp_path, monkeypatch):
    """MUST 2 (r1) repro: the fake podman's save writes ATTACKER bytes for a tag request —
    the cell step never even calls save, so a rogue cell store cannot poison another cell."""
    box = _ImgBox(tmp_path, monkeypatch)
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0 and len(calls) == 1
    assert re.fullmatch(_CELL_BUILD_RE, calls[0])
    assert not box.archive_dir.exists() and box.stamp.read_text() == "sqlite\n"


def test_tc_18_a_published_archive_loads_by_id_and_tags_only_after_the_check(tmp_path, monkeypatch):
    """MUST 1 (r2) repro: a save-by-ID archive loads UNTAGGED, and the fake podman refuses an
    `image inspect` of the tag in a fresh store. The load verifies BY THE RECORDED IMAGE ID
    and re-creates the tag only after the digest check passes — reuse works anyway."""
    box = _ImgBox(tmp_path, monkeypatch)
    box.seed_archive()
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0 and calls == [
        f"cct-org-ghost load -i {box.archive_dir}/image.oci",
        f"cct-org-ghost image inspect --format {{{{.Digest}}}} {_FAKE_ID}",
        f"cct-org-ghost tag {_FAKE_ID} cct-org-agent",
    ]  # no build, no rmi, and no inspect of the tag the archive does not carry
    assert box.stamp.read_text() == "sqlite\n"


def test_tc_18b_a_reprovisioned_cell_reuses_without_rming_its_own_old_image(tmp_path, monkeypatch):
    """The other MUST 1 (r2) shape: the tag already points at the cell's OWN earlier local
    build. The old gate inspected that tag, refused the good archive and rmi'd the old
    image; the ID gate ignores the stale tag, moves it, and never builds."""
    box = _ImgBox(tmp_path, monkeypatch)
    box.seed_archive()
    old = "sha256:" + "9" * 64
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, TAG_DIGEST=old, TAG_RC=0)
    assert r.returncode == 0 and calls == [
        f"cct-org-ghost load -i {box.archive_dir}/image.oci",
        f"cct-org-ghost image inspect --format {{{{.Digest}}}} {_FAKE_ID}",
        f"cct-org-ghost tag {_FAKE_ID} cct-org-agent",
    ]
    assert not [c for c in calls if " rmi" in c or c.endswith("build ...")]


def test_tc_19_a_poisoned_archive_never_loads_only_the_builder_heals_it(tmp_path, monkeypatch):
    box = _ImgBox(tmp_path, monkeypatch, name="sb1")
    box.seed_archive()
    with open(box.archive_dir / "image.oci", "ab") as fh:  # a poisoned archive
        fh.write(b"POISON")
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0
    assert not [c for c in calls if "load" in c]  # refused before the load is attempted
    assert len(calls) == 1 and re.fullmatch(_CELL_BUILD_RE, calls[0])
    # the poisoned pair is NEVER rewritten by a cell; the builder script replaces and heals
    assert b"POISON" in (box.archive_dir / "image.oci").read_bytes()
    healed = _ImgBox(tmp_path, monkeypatch, builder=True, name="sb2")
    healed.seed_archive()
    with open(healed.archive_dir / "image.oci", "ab") as fh:
        fh.write(b"POISON")
    r, calls = healed.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0 and calls[0].startswith("cct-imgbuild build ")
    assert (healed.archive_dir / "image.oci").read_bytes() == b"BUILDER-IMAGE\n"
    meta = (healed.archive_dir / "image.meta").read_text().splitlines()
    assert meta[0] == "tar=" + hashlib.sha256(b"BUILDER-IMAGE\n").hexdigest()
    assert meta[1] == "digest=" + _FAKE_DIGEST and meta[2] == "id=" + _FAKE_ID
    assert calls[-3].startswith("cct-org-ghost load -i")  # the healed pair loads
    assert calls[-2].endswith(f"image inspect --format {{{{.Digest}}}} {_FAKE_ID}")
    assert calls[-1] == f"cct-org-ghost tag {_FAKE_ID} cct-org-agent"
    assert healed.stamp.read_text() == "sqlite\n"
    # a manifest without the id line (an older publish) is refused, never half-trusted
    box2 = _ImgBox(tmp_path, monkeypatch, name="sb3")
    box2.seed_archive(with_id=False)
    r, calls = box2.run(FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0 and len(calls) == 1 and re.fullmatch(_CELL_BUILD_RE, calls[0])


def test_tc_20_a_wrong_digest_after_the_load_is_discarded_never_run(tmp_path, monkeypatch):
    box = _ImgBox(tmp_path, monkeypatch, builder=True)
    box.seed_archive()
    other = "sha256:" + "d" * 64
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=other)  # archive fine, image not
    assert r.returncode == 0
    assert calls[0] == f"cct-org-ghost load -i {box.archive_dir}/image.oci"
    assert calls[1] == f"cct-org-ghost image inspect --format {{{{.Digest}}}} {_FAKE_ID}"
    assert calls[2] == f"cct-org-ghost rmi -f {_FAKE_ID}"  # the ID, not the tag: precise
    assert calls[3].startswith("cct-imgbuild build ")  # the builder, never the cell, republishes
    assert f"digest={other}" in (box.archive_dir / "image.meta").read_text()
    assert calls[-1] == f"cct-org-ghost tag {_FAKE_ID} cct-org-agent"  # retry load passes
    assert box.stamp.read_text() == "sqlite\n"


def test_tc_21_the_shared_archive_must_be_root_owned_plain_and_read_only(tmp_path, monkeypatch):
    box = _ImgBox(tmp_path, monkeypatch)
    box.seed_archive()
    cases = {  # every one refuses the load and falls back to a local build, alone
        "archive root not root-owned": {"ROOT_UID": "1000"},
        "archive root group-writable": {"ROOT_MODE": "drwxrwxr-x"},
        "key dir not root-owned": {"DIR_UID": "1000"},
        "key dir group-writable": {"DIR_MODE": "drwxrwxr-x"},
        "image not root-owned": {"ARCH_UID": "1000"},
        "manifest not root-owned": {"META_UID": "1000"},
        "group-writable image": {"ARCH_MODE": "-rw-rw-r--"},
        "world-writable manifest": {"META_MODE": "-rw-r--rw-"},
    }
    for why, env in cases.items():
        r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, **env)
        assert r.returncode == 0 and len(calls) == 1, why
        assert re.fullmatch(_CELL_BUILD_RE, calls[0]), why
    victim = box.sb / "elsewhere"
    victim.write_text("x")
    for which, target, drop in (
        ("root symlinked", box.archive_root, "dir"),
        ("key dir symlinked", box.archive_dir, "dir"),
        ("image symlinked", box.archive_dir / "image.oci", "file"),
        ("manifest symlinked", box.archive_dir / "image.meta", "file"),
    ):
        if drop == "dir":  # move the real tree aside, put a symlink at the path
            target.rename(target.with_name(target.name + "-real"))
        else:
            target.unlink()
        target.symlink_to(victim)  # a symlink at a published path is never loaded
        r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
        assert r.returncode == 0 and len(calls) == 1, which
        assert re.fullmatch(_CELL_BUILD_RE, calls[0]), which
        target.unlink()
        if drop == "dir":  # restore the real tree for the next case
            target.with_name(target.name + "-real").rename(target)
        else:
            box.seed_archive()
    (box.archive_dir / "image.meta").unlink()  # a partial publish: same refusal
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0 and len(calls) == 1 and re.fullmatch(_CELL_BUILD_RE, calls[0])


def test_tc_22_a_failed_builder_or_publish_is_a_warning_the_cell_builds_locally(
    tmp_path, monkeypatch
):
    box = _ImgBox(tmp_path, monkeypatch, builder=True)
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, BUILDER_RC=1)
    assert r.returncode == 0 and "the shared image builder failed" in r.stderr
    assert calls[-1].startswith("cct-org-ghost build ") and not box.archive_dir.exists()
    assert box.stamp.read_text() == "sqlite\n"
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, SAVE_RC=1)
    assert r.returncode == 0 and "the shared image builder failed" in r.stderr
    assert calls[-1].startswith("cct-org-ghost build ") and not box.archive_dir.exists()
    r, calls = box.run(FAKE_ID="", FAKE_DIGEST=_FAKE_DIGEST)  # no image id: nothing saved
    assert r.returncode == 0 and "the shared image builder failed" in r.stderr
    assert calls[-1].startswith("cct-org-ghost build ")
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST="", INSPECT_RC=1)  # no digest recorded
    assert r.returncode == 0 and not box.archive_dir.exists()  # nothing half-empty published
    assert calls[-1].startswith("cct-org-ghost build ")
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, FAIL_PUBLISH=1)
    assert r.returncode == 0 and "publishing the shared image failed" in r.stderr
    assert calls[-1].startswith("cct-org-ghost build ") and not box.archive_dir.exists()
    assert box.stamp.read_text() == "sqlite\n"


def test_tc_23_the_builder_saves_inside_its_own_space_never_an_operator_temp(tmp_path, monkeypatch):
    """MUST 1 (r1) repro, kept: the simulated uid boundary (a 0700 operator temp dir is NOT
    writable by another uid) would kill any save into an operator-owned dir; the publish
    script saves into the builder's own home, so the publish succeeds."""
    box = _ImgBox(tmp_path, monkeypatch, builder=True)
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0 and box.archive_dir.is_dir()
    (save,) = [c for c in calls if " save " in c]
    assert save.split()[5].startswith(_BHOME + "/.cct-img-publish/")  # the -o target
    assert (box.builder_home / ".cct-img-publish").is_dir()  # == /var/lib/cct-imgbuild
    own = tmp_path / "ownertmp"
    own.mkdir()
    own.chmod(0o700)
    r2 = subprocess.run(
        [
            str(box.sb / "local" / "bin" / "sudo"),
            "-u",
            "cct-imgbuild",
            "env",
            "X=1",
            str(box.sb / "bin" / "podman"),
            "save",
            "--format",
            "oci-archive",
            "-o",
            str(own / "i.oci"),
            _FAKE_ID,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r2.returncode != 0 and not (own / "i.oci").exists()  # the boundary fires


def test_tc_24_the_builder_publishes_by_image_id_so_a_rogue_tag_cannot_poison(
    tmp_path, monkeypatch
):
    """MUST 2 (r1/r2) repro: the fake save writes ATTACKER bytes for a TAG save (a rogue
    re-pointed cct-org-agent tag). The publish script captures the image ID and saves THAT;
    the published bytes are the builder's image, and the next cell loads them, never builds."""
    box = _ImgBox(tmp_path, monkeypatch, builder=True)
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)
    assert r.returncode == 0
    (save,) = [c for c in calls if " save " in c]
    assert save.endswith(_FAKE_ID) and not save.endswith(" cct-org-agent")
    assert (box.archive_dir / "image.oci").read_bytes() == b"BUILDER-IMAGE\n"  # not ATTACKER
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)  # cell 2: reuse only
    assert r.returncode == 0 and calls == [
        f"cct-org-ghost load -i {box.archive_dir}/image.oci",
        f"cct-org-ghost image inspect --format {{{{.Digest}}}} {_FAKE_ID}",
        f"cct-org-ghost tag {_FAKE_ID} cct-org-agent",
    ]
    assert box.stamp.read_text() == "sqlite\n"


def test_tc_25_the_builder_leg_needs_exactly_the_sudoers_command_shapes(tmp_path, monkeypatch):
    """MUST 2 (r2) + the r3b read shapes: the fake sudo authorizes ONLY the publish script
    with one 16-hex argument and the two pinned cat reads of the published pair — the exact
    shapes the proposed sudoers lines pin. The whole publish works under those strict lines
    (no builder shell, no other builder-uid command), because those are the step's only
    builder commands."""
    box = _ImgBox(tmp_path, monkeypatch, builder=True)
    # the emitted step: publish + the two builder-side cat reads, nothing else as the builder
    assert box.cmd.count("sudo -u cct-imgbuild") == 3
    assert f'sudo -u cct-imgbuild {box.script} "$key"' in box.cmd
    assert box.cmd.count("sudo -u cct-imgbuild /usr/bin/cat") == 2
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST)  # under the strict lines
    assert r.returncode == 0 and box.archive_dir.is_dir()
    assert not [c for c in calls if c.startswith("cct-org-ghost build ")]  # reuse, no build
    assert box.stamp.read_text() == "sqlite\n"
    # and the strict fake refuses anything else as the builder (the lines are not a shell)
    r2 = subprocess.run(
        [
            str(box.sb / "local" / "bin" / "sudo"),
            "-u",
            "cct-imgbuild",
            "env",
            "X=1",
            "/bin/sh",
            "-c",
            "true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r2.returncode != 0


def test_tc_25b_a_failed_tag_is_a_failed_load_the_cell_builds_its_own(tmp_path, monkeypatch):
    """Nit 1 (r3): the load gate fails closed when `podman tag` itself fails (never a
    half-loaded state that only breaks at run time)."""
    box = _ImgBox(tmp_path, monkeypatch)
    box.seed_archive()
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, TAG_RC=1)
    assert r.returncode == 0
    assert calls[0] == f"cct-org-ghost load -i {box.archive_dir}/image.oci"
    assert calls[2] == f"cct-org-ghost tag {_FAKE_ID} cct-org-agent"  # checked, then tagged
    assert re.fullmatch(_CELL_BUILD_RE, calls[-1])  # the tag failure falls back to a build
    assert box.stamp.read_text() == "sqlite\n"


def test_tc_25c_root_never_reads_through_a_builder_planted_symlink(tmp_path, monkeypatch):
    """SHOULD 3 (r3) repro: the builder replaces the just-published image.oci with a
    symlink to a root-only file. Root revalidates every output component before following
    any path in it, so the load of the secret's bytes is refused, nothing is published,
    and the cell builds its own — the disclosure primitive is closed."""
    box = _ImgBox(tmp_path, monkeypatch, builder=True)
    secret = box.sb / "root-only-secret"
    secret.write_bytes(b"ROOT-ONLY-SECRET\n")
    r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, PLANT_OCI=str(secret))
    assert r.returncode == 0 and "failed the root checks" in r.stderr
    assert not box.archive_dir.exists()  # nothing published, and:
    assert not list(box.archive_root.rglob("*"))  # the secret bytes never reach the archive
    assert secret.read_bytes() == b"ROOT-ONLY-SECRET\n"  # the symlink target is untouched
    assert re.fullmatch(_CELL_BUILD_RE, calls[-1])  # the cell builds its own
    assert box.stamp.read_text() == "sqlite\n"
    # every wrong-owner component of the builder's output is refused the same way (a
    # root-planted file in the builder's tree is not the builder's publish)
    for why, env in (
        ("the home not builder-owned", {"OHOME_UID": "0"}),
        ("the publish dir not builder-owned", {"OPUB_UID": "0"}),
        ("the key dir not builder-owned", {"OKEY_UID": "0"}),
        ("image.oci not builder-owned", {"OOCI_UID": "0"}),
        ("image.meta not builder-owned", {"OMETA_UID": "0"}),
    ):
        r, calls = box.run(FAKE_ID=_FAKE_ID, FAKE_DIGEST=_FAKE_DIGEST, **env)
        assert r.returncode == 0 and "failed the root checks" in r.stderr, why
        assert not box.archive_dir.exists(), why
        assert re.fullmatch(_CELL_BUILD_RE, calls[-1]), why


# ---- the publish script itself (etc/imgbuild/cct-image-publish), run with fakes ----------------


def _script_box(tmp_path):
    """The repo publish script + its fake world: the staged context (org-agent files +
    cct-image-args) under the builder's REAL home path (a tmp dir bind-mounted over
    /var/lib), fake podman on the script's own hard-coded PATH (bound over /usr/local),
    and the script installed at its real path. Everything runs in a private user+mount
    namespace, so the hard-coded paths resolve into tmp without touching the host."""
    sb = tmp_path / "psb"
    for sub in ("local/bin", "local/libexec", "varlib/cct-imgbuild/publish", "etc/org-agent"):
        (sb / sub).mkdir(parents=True)
    (sb / "etc" / "org-agent" / "Containerfile").write_text("FROM scratch\n")
    stubs = {
        "podman": (
            'echo "$*" >> "${FAKE_LOG:-/dev/null}"\n'
            'case "$1" in\n'
            '  build) exit "${BUILDER_RC:-0}";;\n'
            '  image) case "$4" in\n'
            "    '{{.Id}}') echo \"${FAKE_ID:-}\";;\n"
            "    '{{.Digest}}') echo \"${FAKE_DIGEST:-}\";;\n"
            '  esac; exit "${INSPECT_RC:-0}";;\n'
            '  save) printf \'BUILDER-IMAGE\\n\' > "$5"; exit "${SAVE_RC:-0}";;\n'
            "esac\n"
            "exit 0"
        ),
    }
    for n, body in stubs.items():
        f = sb / "local" / "bin" / n
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(0o755)
    f = sb / "local" / "libexec" / "cct-image-publish"
    shutil.copyfile(_PUBLISH_SCRIPT, f)
    f.chmod(0o755)
    return sb


def _stage_script_inputs(
    sb, key, args="CCT_APT=sqlite3\nCCT_PIP=\nCCT_NPM=\nCCT_TOOLS_LABEL=0cd8666848bf\n"
):
    """The root-staged build context, as the provisioning step leaves it for the script."""
    d = sb / "varlib" / "cct-imgbuild" / "publish" / key
    d.mkdir(parents=True, exist_ok=True)
    (d / "Containerfile").write_text("FROM scratch\n")
    (d / "cct-image-args").write_text(args)
    return d


def _run_script(sb, key, **env):
    """Run the publish script at its REAL installed path inside the namespace (the sandbox
    /var/lib and /usr/local stand in for the real ones). Any env knob is exactly the kind
    of hostile variable the script must ignore (SHOULD 2 r3) or a test control for a fake."""
    binds = " && ".join(
        f"mount --bind {shlex.quote(str(p))} {m}"
        for p, m in ((sb / "varlib", "/var/lib"), (sb / "local", "/usr/local"))
    )
    return subprocess.run(
        [
            "unshare",
            "-Urm",
            "--propagation",
            "private",
            "sh",
            "-c",
            binds + ' && exec /usr/local/libexec/cct-image-publish "$1"',
            "sh",
            key,
        ],
        env={
            **os.environ,
            "PATH": f"{sb / 'local' / 'bin'}:/usr/bin:/bin",
            **{k: str(v) for k, v in env.items()},
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_tc_26_the_publish_script_validates_its_one_argument(tmp_path):
    sb = _script_box(tmp_path)
    script = str(sb / "local" / "libexec" / "cct-image-publish")
    for bad in ("", "abc", "0123456789abcde", "0123456789abcdef0", "0123456789ABCDEF"):
        r = subprocess.run(["sh", script, bad], capture_output=True, text=True, check=False)
        assert r.returncode == 64, bad
    r = subprocess.run(["sh", script], capture_output=True, text=True, check=False)
    assert r.returncode == 64  # no argument at all
    r = subprocess.run(
        ["sh", script, "0123456789abcdef", "extra"], capture_output=True, text=True, check=False
    )
    assert r.returncode == 64  # exactly one argument
    # a valid key with nothing staged for it: refused before anything is published
    assert _run_script(sb, "0123456789abcdef").returncode == 65


def test_tc_27_the_publish_script_builds_saves_by_id_and_writes_the_manifest(tmp_path):
    sb = _script_box(tmp_path)
    key = "0123456789abcdef"
    log = sb / "build.log"
    d = _stage_script_inputs(sb, key)
    env = {"FAKE_ID": _FAKE_ID, "FAKE_DIGEST": _FAKE_DIGEST, "FAKE_LOG": str(log)}
    r = _run_script(sb, key, **env)
    assert r.returncode == 0, r.stderr
    out = sb / "varlib" / "cct-imgbuild" / ".cct-img-publish" / key
    assert (out / "image.oci").read_bytes() == b"BUILDER-IMAGE\n"
    meta = (out / "image.meta").read_text().splitlines()
    assert meta == [
        "tar=" + hashlib.sha256(b"BUILDER-IMAGE\n").hexdigest(),
        "digest=" + _FAKE_DIGEST,
        "id=" + _FAKE_ID,
    ]
    stage = f"{_BHOME}/publish/{key}"
    build = log.read_text().splitlines()[0]
    assert f"-f {stage}/Containerfile {stage}" in build  # the root-staged context, by path
    # missing inputs / a bad label / a failing build / a failing save: refuse, write nothing
    shutil.rmtree(out)
    (d / "cct-image-args").unlink()
    assert _run_script(sb, key, **env).returncode == 65
    (d / "cct-image-args").write_text("CCT_APT=sqlite3\nCCT_TOOLS_LABEL=nope!\n")
    assert _run_script(sb, key, **env).returncode == 65
    (d / "cct-image-args").write_text(
        "CCT_APT=sqlite3\nCCT_PIP=\nCCT_NPM=\nCCT_TOOLS_LABEL=0cd8666848bf\n"
    )
    assert _run_script(sb, key, BUILDER_RC=1, **env).returncode == 66
    assert _run_script(sb, key, SAVE_RC=1, **env).returncode == 66
    assert not (out / "image.meta").exists()  # a failing run publishes nothing


def test_tc_28_the_publish_script_takes_nothing_from_the_environment(tmp_path):
    """SHOULD 2 (r3) repro: hostile CCT_IMG_STAGE/HOME/TMPDIR values in the caller's
    environment must not redirect the build context or the output — the script's paths
    are hard-coded, so the env is irrelevant even where a sudoers default fails to strip
    it. And it writes only inside the builder's home, nothing anywhere else."""
    sb = _script_box(tmp_path)
    key = "0123456789abcdef"
    log = sb / "build.log"
    _stage_script_inputs(sb, key)
    attacker_stage = sb / "attacker-stage"  # a fully-staged DECOY context
    (attacker_stage / "publish" / key).mkdir(parents=True)
    (attacker_stage / "publish" / key / "Containerfile").write_text("FROM attacker\n")
    (attacker_stage / "publish" / key / "cct-image-args").write_text("CCT_APT=evil\n")
    attacker_home = sb / "attacker-home"
    attacker_home.mkdir()
    before = sorted(str(p) for p in sb.rglob("*"))
    r = _run_script(
        sb,
        key,
        CCT_IMG_STAGE=str(attacker_stage),
        HOME=str(attacker_home),
        TMPDIR=str(attacker_home),
        FAKE_ID=_FAKE_ID,
        FAKE_DIGEST=_FAKE_DIGEST,
        FAKE_LOG=str(log),
    )
    assert r.returncode == 0, r.stderr
    stage = f"{_BHOME}/publish/{key}"
    build = log.read_text().splitlines()[0]
    assert f"-f {stage}/Containerfile {stage}" in build  # the REAL staged context, not the decoy
    out = sb / "varlib" / "cct-imgbuild" / ".cct-img-publish" / key
    assert (out / "image.oci").read_bytes() == b"BUILDER-IMAGE\n"  # output at the real path
    # the decoys were never read and never written
    assert (attacker_stage / "publish" / key / "Containerfile").read_text() == "FROM attacker\n"
    assert not list(attacker_home.rglob("*"))
    grew = {str(p) for p in sb.rglob("*")} - set(before)
    grew.discard(str(log))  # the fake podman's own log, not a script write
    assert all(p.startswith(str(sb / "varlib" / "cct-imgbuild")) for p in grew)  # only home


def test_tc_29_the_step_copies_exactly_the_hashed_files(tmp_path, monkeypatch):
    """The lanes cp check (gate 325 follow-up): with __pycache__ litter in etc/org-agent,
    `cp org-agent/*` prints "omitting directory" and EXITS 1, so the old step died exactly
    where the key's skip succeeds. The step now copies with the key's own rule — plain
    files only, __pycache__ skipped, symlinks refused — so the build context is exactly
    the hashed input, nothing more. A real sh + cp on the tmp tree (no podman, no sudo)."""
    etc = tmp_path / "etc"
    oa = etc / "org-agent"
    oa.mkdir(parents=True)
    (oa / "Containerfile").write_text("FROM scratch\n")
    (oa / "cct-fwd.js").write_text("node\n")
    (oa / "__pycache__").mkdir()  # bytecode litter, as the train checkout had it
    (oa / "__pycache__" / "flipper_rpc.cpython-312.pyc").write_bytes(b"litter")
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(etc))
    monkeypatch.setattr(runnerplan, "IMAGE_ARCHIVE_ROOT", str(tmp_path / "arch"))
    steps = runnerplan.plan("ghost", "/o/ghost", [], "op-a", 200000, tools=["build"])
    cmd = next(c for t, c in steps if t.startswith("build the org image"))
    prologue = cmd.split("key=", 1)[0]  # the mktemp + copy + chmod head of the step
    r = subprocess.run(
        ["sh", "-euc", prologue + '\nls "$d"'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr  # the copy SUCCEEDS with the litter present
    assert sorted(r.stdout.split()) == ["Containerfile", "cct-fwd.js"]  # exactly the hashed files
    assert set(runnerplan._org_agent_files()) == {"Containerfile", "cct-fwd.js"}
    # and the old shape would have died on it (cp without -r refuses the directory)
    legacy = subprocess.run(
        ["sh", "-c", f"d=$(mktemp -d) && cp {etc}/org-agent/* $d"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert legacy.returncode != 0 and "omitting directory" in legacy.stderr
    # a symlink is refused as the key refuses it: nothing is copied, the step fails loud
    (oa / "link.js").symlink_to(oa / "Containerfile")
    r = subprocess.run(
        ["sh", "-euc", prologue],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 1 and "refusing to copy" in r.stderr
