"""Serveur MCP (HTTP « streamable ») pour Hermes Agent et les autres agents.

Chaque client reçoit un jeton ; le jeton détermine les groupes de documents visibles.
Les jetons sont décrits dans config/mcp_tokens.yaml (seule leur empreinte SHA-256 est stockée) :

    clients:
      - name: hermes
        sha256: "<empreinte>"
        groups: [kb-technique]     # ou [__admin__] pour tout voir
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from pathlib import Path

import yaml
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer

from .services import Services, get_services


def new_token() -> tuple[str, str]:
    tok = "pbkb_" + secrets.token_urlsafe(32)
    return tok, hashlib.sha256(tok.encode()).hexdigest()


class YamlTokenVerifier:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _clients(self) -> list[dict]:
        if not self.path.exists():
            return []
        return (yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}).get("clients", [])

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        for c in self._clients():
            if hmac.compare_digest(str(c.get("sha256", "")), digest):
                return AccessToken(token=token, client_id=str(c["name"]), scopes=["kb"],
                                   claims={"groups": [str(g) for g in c.get("groups", [])]})
        return None


def _caller_groups() -> list[str]:
    at = get_access_token()
    if at is None:
        return []
    return list((at.claims or {}).get("groups", []))


def build_mcp(services: Services | None = None) -> MCPServer:
    svc = services or get_services()
    base = svc.s.public_base_url.rstrip("/")
    mcp = MCPServer(
        name="palmbeach-kb",
        instructions=(
            "Base de connaissances technique du Palm Beach (plans, schémas, documentation des "
            "équipements). Utilise search_documents pour obtenir des extraits sourcés, ou ask "
            "pour une réponse rédigée avec citations. Cite toujours le document et la page."
        ),
        token_verifier=YamlTokenVerifier(svc.s.mcp_tokens_file),
        auth=AuthSettings(issuer_url=base, resource_server_url=f"{base}/mcp", required_scopes=["kb"],
                          validate_token_resource=False),  # jetons opaques, sans audience
    )

    @mcp.tool()
    def search_documents(query: str, limit: int = 8) -> list[dict]:
        """Recherche sémantique dans la base de connaissances. Renvoie des extraits avec
        document, page, lien Nextcloud et score. Limité aux documents autorisés pour ce client.
        Les mots de passe, codes et clés sont masqués : consulter le document source."""
        from .claude import redact

        groups = svc.acl().effective(_caller_groups())
        from .answer import query_vector

        vec = query_vector(svc.embedder, query)
        return [
            {"document": h.name, "path": h.path, "page": h.page, "link": h.link,
             "ocr": h.method == "ocr", "score": round(h.score, 4), "text": redact(h.text)[0]}
            for h in svc.store.search(vec, groups, max(1, min(limit, 30)))
        ]

    @mcp.tool()
    def ask(question: str) -> str:
        """Pose une question ; la réponse est rédigée par le modèle local à partir des seuls
        documents autorisés, avec citations [n] et liste des sources."""
        return svc.ask(question, svc.acl().effective(_caller_groups())).text

    @mcp.tool()
    def list_contradictions() -> list[dict]:
        """Contradictions ouvertes entre documents (ou écarts avec une fiche validée), limitées
        aux documents autorisés pour ce client."""
        import json as _json

        if svc.facts is None:
            return []
        allowed = set(svc.acl().effective(_caller_groups()))
        visible = (svc.facts.visible_contradiction(c, allowed) for c in svc.facts.contradictions())
        return [{"equipement": c["entity"], "attribut": c["attribute"],
                 "type": c["kind"], "depuis": c["first_seen"][:10], "versions": _json.loads(c["detail"])}
                for c in visible if c is not None]

    return mcp
