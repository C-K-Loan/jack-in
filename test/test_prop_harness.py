"""The property-test harness itself: the gate profile is deterministic, the atoms are sound."""

import proptest_gens as g
from hypothesis import given, settings


def test_the_gate_profile_is_derandomized_and_writes_nothing():
    prof = settings.get_profile("gate")
    assert prof.derandomize is True and prof.database is None and prof.deadline is None
    assert prof.max_examples == 25
    assert settings.get_profile("deep").max_examples >= 3000


@given(g.chunked(g.PROTOCOL | g.HUMAN))
def test_chunked_streams_split_back_to_themselves(sample):
    data, cuts = sample
    assert b"".join(g.split(data, cuts)) == data
    assert all(chunk for chunk in g.split(data, cuts))
