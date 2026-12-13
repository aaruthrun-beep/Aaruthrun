"""FastAPI application entrypoint, WebSocket `/ws`, static `/img` & bundled SPA serving."""

from __future__ import annotations

from contextlib import asynccontextmanager
import os
from pathlib import Path

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.api.idempotency import IdempotencyMiddleware
from backend.api.routes import router
from backend.api.ws import WsHub, limits_endpoint, serial_endpoint
from backend.core.config import ConfigManager, REPO_ROOT
from backend.core.recipes import RecipeManager, RecipeValidationError
from backend.core.state_machine import (
    CommandRejectedError,
    IllegalTransitionError,
    MachineEngine,
)


def create_app(
    *,
    config_path: Path | None = None,
    recipes_dir: Path | None = None,
    sim_speed_multiplier: float | None = None,
) -> FastAPI:
    config_mgr = ConfigManager(config_path=config_path)
    recipe_mgr = RecipeManager(recipes_dir=recipes_dir)

    speed_mult = sim_speed_multiplier
    if speed_mult is None:
        speed_mult = float(os.getenv("SIM_SPEED", "1.0"))

    engine = MachineEngine(config_mgr, recipe_mgr, sim_speed_multiplier=speed_mult)
    ws_hub = WsHub(engine, rate_hz=config_mgr.config.network.ws_rate_hz)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await engine.start_engine()
        await ws_hub.start()
        try:
            yield
        finally:
            await ws_hub.stop()
            await engine.shutdown()

    app = FastAPI(
        title="JANATICS Automated Bearing Assembly HMI",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.engine = engine
    app.state.ws_hub = ws_hub
    app.state.jpeg_cache = {}

    for exc_type, status in (
        (IllegalTransitionError, 409),
        (CommandRejectedError, 400),
        (RecipeValidationError, 422),
        (FileNotFoundError, 404),
    ):
        app.add_exception_handler(
            exc_type,
            lambda _req, exc, code=status: JSONResponse(status_code=code, content={"detail": str(exc)}),
        )

    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Retried commands carry X-Request-Id, so a lost reply never runs a command twice.
    app.add_middleware(IdempotencyMiddleware)

    app.include_router(router)

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await ws_hub.handle_client(websocket)

    @app.websocket("/ws/limits")
    async def websocket_limits(websocket: WebSocket) -> None:
        await limits_endpoint(websocket, engine, rate_hz=25.0)

    @app.websocket("/ws/serial")
    async def websocket_serial(websocket: WebSocket) -> None:
        await serial_endpoint(websocket, engine, rate_hz=10.0)

    images_dir = config_mgr.resolve_path(config_mgr.config.logging.images_dir)
    images_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/img", StaticFiles(directory=str(images_dir)), name="inspection_images")

    frontend_dist = REPO_ROOT / "frontend" / "dist"
    if frontend_dist.exists():
        assets_dir = frontend_dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend_assets")
        model_dir = frontend_dist / "model"
        if model_dir.exists():
            app.mount("/model", StaticFiles(directory=str(model_dir)), name="twin_models")

        @app.get("/")
        async def serve_spa_root() -> FileResponse:
            # The asset names change on every build, so a cached index.html can
            # keep the tablet on an old HMI after an update.
            return FileResponse(
                str(frontend_dist / "index.html"),
                headers={"Cache-Control": "no-store, must-revalidate"},
            )

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    cfg_mgr = ConfigManager()
    uvicorn.run(
        "backend.main:app",
        host=cfg_mgr.config.network.host,
        port=cfg_mgr.config.network.port,
        reload=False,
    )
