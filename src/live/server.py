"""Local dashboard server. Read-only: it only serves the snapshot; there is no endpoint that can trade or change settings."""
from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import results as results_mod
from .monitor import Monitor

STATIC = Path(__file__).parent / "static"


def create_app(monitor: Monitor, run_loop: bool = True) -> FastAPI:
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

    @app.get("/api/state")
    def state() -> JSONResponse:
        return JSONResponse(monitor.snapshot(), headers={"Cache-Control": "no-store"})

    @app.get("/api/history")
    def history() -> JSONResponse:
        return JSONResponse(monitor.history(), headers={"Cache-Control": "no-store"})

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
