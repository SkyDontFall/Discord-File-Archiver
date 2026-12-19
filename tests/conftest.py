from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_disbott_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests from reading/writing the real per-user data dir (config, auth, tokens)."""
    monkeypatch.setenv("DISBOTT_HOME", str(tmp_path))
