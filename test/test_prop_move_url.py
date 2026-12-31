"""Property tests: `cct move` never prints a secret of a git URL and never clones with one (N1).

The userinfo holds raw `@` and `:`, and ends at the last `@` before the first `/`. Secret pieces are
upper case and everything else is lower case, so a leaked piece cannot hide in the host or the path.
"""

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
from hypothesis import example, given
from hypothesis import strategies as st

from cct import move as M

PIECE = st.text("ABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=1, max_size=6)
SCHEMES = st.sampled_from(["ssh://", "http://", "https://", "git+ssh://", ""])


@st.composite
def secret_userinfo(draw):
    """Pieces joined by `@` / `:`, with at least one `:` (a password is present)."""
    pieces = draw(st.lists(PIECE, min_size=2, max_size=5))
    seps = draw(st.lists(st.sampled_from("@:"), min_size=len(pieces) - 1, max_size=len(pieces) - 1))
    seps[draw(st.integers(0, len(seps) - 1))] = ":"
    return pieces, pieces[0] + "".join(s + p for s, p in zip(seps, pieces[1:]))


@given(SCHEMES, secret_userinfo())
@example("ssh://", (["U", "V", "PW"], "U@V:PW"))
@example("https://", (["U", "P", "SS"], "U:P@SS"))
@example("", (["U", "PW"], "U:PW"))
def test_secret_userinfo_is_flagged_and_never_printed(scheme, userinfo):
    pieces, info = userinfo
    host = "host.example:o/r" if not scheme else "host.example/o/r@v"
    url = f"{scheme}{info}@{host}"
    assert M._url_has_credential(url)
    shown = M._redact_url(url)
    assert shown == f"{scheme}***@{host}"
    assert not any(p in shown for p in pieces)


@given(SCHEMES, st.sampled_from(["", "git@", "a@b@"]))
def test_login_name_alone(scheme, login):
    """Without a `:` only http(s) userinfo is a secret; a URL without userinfo never changes."""
    url = f"{scheme}{login}host.example/o/r@v"
    assert M._url_has_credential(url) == bool(login and scheme.startswith("http"))
    assert M._redact_url(url) == (f"{scheme}***@host.example/o/r@v" if login and scheme else url)
