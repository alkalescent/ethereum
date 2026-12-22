"""Tests for configuration module."""

import os

from rich.style import Style

from staker.config import DEV, LOG_STYLES, RELAYS, RELAYS_HOODI, RELAYS_MAINNET, get_env_bool


class TestGetEnvBool:
    """Tests for get_env_bool function."""

    def test_returns_true_for_true_string(self, monkeypatch):
        monkeypatch.setenv("TEST_VAR", "true")
        assert get_env_bool("TEST_VAR") is True

    def test_returns_true_for_TRUE_string(self, monkeypatch):
        monkeypatch.setenv("TEST_VAR", "TRUE")
        assert get_env_bool("TEST_VAR") is True

    def test_returns_false_for_false_string(self, monkeypatch):
        monkeypatch.setenv("TEST_VAR", "false")
        assert get_env_bool("TEST_VAR") is False

    def test_returns_false_for_missing_var(self):
        # Ensure var doesn't exist
        os.environ.pop("NONEXISTENT_VAR", None)
        assert get_env_bool("NONEXISTENT_VAR") is False

    def test_returns_false_for_empty_string(self, monkeypatch):
        monkeypatch.setenv("TEST_VAR", "")
        assert get_env_bool("TEST_VAR") is False


class TestConstants:
    """Tests for configuration constants."""

    def test_log_styles_parse(self):
        # Rich prints a style it cannot parse as plain text, with no error
        for style in LOG_STYLES.values():
            Style.parse(style)

    def test_relays_matches_dev_setting(self):
        if DEV:
            assert RELAYS == RELAYS_HOODI
        else:
            assert RELAYS == RELAYS_MAINNET
