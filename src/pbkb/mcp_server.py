"""Serveur MCP (HTTP « streamable ») pour Hermes Agent et les autres agents.

Chaque client reçoit un jeton ; le jeton détermine les groupes de documents visibles.
Les jetons sont décrits dans config/mcp_tokens.yaml (seule leur empreinte SHA-256 est stockée) :

    clients:
      - name: hermes
        sha256: "<empreinte>"
        groups: [kb-technique]     # ou [__admin__] pour tout voir
        memoire: "@jean.dupont:matrix.pbcannes.org"   # facultatif : mémoire de cette personne seule
      - name: openwebui
        sha256: "<empreinte>"
        delegue: true              # droits de la personne qui pose la question, pas du jeton

Jeton « délégué » (`delegue: true`) : le client est un service partagé (Open WebUI) qui indique, à
chaque appel, l'e-mail de la personne connectée dans l'en-tête PBKB_MCP_USER_HEADER
(X-OpenWebUI-User-Email par défaut). Les documents visibles sont alors ceux des groupes Nextcloud du
compte ayant cette adresse, exactement comme dans Atlas ; `groups` est ignoré. Sans en-tête, ou si
aucun compte (ou plusieurs) n'a cette adresse : rien n'est visible. Le serveur croit l'en-tête parce
que seul ce client détient le jeton : il doit rester secret, sur la machine du client.

Un jeton ne donne accès qu'à la mémoire de la personne indiquée par `memoire` (la même que celle
d'Atlas dans le chat) ; sans `memoire`, les outils de mémoire refusent.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from pathlib import Path

import yaml
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context, MCPServer

from .services import Services, get_services

log = logging.getLogger("pbkb.mcp")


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
                                   claims={"groups": [str(g) for g in c.get("groups", [])],
                                           "delegue": c.get("delegue") is True,
                                           "memoire": str(c.get("memoire") or "")})
        return None


def _header(ctx: Context | None, name: str) -> str:
    """Valeur d'un en-tête de la requête HTTP en cours (nom insensible à la casse), ou ""."""
    headers = ctx.headers if ctx is not None else None
    if not headers:
        return ""
    value = headers.get(name)
    if value is None:
        value = next((v for k, v in headers.items() if k.lower() == name.lower()), None)
    return str(value or "").strip()


def caller_groups(svc: Services, ctx: Context | None = None) -> list[str]:
    """Groupes du client : ceux du jeton, ou, pour un jeton délégué, ceux du compte Nextcloud de la
    personne indiquée dans l'en-tête. En cas de doute (en-tête absent, compte introuvable ou
    ambigu, Nextcloud injoignable) : aucun groupe, donc aucun document."""
    at = get_access_token()
    if at is None:
        return []
    claims = at.claims or {}
    if not claims.get("delegue"):
        return list(claims.get("groups", []))
    email = _header(ctx, svc.s.mcp_user_header)
    if not email:
        log.warning("jeton délégué %s sans en-tête %s : aucun document visible", at.client_id, svc.s.mcp_user_header)
        return []
    try:
        uid = svc.nc.user_by_email(email)
        if uid is None:
            log.warning("jeton délégué %s : aucun compte Nextcloud unique pour %s", at.client_id, email)
            return []
        return list(svc.nc.user_groups(uid))
    except Exception as e:  # Nextcloud injoignable : refuser plutôt qu'ouvrir
        log.warning("jeton délégué %s : groupes de %s introuvables (%s)", at.client_id, email, e)
        return []


def budget(results: list[dict], max_chars: int) -> list[dict]:
    """Garde les extraits les mieux classés tant que leur texte tient dans le budget ; le dernier est
    tronqué plutôt qu'omis. Évite qu'un client dépasse le contexte du modèle local en empilant les résultats."""
    out, left = [], max_chars
    for r in results:
        if left < 200:
            break
        text = r["text"]
        if len(text) > left:
            text = text[:left].rsplit(" ", 1)[0] + " […]"
        out.append({**r, "text": text})
        left -= len(text)
    return out


def citation(name: str, label: str, link: str) -> str:
    """Lien Markdown prêt à recopier : [Document, p. 3](https://…/f/123). Sans lien : texte seul."""
    text = f"{name}, {label}".replace("[", "(").replace("]", ")")
    return f"[{text}]({link})" if link.startswith(("https://", "http://")) else text


_SOURCE_LINE = re.compile(r"^\[(\d+)\] (.+?) — (https?://\S+)$", re.M)


def markdown_sources(text: str) -> str:
    """Liste « Sources » de ask : « [1] Doc, p. 3 — https://… » devient « [1] [Doc, p. 3](https://…) »,
    cliquable dans Open WebUI (et recopié tel quel par le modèle)."""
    return _SOURCE_LINE.sub(lambda m: f"[{m[1]}] [{m[2].replace('[', '(').replace(']', ')')}]({m[3]})", text)


def _caller_memory() -> str:
    at = get_access_token()
    return str((at.claims or {}).get("memoire", "")) if at is not None else ""


NO_MEMORY = "Mémoire indisponible pour ce jeton (aucune personne associée, ou mémoire désactivée)."


def memory_for(svc: Services, mxid: str):
    """(service de mémoire, uid) de la personne liée au jeton, ou None."""
    if not mxid or svc.memory is None:
        return None
    from .matrixbot import UserResolver

    uid = UserResolver(svc.s.matrix_server_name, svc.s.matrix_user_map_file).uid(mxid)
    if uid is None or not svc.memory.enabled_for(svc.groups_for_user(uid)):
        return None
    return svc.memory, uid


def build_mcp(services: Services | None = None) -> MCPServer:
    svc = services or get_services()
    base = svc.s.public_base_url.rstrip("/")
    mcp = MCPServer(
        name="palmbeach-kb",
        instructions=(
            "Base de connaissances technique du Palm Beach (plans, schémas, documentation des "
            "équipements). Utilise search_documents pour obtenir des extraits sourcés, ou ask "
            "pour une réponse rédigée avec citations. Cite toujours le document et la page, en "
            "recopiant tel quel le lien Markdown fourni (champ citation, ou liste Sources de ask) : "
            "c'est un lien cliquable vers le document dans Nextcloud. Ne le raccourcis pas."
        ),
        token_verifier=YamlTokenVerifier(svc.s.mcp_tokens_file),
        auth=AuthSettings(issuer_url=base, resource_server_url=f"{base}/mcp", required_scopes=["kb"],
                          validate_token_resource=False),  # jetons opaques, sans audience
    )

    @mcp.tool()
    def search_documents(query: str, ctx: Context, limit: int = 8) -> list[dict]:
        """Recherche sémantique dans la base de connaissances. Renvoie des extraits avec
        document, page, lien Nextcloud et score. Limité aux documents autorisés pour ce client.
        Pour citer un extrait, recopier tel quel son champ `citation` (lien Markdown cliquable).
        Les mots de passe, codes et clés sont masqués : consulter le document source."""
        from .claude import redact

        groups = svc.acl().effective(caller_groups(svc, ctx))
        from .answer import query_vector

        vec = query_vector(svc.embedder, query)
        hits = svc.store.search(vec, groups, max(1, min(limit, svc.s.mcp_max_results)))
        return budget([
            {"document": h.name, "path": h.path, "page": h.page, "link": h.link,
             "citation": citation(h.name, h.label, h.link),
             "ocr": h.method == "ocr", "score": round(h.score, 4), "text": redact(h.text)[0]}
            for h in hits
        ], svc.s.mcp_max_chars)

    @mcp.tool()
    def ask(question: str, ctx: Context) -> str:
        """Pose une question ; la réponse est rédigée par le modèle local à partir des seuls
        documents autorisés, avec citations [n] et liste des sources."""
        return markdown_sources(svc.ask(question, svc.acl().effective(caller_groups(svc, ctx))).text)

    @mcp.tool()
    def list_contradictions(ctx: Context) -> list[dict]:
        """Contradictions ouvertes entre documents (ou écarts avec une fiche validée), limitées
        aux documents autorisés pour ce client."""
        import json as _json

        if svc.facts is None:
            return []
        allowed = set(svc.acl().effective(caller_groups(svc, ctx)))
        visible = (svc.facts.visible_contradiction(c, allowed) for c in svc.facts.contradictions())
        return [{"equipement": c["entity"], "attribut": c["attribute"],
                 "type": c["kind"], "depuis": c["first_seen"][:10], "versions": _json.loads(c["detail"])}
                for c in visible if c is not None]

    @mcp.tool()
    def memoire_rappel(question: str) -> str:
        """Ce que l'on sait de la personne liée à ce jeton, utile pour cette question (préférences,
        périmètre, équipements suivis). Ce n'est pas une source documentaire : ne pas le citer."""
        found = memory_for(svc, _caller_memory())
        if found is None:
            return NO_MEMORY
        mem, uid = found
        mxid = _caller_memory()
        note = mem.load(mxid, uid)
        if note is None or not note.exists:
            return "(rien de connu sur cette personne)"
        return mem.context_of(note, mem.recall(note, question)) or "(rien de pertinent)"

    @mcp.tool()
    def memoire_retenir(texte: str) -> str:
        """Note durablement un fait sur la personne liée à ce jeton (jamais un extrait de document)."""
        found = memory_for(svc, _caller_memory())
        if found is None:
            return NO_MEMORY
        return found[0].command(_caller_memory(), found[1], "retiens que " + texte) or ""

    @mcp.tool()
    def memoire_lire() -> str:
        """Tout ce qui est mémorisé sur la personne liée à ce jeton."""
        found = memory_for(svc, _caller_memory())
        if found is None:
            return NO_MEMORY
        return found[0].command(_caller_memory(), found[1], "ma mémoire") or ""

    @mcp.tool()
    def memoire_oublier(texte: str) -> str:
        """Efface les souvenirs qui contiennent ce texte (« tout » : efface toute la mémoire)."""
        found = memory_for(svc, _caller_memory())
        if found is None:
            return NO_MEMORY
        cmd = "oublie tout" if texte.strip().lower() == "tout" else "oublie " + texte
        return found[0].command(_caller_memory(), found[1], cmd) or ""

    return mcp
