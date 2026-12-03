"""Tests for Windows DPAPI protection, log secret redaction, and retry policies."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from disbott.config import AppConfig
from disbott.dpapi import protect_secret, unprotect_secret
from disbott.exceptions import DiscordAuthError, DiscordRateLimitError
from disbott.logging_utils import configure_logging, register_secret
from disbott.retry import RetryPolicy, execute_with_retry


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-specific")
def test_dpapi_roundtrip_and_config_encryption(tmp_path: Path) -> None:
    secret = "BotToken.TestValue_1234567890!@#"
    protected = protect_secret(secret)
    assert protected.startswith("dpapi:")
    assert secret not in protected
    assert unprotect_secret(protected) == secret

    cfg = AppConfig(base_dir=tmp_path, discord_bot_token=secret, discord_channel_id="999888777")
    cfg_path = cfg.save()
    raw_text = cfg_path.read_text(encoding="utf-8")
    assert secret not in raw_text
    assert "discord_bot_token_enc" in raw_text

    reloaded = AppConfig.load(tmp_path)
    assert reloaded.discord_bot_token == secret
    assert reloaded.discord_channel_id == "999888777"


def test_secret_redaction_in_logs(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logger = configure_logging(logs_dir)
    secret_pw = "SuperSecretArchivePassword!99"
    register_secret(secret_pw)

    logger.warning("Running 7z with %s and BW_SESSION=ABCDEFGH1234567890", secret_pw)
    for h in logger.handlers:
        h.flush()

    disbott_log = (logs_dir / "disbott.log").read_text(encoding="utf-8")
    err_log = (logs_dir / "error.log").read_text(encoding="utf-8")
    assert secret_pw not in disbott_log
    assert "ABCDEFGH1234567890" not in disbott_log
    assert "***REDACTED***" in disbott_log
    assert secret_pw not in err_log


def test_retry_policy_honors_rate_limit_and_stops_on_fatal() -> None:
    sleeps: list[float] = []
    attempts = 0

    def flaky_op() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise DiscordRateLimitError("rate limited", status_code=429, retry_after=3.5, retryable=True)
        return "ok"

    res = execute_with_retry(
        flaky_op,
        policy=RetryPolicy(max_attempts=3, base_delay=1.0),
        sleep_fn=sleeps.append,
    )
    assert res == "ok"
    assert attempts == 2
    assert sleeps == [4.5]  # retry_after + 1.0s safety buffer

    fatal_attempts = 0

    def fatal_op() -> None:
        nonlocal fatal_attempts
        fatal_attempts += 1
        raise DiscordAuthError("bad token", status_code=401, retryable=False)

    with pytest.raises(DiscordAuthError):
        execute_with_retry(fatal_op, policy=RetryPolicy(max_attempts=4), sleep_fn=sleeps.append)
    assert fatal_attempts == 1
