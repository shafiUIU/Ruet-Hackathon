"""Night Watch HTTP service exposing GET /health and POST /decide."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx

from app.compiler import RuleCompiler
from app.llm import set_shared_client, warm_provider_models
from app.session import SessionManager
from app.validation import ApiError, parse_json_object, validate_event

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


def create_app(compiler: RuleCompiler | None = None) -> FastAPI:
    manager = SessionManager(compiler=compiler)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=40)
        client = httpx.AsyncClient(limits=limits)
        set_shared_client(client)
        warm_task = asyncio.create_task(warm_provider_models())
        try:
            yield
        finally:
            warm_task.cancel()
            set_shared_client(None)
            await client.aclose()

    app = FastAPI(title="Night Watch", lifespan=lifespan)
    app.state.manager = manager

    @app.get("/")
    @app.head("/")
    @app.get("/health")
    @app.head("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/decide")
    @app.post("/decide/", include_in_schema=False)
    async def decide(request: Request) -> JSONResponse:
        try:
            raw = await request.body()
            event = parse_json_object(raw)
            ts_dhaka = validate_event(event)
            status, body = await manager.handle_event(event, ts_dhaka)
            return JSONResponse(status_code=status, content=body)
        except ApiError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": exc.code},
            )
        except Exception:
            logger.exception("Unhandled error in /decide")
            return JSONResponse(
                status_code=500,
                content={"error": "INTERNAL_ERROR"},
            )

    return app


app = create_app()
