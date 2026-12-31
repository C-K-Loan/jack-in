"""Shared by every browser test's 'no page errors' check."""
import _nobrowser  # noqa: F401  (browsers run on host-b only: refuses playwright on this host)


def page_errors(errs):
    """The page errors that count. WebKit reports a fetch that the page's own navigation/close aborted (an in-flight poll such as /api/dock) as a pageerror ending
    'due to access control checks': that is the test tearing the page down, not a page bug. Everything else still counts."""
    return [e for e in errs if "due to access control checks" not in str(e)]
