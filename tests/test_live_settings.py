"""Secrets: read from environment only, never shown, never logged."""
import json
import logging

import pytest

from src.live import settings as st

KEY, SECRET = "AK_test_1234567890", "SK_test_abcdefghij"


@pytest.fixture
def env(monkeypatch):
    for k in list(st.SECRET_NAMES) + ["V2_TRADING_MODE", "V2_PORT", "V2_BINANCE_DEMO_FUTURES_URL"]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(st, "ROOT", st.ROOT)           # .env.v2 of the real project is not touched: see test below
    return monkeypatch


def test_defaults_are_safe(env, tmp_path):
    env.setattr(st, "load_dotenv", lambda *a, **k: None)
    s = st.LiveSettings.from_env()
    assert s.mode == "monitor" and not s.keys_configured and s.host == "127.0.0.1"
    assert s.public_view()["orders_enabled"] is False


def test_keys_are_read_from_environment_and_never_appear_in_repr_or_public_view(env):
    env.setattr(st, "load_dotenv", lambda *a, **k: None)
    env.setenv("V2_BINANCE_DEMO_API_KEY", KEY); env.setenv("V2_BINANCE_DEMO_API_SECRET", SECRET)
    s = st.LiveSettings.from_env()
    assert s.keys_configured
    shown = repr(s) + str(s) + json.dumps(s.public_view())
    for secret in (KEY, SECRET):
        assert secret not in shown


def test_redact_and_logging_filter_remove_secrets(env, caplog):
    env.setenv("V2_BINANCE_DEMO_API_KEY", KEY); env.setenv("V2_BINANCE_DEMO_API_SECRET", SECRET)
    assert KEY not in st.redact(f"request failed for key {KEY} and {SECRET}") and "***" in st.redact(KEY)
    logger = logging.getLogger("live.test")
    h = logging.Handler(); records = []
    h.emit = lambda r: records.append(r.getMessage()); h.addFilter(st.RedactingFilter())
    logger.addHandler(h); logger.setLevel(logging.INFO)
    logger.info("calling with %s secret=%s", KEY, SECRET)
    assert records and KEY not in records[0] and SECRET not in records[0]


def test_dotenv_file_is_read_but_real_environment_wins(env, tmp_path):
    f = tmp_path / ".env.v2"
    f.write_text('# comment\nV2_BINANCE_DEMO_API_KEY="from_file_1234"\nV2_PORT=9999\nV2_TRADING_MODE=\n')
    env.setenv("V2_PORT", "1111")
    st.load_dotenv(f)
    import os

    assert os.environ["V2_BINANCE_DEMO_API_KEY"] == "from_file_1234" and os.environ["V2_PORT"] == "1111"
    env.delenv("V2_BINANCE_DEMO_API_KEY", raising=False)


def test_unknown_mode_falls_back_to_monitor(env):
    env.setattr(st, "load_dotenv", lambda *a, **k: None)
    env.setenv("V2_TRADING_MODE", "live-real-money")
    assert st.LiveSettings.from_env().mode == "monitor"


def test_env_example_has_empty_placeholders_only():
    text = (st.ROOT / ".env.v2.example").read_text()
    for n in st.SECRET_NAMES:
        assert f"\n{n}=\n" in text
    assert ".env" in (st.ROOT / ".gitignore").read_text()
