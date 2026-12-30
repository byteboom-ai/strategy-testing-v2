"""On a server the dashboard is reached through a proxy, so it must be able to ask for a name and a password.

Without a password nothing changes (that is the dashboard on your own computer). With one, every page and every figure needs it;
only /healthz answers without it, and that one shows nothing about the account."""
import base64
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.live import settings as st
from src.live.feed import LiveFeed
from src.live.monitor import Monitor
from src.live.server import OPEN_PATHS, _login_ok, create_app
from tests.test_live_monitor import FakeEx, patched  # noqa: F401  (patched is a fixture)

ROOT = Path(__file__).resolve().parents[1]
LOGIN = ("admin", "correct horse battery")
PAGES = ("/", "/api/state", "/api/history", "/api/candles/BTC/1h", "/api/results.csv", "/api/results.txt")


def basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def monitor(patched, monkeypatch):  # noqa: F811
    for n in st.SECRET_NAMES:
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("V2_STATE_DIR", str(patched))          # never the real records folder
    m = Monitor(st.LiveSettings.from_env(), feed=LiveFeed(ex=FakeEx()))
    m.cycle()
    return m


def test_without_a_password_the_dashboard_answers_as_before(monitor):
    c = TestClient(create_app(monitor, run_loop=False))
    assert c.get("/").status_code == 200 and c.get("/api/state").status_code == 200


@pytest.mark.parametrize("path", PAGES)
def test_with_a_password_every_page_and_figure_is_refused_without_it(monitor, path):
    c = TestClient(create_app(monitor, run_loop=False, login=LOGIN))
    r = c.get(path)
    assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Basic")
    assert "Strategy Lab" not in r.text and "balance" not in r.text          # the refusal shows nothing of the page


@pytest.mark.parametrize("path", ("/", "/api/state", "/api/history"))
def test_the_right_name_and_password_open_it(monitor, path):
    c = TestClient(create_app(monitor, run_loop=False, login=LOGIN))
    assert c.get(path, headers=basic(*LOGIN)).status_code == 200


@pytest.mark.parametrize("user,password", [
    ("admin", "wrong"), ("someone", LOGIN[1]), ("admin", ""), ("", LOGIN[1]), ("admin", LOGIN[1] + " "), ("ADMIN", LOGIN[1]),
])
def test_a_wrong_name_or_password_is_refused(monitor, user, password):
    c = TestClient(create_app(monitor, run_loop=False, login=LOGIN))
    assert c.get("/api/state", headers=basic(user, password)).status_code == 401


@pytest.mark.parametrize("header", [
    "", "Basic", "Basic !!!not-base64!!!", "Bearer " + base64.b64encode(b"admin:correct horse battery").decode(),
    "Basic " + base64.b64encode(b"no-colon-here").decode(), "Basic " + base64.b64encode(b"\xff\xfe:\xff").decode(),
])
def test_an_unreadable_login_is_a_no_and_never_an_error(header):
    assert _login_ok(header, LOGIN) is False


def test_a_password_with_a_colon_or_other_letters_works(monitor):
    login = ("maryam", "p:ss:wörd-ü")
    c = TestClient(create_app(monitor, run_loop=False, login=login))
    assert c.get("/api/state", headers=basic(*login)).status_code == 200
    assert c.get("/api/state", headers=basic("maryam", "p")).status_code == 401


def test_the_health_check_needs_no_password_and_shows_nothing(monitor):
    c = TestClient(create_app(monitor, run_loop=False, login=LOGIN))
    r = c.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert OPEN_PATHS == ("/healthz",)                                       # nothing else is open


def test_with_a_password_the_dashboard_still_cannot_change_anything(monitor):
    c = TestClient(create_app(monitor, run_loop=False, login=LOGIN))
    for method in (c.post, c.put, c.delete):
        assert method("/api/state", headers=basic(*LOGIN)).status_code in (404, 405)
        assert method("/healthz").status_code in (404, 405)


def test_a_login_with_an_empty_part_is_refused_when_the_server_is_built(monitor):
    for bad in (("admin", ""), ("", "x")):
        with pytest.raises(ValueError):
            create_app(monitor, run_loop=False, login=bad)


def test_the_password_comes_from_the_environment_and_never_shows_in_repr(monkeypatch):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("V2_DASHBOARD_USER", raising=False)
    monkeypatch.delenv("V2_DASHBOARD_PASSWORD", raising=False)
    assert st.LiveSettings.from_env().dashboard_login() is None              # no password = the dashboard asks for nothing
    monkeypatch.setenv("V2_DASHBOARD_PASSWORD", "s3cret-dash-pw")
    s = st.LiveSettings.from_env()
    assert s.dashboard_login() == ("admin", "s3cret-dash-pw")
    assert "s3cret-dash-pw" not in repr(s) and "s3cret-dash-pw" not in str(s.public_view())
    monkeypatch.setenv("V2_DASHBOARD_USER", "maryam")
    assert st.LiveSettings.from_env().dashboard_login() == ("maryam", "s3cret-dash-pw")
    assert "V2_DASHBOARD_PASSWORD" in st.SECRET_NAMES                        # so it is cut out of every log line


def test_the_coolify_file_holds_no_value_and_demands_the_keys():
    text = (ROOT / "docker-compose.coolify.yml").read_text(encoding="utf-8")
    code = "\n".join(line.split("#")[0] for line in text.splitlines())
    for name in ("V2_BINANCE_DEMO_API_KEY", "V2_BINANCE_DEMO_API_SECRET"):
        assert f"{name}: ${{{name}:?}}" in code                              # Coolify refuses to deploy while it is empty
    assert "V2_DASHBOARD_PASSWORD: ${V2_DASHBOARD_PASSWORD:-}" in code       # the owner's choice; empty = the dashboard asks for nothing
    assert "V2_EXECUTION_MODE: ${V2_EXECUTION_MODE:-off}" in code            # sends nothing unless someone chooses otherwise
    assert "ports:" not in code and "env_file" not in code                   # reached through the proxy only; no keys file
    assert "state_v2:/app/state_v2" in code                                  # the records outlive a redeploy
    assert "ANTHROPIC" not in code                                           # the AI credential is not part of this step
    for value in re.findall(r":\s*\$\{[A-Z0-9_]+:-([^}]*)\}", code):
        assert value in ("demo", "off", "admin", "")


def test_dockers_health_check_asks_the_open_address():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8766/healthz" in text and "/api/state" not in text
