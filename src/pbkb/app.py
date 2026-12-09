"""Application web : serveur MCP (/mcp/) pour Hermes Agent + santé (/healthz)."""

from __future__ import annotations

import contextlib
from urllib.parse import urlparse

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings

from .mcp_server import build_mcp
from .services import Services, get_services


def create_app(services: Services | None = None) -> FastAPI:
    svc = services or get_services()
    mcp = build_mcp(svc)
    public = urlparse(svc.s.public_base_url)
    extra = [h.strip() for h in svc.s.mcp_allowed_hosts.split(",") if h.strip()]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public.netloc, f"{public.hostname}:*", "127.0.0.1:*", "localhost:*", *extra],
        allowed_origins=[f"{public.scheme}://{public.netloc}", "http://127.0.0.1:*", "http://localhost:*",
                         *(f"http://{h}" for h in extra)],
    )
    mcp_app = mcp.streamable_http_app(streamable_http_path="/", stateless_http=True,
                                      json_response=True, transport_security=security)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="Base de connaissances Palm Beach", lifespan=lifespan)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "index": svc.store.exists()}

    app.mount("/mcp", mcp_app)
    return app
