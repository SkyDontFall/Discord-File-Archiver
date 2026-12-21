"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from disbott import vault

# A Discord user ID used as the trusted uploader in tests.
TRUSTED_ID = "555000000000000001"


@pytest.fixture(autouse=True)
def _locked_vault():
    """The vault key is process-global (set by setup_password / open_vault).

    Lock it around every test so one test's unlocked vault cannot leak into
    another and hide a missing unlock step.
    """
    vault.lock()
    yield
    vault.lock()


@pytest.fixture(autouse=True)
def _no_application_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never ask the real Discord API who owns the bot (trusted-uploader fallback).

    Tests that need the fallback patch ``disbott.trust._fetch_application`` themselves.
    """

    def _offline(_token: str):  # type: ignore[no-untyped-def]
        raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("disbott.trust._fetch_application", _offline)


@pytest.fixture(autouse=True)
def _isolated_disbott_home(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep tests from reading/writing the real per-user data dir (config, auth, tokens)."""
    monkeypatch.setenv("DISBOTT_HOME", str(tmp_path))
    # resolve_app_home() MOVES legacy state out of the working directory. Never let a test run from a
    # checkout that holds real state sweep the user's config.json / auth.json into a temp folder.
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))
