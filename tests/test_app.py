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
        assert tools == {"search_documents", "ask", "list_contradictions", "etat_indexation",
                         "memoire_rappel", "memoire_retenir", "memoire_lire", "memoire_oublier"}
        text = json.dumps([c.model_dump() for c in res.content], ensure_ascii=False)
        assert "croisette.pdf" in text and "4242" not in text
        assert "](https://cloud.test/f/" in text   # champ citation : lien Markdown prêt à recopier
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


def _delegated_calls(svc, token, headers_list):
    """Lance le serveur et appelle search_documents une fois par jeu d'en-têtes ; renvoie les textes."""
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

    async def one(extra):
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}", **extra}) as hc:
            async with streamable_http_client(url, http_client=hc) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    schema = {t.name: t.input_schema for t in (await session.list_tools()).tools}
                    assert "ctx" not in json.dumps(schema)  # le contexte n'est pas un paramètre visible
                    res = await session.call_tool("search_documents", {"query": "alarme Croisette"})
                    assert not res.is_error
                    return json.dumps([c.model_dump() for c in res.content], ensure_ascii=False)
    try:
        return [asyncio.run(one(h)) for h in headers_list]
    finally:
        server.should_exit = True
        th.join(5)


def test_mcp_jeton_delegue_droits_de_la_personne(svc, tmp_path):
    tok, digest = new_token()
    with open(svc.s.mcp_tokens_file, "a", encoding="utf-8") as fh:
        # groups du jeton ignorés : seuls comptent ceux de la personne
        fh.write(f"  - name: openwebui\n    sha256: \"{digest}\"\n    groups: [kb-securite]\n    delegue: true\n")
    svc.nc.emails = {"ada@pbcannes.org": "ada", "boss@pbcannes.org": "boss"}
    h = svc.s.mcp_user_header
    ada, boss, sans, inconnu = _delegated_calls(svc, tok, [
        {h: "Ada@PBcannes.org"}, {h.lower(): "boss@pbcannes.org"}, {}, {h: "intrus@exemple.com"}])
    assert "croisette.pdf" in ada and "alarme.pdf" not in ada      # kb-tous seulement
    assert "alarme.pdf" in boss                                     # admin : tout
    assert "croisette.pdf" not in sans and "alarme.pdf" not in sans  # pas d'en-tête : rien
    assert "croisette.pdf" not in inconnu and "alarme.pdf" not in inconnu


def test_mcp_jeton_non_delegue_ignore_l_entete(svc):
    svc.nc.emails = {"boss@pbcannes.org": "boss"}
    (res,) = _delegated_calls(svc, svc.hermes_token, [{svc.s.mcp_user_header: "boss@pbcannes.org"}])
    assert "croisette.pdf" in res and "alarme.pdf" not in res     # droits du jeton (kb-tous)


def test_citations_cliquables():
    from pbkb.mcp_server import citation, markdown_sources

    assert citation("plan [v2].pdf", "p. 3", "https://nc.test/f/12") == "[plan (v2).pdf, p. 3](https://nc.test/f/12)"
    assert citation("plan.pdf", "p. 3", "") == "plan.pdf, p. 3"
    txt = "Réponse [1].\n\n**Sources**\n[1] croisette.pdf, p. 1 ✓ — https://nc.test/f/42\n[2] sans lien — "
    out = markdown_sources(txt)
    assert "[1] [croisette.pdf, p. 1 ✓](https://nc.test/f/42)" in out
    assert out.startswith("Réponse [1].") and out.endswith("[2] sans lien — ")


def test_mcp_jeton_authentik_droits_de_la_personne(svc, monkeypatch):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class FakeJWKS:
        def __init__(self, url, **kw):
            assert url == "http://auth.test/application/o/owui/jwks/"

        def get_signing_key_from_jwt(self, token):
            return key.public_key()

    monkeypatch.setattr(jwt, "PyJWKClient", FakeJWKS)
    svc.s.oidc_issuer, svc.s.oidc_audience = "http://auth.test/application/o/owui/", "owui"
    svc.nc.emails = {"ada@pbcannes.org": "ada", "boss@pbcannes.org": "boss"}

    def t(email):
        return jwt.encode({"iss": svc.s.oidc_issuer, "aud": "owui", "exp": int(time.time()) + 300, "email": email},
                          key, algorithm="RS256")
    (ada,) = _delegated_calls(svc, t("ada@pbcannes.org"), [{svc.s.mcp_user_header: "boss@pbcannes.org"}])
    assert "croisette.pdf" in ada and "alarme.pdf" not in ada   # e-mail du jeton, pas de l'en-tête
    (boss,) = _delegated_calls(svc, t("boss@pbcannes.org"), [{}])
    assert "alarme.pdf" in boss
    (hermes,) = _delegated_calls(svc, svc.hermes_token, [{}])  # jetons YAML toujours acceptés
    assert "croisette.pdf" in hermes
