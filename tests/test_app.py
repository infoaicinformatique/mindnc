import asyncio
import json
import secrets
import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from pbkb.acl import Acl
from pbkb.config import Settings
from pbkb.ingest import State, run_ingest
from pbkb.mcp_server import new_token
from pbkb.services import Services
from pbkb.talkbot import parse, sign, verify

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud, make_pdf

SECRET = "s" * 64


class FakeTalk:
    def __init__(self):
        self.sent, self.reactions = [], []

    def send(self, token, message, reply_to=None):
        self.sent.append((token, message, reply_to))

    def react(self, token, mid, emoji):
        self.reactions.append((token, mid, emoji))


@pytest.fixture
def svc(tmp_path, store):
    acl_file = tmp_path / "acl.yaml"
    acl_file.write_text("admin_groups: [admin]\nrules:\n  - path: /KB\n    groups: [kb-tous]\n"
                        "  - path: /KB/Sécurité\n    groups: [kb-securite]\n", encoding="utf-8")
    hermes_tok, digest = new_token()
    tok_file = tmp_path / "tokens.yaml"
    tok_file.write_text(f"clients:\n  - name: hermes\n    sha256: \"{digest}\"\n    groups: [kb-tous]\n")
    s = Settings(_env_file=None, talk_bot_secret=SECRET, acl_file=str(acl_file), mcp_tokens_file=str(tok_file),
                 public_base_url="http://127.0.0.1")
    sv = Services(s)
    nc = FakeNextcloud({
        "/KB/Plans/croisette.pdf": ("e", make_pdf(["Salon Croisette hauteur sous plafond 4,20 m"])),
        "/KB/Sécurité/alarme.pdf": ("e", make_pdf(["Code centrale alarme 4242 salon Croisette"])),
    })
    nc.groups = {"ada": ["kb-tous"], "boss": ["admin"]}
    run_ingest(nc, store, FakeEmbedder(), Acl.load(acl_file), State(tmp_path / "st.json"), ["/KB"],
               None, 400, 50, 20, 72)
    sv.__dict__.update(nc=nc, store=store, embedder=FakeEmbedder(), llm=FakeLLM(), talk=FakeTalk())
    sv.hermes_token = hermes_tok
    return sv


def webhook(actor="users/ada", text="Quelle hauteur sous plafond au salon Croisette ?", typ="Create"):
    return {"type": typ, "actor": {"type": "Person", "id": actor, "name": "Ada"},
            "object": {"type": "Note", "id": "42", "name": "message",
                       "content": json.dumps({"message": "{mention-bot1} " + text,
                                              "parameters": {"mention-bot1": {"type": "app", "name": "Hermès"}}}),
                       "mediaType": "text/markdown"},
            "target": {"type": "Collection", "id": "roomtok", "name": "Technique"}}


def post(client, payload, secret=SECRET):
    body = json.dumps(payload).encode()
    rnd = secrets.token_hex(32)
    return client.post("/talk/webhook", content=body, headers={
        "X-Nextcloud-Talk-Random": rnd, "X-Nextcloud-Talk-Signature": sign(secret, rnd, body),
        "Content-Type": "application/json"})


def test_signature_helpers():
    body = b'{"a":1}'
    sig = sign(SECRET, "r", body)
    assert verify(SECRET, "r", sig.upper(), body)
    assert not verify(SECRET, "r", sig, body + b" ")
    assert not verify("", "r", sig, body)


def test_parse_strips_bot_mention_and_ignores_others():
    m = parse(webhook())
    assert (m.uid, m.token, m.message_id) == ("ada", "roomtok", 42)
    assert m.text == "Quelle hauteur sous plafond au salon Croisette ?"
    assert parse(webhook(typ="Join")) is None
    assert parse(webhook(actor="guests/abc")).uid is None


def test_talk_webhook_end_to_end(svc):
    from pbkb.app import create_app
    with TestClient(create_app(svc)) as c:
        assert post(c, webhook(), secret="x" * 64).status_code == 401
        assert post(c, webhook()).status_code == 200
        token, msg, reply = svc.talk.sent[-1]
        assert (token, reply) == ("roomtok", 42) and "4,20 m" in msg and "croisette.pdf" in msg
        assert svc.talk.reactions[-1][2] == "👀"
        assert "4242" not in svc.llm.calls[-1][1]["content"]  # Ada ne voit pas la sécurité

        post(c, webhook(actor="users/boss", text="code centrale alarme"))
        assert "4242" in svc.llm.calls[-1][1]["content"]  # l'admin voit tout

        post(c, webhook(actor="guests/xyz"))
        assert "compte Palm Beach" in svc.talk.sent[-1][1]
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
                        return tools, res
        tools, res = asyncio.run(run())
        assert tools == {"search_documents", "ask"}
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
