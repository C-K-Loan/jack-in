"""#23 leftover: a non-UTF-8 send body."""

import pytest

pytestmark = pytest.mark.integration


def test_rel23_s1_non_utf8_argv_body_is_a_usage_refusal(iso):
    """A non-UTF-8 byte in a positional body (surrogateescape'd argv) raised UnicodeEncodeError out
    of main() at load-buffer. Revert the gate -> traceback / rc != 1 -> RED."""
    from cct import messaging
    from cct.errors import EXIT_USAGE, CctError

    with pytest.raises(CctError) as ei:
        messaging.refuse_control_chars("caf\udce9 body")
    assert ei.value.exit_code == EXIT_USAGE and "UTF-8" in str(ei.value)
    messaging.refuse_control_chars("café 日本 ok")  # real non-ASCII text still passes
