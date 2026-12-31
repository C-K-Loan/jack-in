"""formal/: the proof models' 1 s smoke (21 checks); the deep run is `make deep` (weekly)."""

import formal.__main__ as formal_main


def test_formal_smoke_all_models_hold_or_fail_as_documented(capsys):
    assert formal_main.main(["--smoke", "-q"]) == 0
    assert "21/21 ok" in capsys.readouterr().out
