"""No dash test may read (or write) the real home folder. `run_sharded.py` (and so `run_all.sh`) starts every test file as
`python tests/_homeaudit.py tests/test_x.py`: an audit hook logs every open / listdir / scandir / sqlite3.connect that lands under the real
home, links resolved, and the runner fails the file on any hit. Seen: this Python process, its threads included. NOT seen: child processes
(servers a test starts, the browser) and `stat` / `exists`."""
import os
import pwd
import runpy
import site
import sys

EVENTS = ("open", "os.listdir", "os.scandir", "sqlite3.connect")
REPORT_ENV = "CCT_DASH_AUDIT_REPORT"
# (test file) -> {path under the home: why}. A known read that has not been removed yet. The runner FAILS the file when a listed read no
# longer happens, so this list only shrinks. Do not add to it for a new test: redirect the path (tests/_bootstrap.py) instead.
KNOWN_HOME_READS: dict[str, dict[str, str]] = {}


# the account's home and $HOME as they were before tests/_bootstrap.py moved HOME (a gate may point HOME elsewhere; the account's own folder
# is off limits either way)
HOMES = sorted({os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir), os.path.realpath(os.path.expanduser("~"))})


def homes() -> list[str]:
    return HOMES


def allowed() -> dict[str, str]:
    """What a test may read under the home, and why."""
    here = os.path.dirname(os.path.realpath(__file__))
    found = {
        os.path.dirname(os.path.dirname(here)): "the checkout under test (code, plugins, fixtures)",
        sys.prefix: "the Python environment running the test",
        sys.base_prefix: "its base interpreter",
        site.getusersitepackages(): "user-installed packages",
    }
    for base in homes():
        found[os.path.join(base, ".cache", "ms-playwright")] = "the browser builds Playwright starts"
    return {os.path.realpath(k): v for k, v in found.items()}


def under(path: str, base: str) -> bool:
    return path == base or path.startswith(base + os.sep)


class Audit:
    """`hook` is an audit hook; every hit goes to `seen` (resolved path) and, with a descriptor, to the report right away."""

    def __init__(self, roots: list[str], ok: dict[str, str], fd: int = -1) -> None:
        self.roots, self.ok, self.fd = [os.path.realpath(r) for r in roots], list(ok), fd
        self.seen: set[str] = set()

    def hook(self, event: str, args: tuple) -> None:
        if event not in EVENTS or not isinstance(args[0], (str, bytes, os.PathLike)):
            return  # an already open descriptor, or listdir() of the working folder
        path = os.fsdecode(args[0])
        if event == "sqlite3.connect":
            if path == ":memory:":
                return
            if path.startswith("file:"):
                path = path[5:].split("?")[0]
        path = os.path.realpath(path)
        if path in self.seen or not any(under(path, r) for r in self.roots) or any(under(path, a) for a in self.ok):
            return
        self.seen.add(path)
        if self.fd >= 0:  # opened before the hook was added: writing raises no event, and os._exit cannot lose it
            os.write(self.fd, (path + "\n").encode(errors="replace"))


def judge(test: str, hits: list[str], roots: list[str]) -> list[str]:
    """The reasons to fail `test`: a read that is not on its known list, or a listed one that is gone."""
    known = {os.path.join(os.path.realpath(r), rel): rel for r in roots for rel in KNOWN_HOME_READS.get(test, {})}
    new = sorted(set(hits) - set(known))
    gone = sorted(set(KNOWN_HOME_READS.get(test, {})) - {known[h] for h in hits if h in known})
    why = []
    if new:
        why.append(f"read the real home ({len(new)} paths; redirect them, tests/_bootstrap.py): {' '.join(new[:10])}")
    if gone:
        why.append(f"KNOWN_HOME_READS in tests/_homeaudit.py lists reads that are gone, remove them: {' '.join(gone)}")
    return why


def main() -> None:
    report = os.environ.get(REPORT_ENV, "")
    fd = os.open(report, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600) if report else -1
    audit = Audit(homes(), allowed(), fd)
    sys.addaudithook(audit.hook)
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    main()
