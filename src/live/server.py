"""Local dashboard server. Read-only: it only serves the snapshot; there is no endpoint that can trade or change settings.

With a login (a name and a password) every page and every figure needs them: that is for a server, where the address can be reached by
other people. Only /healthz answers without them, and it says nothing but "the program answers"."""
from __future__ import annotations

import base64
import binascii
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import results as results_mod
from .monitor import Monitor

STATIC = Path(__file__).parent / "static"


OPEN_PATHS = ("/healthz",)          # answered without the password; must never show anything about the account


def _login_ok(header: str, login: tuple[str, str]) -> bool:
    """Is this "Authorization" header the right name and password? Compared in constant time; anything unreadable is a no."""
    kind, _, coded = header.partition(" ")
    if kind.lower() != "basic":
        return False
    try:
        user, sep, password = base64.b64decode(coded.strip(), validate=True).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    same_user = secrets.compare_digest(user.encode(), login[0].encode())
    same_password = secrets.compare_digest(password.encode(), login[1].encode())
    return bool(sep) and same_user and same_password


def create_app(monitor: Monitor, run_loop: bool = True, login: tuple[str, str] | None = None) -> FastAPI:
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        threads = []
        if run_loop:
            threads.append(threading.Thread(target=monitor.run_forever, args=(stop,), daemon=True, name="monitor"))
            if monitor.demo is not None:          # read-only balance checks run on their own thread
                threads.append(threading.Thread(target=monitor.demo.run_forever, args=(stop,), daemon=True, name="demo-readonly"))
            if getattr(monitor, "clock_watch", None) is not None:          # compares this machine's clock with Binance's (read-only)
                threads.append(threading.Thread(target=monitor.clock_watch.run_forever, args=(stop,), daemon=True, name="clock-watch"))
            for t in threads:
                t.start()
        yield
        stop.set()
        for t in threads:
            t.join(timeout=5)

    app = FastAPI(title="Strategy Lab live", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    if login is not None:
        if not (login[0] and login[1]):
            raise ValueError("the dashboard login needs both a name and a password")

        @app.middleware("http")
        async def ask_for_password(request: Request, call_next):
            if request.url.path in OPEN_PATHS or _login_ok(request.headers.get("authorization", ""), login):
                return await call_next(request)
            return PlainTextResponse("This dashboard needs a name and a password.", status_code=401,
                                     headers={"WWW-Authenticate": 'Basic realm="Strategy Lab V2", charset="UTF-8"', "Cache-Control": "no-store"})

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        """For Docker's health check: the program answers and can build its page. Shows nothing from it."""
        monitor.snapshot()
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @app.get("/api/state")
    def state() -> JSONResponse:
        return JSONResponse(monitor.snapshot(), headers={"Cache-Control": "no-store"})

    @app.get("/api/history")
    def history() -> JSONResponse:
        return JSONResponse(monitor.history(), headers={"Cache-Control": "no-store"})

    @app.get("/api/activity")
    def activity() -> JSONResponse:
        return JSONResponse(monitor.activity(), headers={"Cache-Control": "no-store"})

    @app.get("/api/candles/{coin}/{tf}")
    def candles(coin: str, tf: str) -> JSONResponse:
        return JSONResponse(monitor.candles(coin, tf), headers={"Cache-Control": "no-store"})

    @app.get("/api/results.csv")
    def results_csv() -> PlainTextResponse:
        r = monitor.results_view()
        return PlainTextResponse(results_mod.to_csv(r["rows"]), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=strategy_results.csv", "Cache-Control": "no-store"})

    @app.get("/api/results.txt")
    def results_txt() -> PlainTextResponse:
        r = monitor.results_view()
        return PlainTextResponse(results_mod.to_text(r["rows"], r["source"], r["generated"]),
                                 headers={"Content-Disposition": "attachment; filename=strategy_results.txt", "Cache-Control": "no-store"})

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    return app
