import asyncio
import json
import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from pbkb.acl import Acl
from pbkb.config import Settings
from pbkb.ingest import Processors, State, run_ingest
from pbkb.mcp_server import new_token
from pbkb.services import Services

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud, make_pdf

@pytest.fixture
def svc(tmp_path, store):
    acl_file = tmp_path / "acl.yaml"
    acl_file.write_text("admin_groups: [admin]\nrules:\n  - path: /KB\n    groups: [kb-tous]\n"
                        "  - path: /KB/Sécurité\n    groups: [kb-securite]\n", encoding="utf-8")
    hermes_tok, digest = new_token()
    tok_file = tmp_path / "tokens.yaml"
    tok_file.write_text(f"clients:\n  - name: hermes\n    sha256: \"{digest}\"\n    groups: [kb-tous]\n")
    s = Settings(_env_file=None, facts_db=str(tmp_path / "facts.db"), acl_file=str(acl_file), mcp_tokens_file=str(tok_file),
                 public_base_url="http://127.0.0.1")
    sv = Services(s)
    nc = FakeNextcloud({
        "/KB/Plans/croisette.pdf": ("e", make_pdf(["Salon Croisette hauteur sous plafond 4,20 m"])),
        "/KB/Sécurité/alarme.pdf": ("e", make_pdf(["Code centrale alarme 4242 salon Croisette"])),
    })
    nc.groups = {"ada": ["kb-tous"], "boss": ["admin"]}
    run_ingest(nc, store, FakeEmbedder(), Acl.load(acl_file), State(tmp_path / "st.json"), ["/KB"],
               Processors(chunk_size=400, overlap=50, min_native_chars=20, dpi=72))
    sv.__dict__.update(nc=nc, store=store, embedder=FakeEmbedder(), llm=FakeLLM())
    sv.hermes_token = hermes_tok
    return sv


def test_healthz(svc):
    from pbkb.app import create_app
    with TestClient(create_app(svc)) as c:
        assert c.get("/healthz").json() == {"ok": True, "index": True}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_mcp_requires_token_and_filters(svc):
    import httpx
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from pbkb.app import create_app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(svc), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}/mcp/"
    try:
        assert httpx.post(url, json={}).status_code == 401
        assert httpx.post(url, json={}, headers={"Authorization": "Bearer faux"}).status_code == 401

        async def run():
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {svc.hermes_token}"}) as hc:
                async with streamable_http_client(url, http_client=hc) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = {t.name for t in (await session.list_tools()).tools}
                        res = await session.call_tool("search_documents", {"query": "alarme Croisette"})
                        contra = await session.call_tool("list_contradictions", {})
                        assert not contra.is_error
                        mem = await session.call_tool("memoire_lire", {})  # jeton sans personne : refus
                        assert "indisponible" in mem.content[0].text
                        return tools, res
        tools, res = asyncio.run(run())
        assert tools == {"search_documents", "ask", "list_contradictions",
                         "memoire_rappel", "memoire_retenir", "memoire_lire", "memoire_oublier"}
        text = json.dumps([c.model_dump() for c in res.content], ensure_ascii=False)
        assert "croisette.pdf" in text and "4242" not in text
    finally:
        server.should_exit = True
        th.join(5)


def test_mcp_rejects_foreign_host(svc):
    from pbkb.app import create_app
    with TestClient(create_app(svc)) as c:
        r = c.post("/mcp/", json={}, headers={"Host": "evil.example", "Authorization": f"Bearer {svc.hermes_token}"})
        assert r.status_code in (400, 421)


def test_mcp_autres_adresses(svc):
    from pbkb.app import create_app

    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "openwebui", "version": "1"}}}
    h = {"Authorization": f"Bearer {svc.hermes_token}", "Accept": "application/json, text/event-stream",
         "Content-Type": "application/json", "Host": "192.168.4.20:8098"}
    with TestClient(create_app(svc)) as c:
        assert c.post("/mcp/", json=init, headers=h).status_code == 421  # adresse non autorisée
    svc.s.mcp_allowed_hosts = "192.168.4.20:*"
    with TestClient(create_app(svc)) as c:
        assert c.post("/mcp/", json=init, headers=h).status_code == 200
