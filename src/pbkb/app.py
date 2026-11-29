"""Application web : webhook du bot Talk + serveur MCP (/mcp) + santé (/healthz)."""

from __future__ import annotations

import contextlib
import logging
from urllib.parse import urlparse

from mcp.server.transport_security import TransportSecuritySettings
from fastapi import BackgroundTasks, FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool

from .mcp_server import build_mcp
from .services import Services, get_services
from .talkbot import TalkMessage, parse, verify

log = logging.getLogger("pbkb.app")

HELP = ("Bonjour, je suis Hermès, l'assistant technique du Palm Beach. Posez-moi une question sur "
        "les plans, les équipements ou la documentation ; je réponds avec les documents auxquels "
        "vous avez accès, en citant mes sources.")


def handle_message(svc: Services, msg: TalkMessage) -> None:
    try:
        if msg.uid is None:
            svc.talk.send(msg.token, "Désolé, je ne réponds qu'aux utilisateurs connectés avec leur "
                                     "compte Palm Beach.", msg.message_id)
            return
        if not msg.text or msg.text.lower() in {"aide", "help", "?"}:
            svc.talk.send(msg.token, HELP, msg.message_id)
            return
        svc.talk.react(msg.token, msg.message_id, "👀")
        groups = svc.groups_for_user(msg.uid)
        log.info("question de %s (groupes %s)", msg.uid, groups)
        svc.talk.send(msg.token, svc.ask(msg.text, groups).text, msg.message_id)
    except Exception:
        log.exception("échec du traitement du message %s", msg.message_id)
        with contextlib.suppress(Exception):
            svc.talk.send(msg.token, "Une erreur technique m'empêche de répondre pour le moment. "
                                     "AIC Informatique a été prévenu dans les journaux.", msg.message_id)


def create_app(services: Services | None = None) -> FastAPI:
    svc = services or get_services()
    mcp = build_mcp(svc)
    public = urlparse(svc.s.public_base_url)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public.netloc, f"{public.hostname}:*", "127.0.0.1:*", "localhost:*"],
        allowed_origins=[f"{public.scheme}://{public.netloc}", "http://127.0.0.1:*", "http://localhost:*"],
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

    @app.post("/talk/webhook")
    async def talk_webhook(request: Request, tasks: BackgroundTasks) -> Response:
        body = await request.body()
        if len(body) > 1_000_000:
            return Response(status_code=413)
        if not verify(svc.s.talk_bot_secret, request.headers.get("X-Nextcloud-Talk-Random"),
                      request.headers.get("X-Nextcloud-Talk-Signature"), body):
            return Response(status_code=401)
        msg = parse(await request.json())
        if msg is not None:
            tasks.add_task(run_in_threadpool, handle_message, svc, msg)
        return Response(status_code=200)

    app.mount("/mcp", mcp_app)
    return app
