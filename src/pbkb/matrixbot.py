"""Bot Matrix « Atlas » pour le chat PBCAN (Element / Synapse).

- Répond en message privé, et dans les salons quand on le mentionne.
- Gère le chiffrement de bout en bout (matrix-nio + vodozemac) : les messages privés Element
  sont chiffrés par défaut.
- Identifie la personne par son identifiant Matrix. Les comptes du chat étant créés par la
  connexion Nextcloud (OIDC), la partie locale (@jdupont:matrix.pbcannes.org → jdupont) est
  l'identifiant Nextcloud ; un fichier de correspondance permet de traiter les exceptions.
- N'accepte que les utilisateurs du serveur du Palm Beach (pas de comptes fédérés).
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import markdown as md
import yaml

log = logging.getLogger("pbkb.matrix")

HELP = ("Bonjour, je suis Atlas, l'assistant technique du Palm Beach. Posez-moi une question sur "
        "les plans, les équipements ou la documentation ; je réponds uniquement avec les documents "
        "auxquels vous avez accès, en citant mes sources.\n\nDans un salon, mentionnez-moi : j'y réponds avec les "
        "seuls documents que tous ses membres peuvent lire ; "
        "en message privé, écrivez simplement votre question.\n\n"
        "« État de l'index » : nombre de documents que vous pouvez interroger, et indexation en cours ou terminée.\n"
        "« Résume la base » ou « que contient le dossier … ? » : aperçu des thèmes couverts, d'après les titres.\n"
        "« pistes : … » devant une question : en plus de la réponse exacte, les éléments approchants (cas voisins, "
        "documents comparables), sourcés et à vérifier.")
HELP_ROOM_MEMORY = ("\n\nMémoire du salon : chaque salon (et chaque fil) a sa propre mémoire, partagée par ses "
                    "membres, et lit celle des espaces au-dessus. « retiens que… » (ou « note que… », « n'oublie pas "
                    "que… », « peux-tu te rappeler que… ») la complète, « retiens pour "
                    "l'espace que… » complète celle de l'espace, « mémoire du salon » la montre, « oublie… » l'efface. "
                    "Votre mémoire personnelle ne sert qu'en message privé avec moi.")
HELP_MEMORY = ("\n\nMémoire : je retiens ce que vous me dites de vous (rôle, sites, équipements suivis, "
               "préférences), jamais le contenu des documents. « retiens que… », « note que… » ou « n'oublie pas "
               "que… » pour me confier quelque chose, "
               "« ma mémoire » pour tout relire, « oublie… » ou « oublie tout » pour l'effacer, "
               "« n'apprends plus » pour arrêter l'apprentissage, « nouveau sujet » pour changer de conversation. "
               "Votre note n'est partagée qu'avec vous dans Nextcloud, où vous pouvez la corriger.")
REFUSED = "Désolé, je ne réponds qu'aux comptes du Palm Beach."
RELAY_UNKNOWN = ("Je ne réponds à un autre assistant que dans un salon, pour la question d'une personne du "
                 "Palm Beach : je ne sais pas pour qui est cette demande.")
INDEX_STATUS_RE = re.compile(r"^\s*(?:[ée]tat|statut|avancement)\s+(?:de\s+(?:l['’]\s*|la\s+)?)?(?:index(?:ation)?|base)\b.*$"
                             r"|^\s*(?:index|indexation)\s*\??\s*$", re.I)
PISTES_RE = re.compile(r"^\s*pistes?\s*[:,]\s*", re.I)
ERROR = "Une erreur technique m'empêche de répondre pour le moment. L'incident a été enregistré : réessayez plus tard."
ERROR_ALERTED = ("Une erreur technique m'empêche de répondre pour le moment. AIC Informatique a été alerté "
                 "automatiquement : réessayez plus tard.")
MODEL_UNAVAILABLE = ("Le modèle d'IA ne répond pas pour le moment (serveur de modèles indisponible ou en cours de "
                     "démarrage). Réessayez dans quelques minutes.")
MODEL_TOO_LONG = ("Votre question demande plus de contexte que le modèle ne peut en traiter. "
                  "Reformulez-la plus précisément (un équipement, un local, un document).")
UNDECRYPTABLE = ("Je n'arrive pas à déchiffrer votre message. Fermez et rouvrez la conversation, "
                 "ou renvoyez votre question ; si le problème persiste, prévenez AIC Informatique.")


# ---------------------------------------------------------------------------- logique pure

@dataclass
class Incoming:
    room_id: str
    event_id: str
    sender: str
    body: str
    is_direct: bool  # salon à deux (message privé)
    mentions: list[str]  # m.mentions.user_ids
    thread_root: str | None = None
    room_name: str = ""
    spaces: list[tuple[str, str]] = field(default_factory=list)  # espaces parents (id, nom), du plus proche au plus haut
    # Membres du salon (présents et invités) : la réponse n'utilise que les documents lisibles par
    # chacun d'eux. None = inconnus (seuls les droits du demandeur s'appliquent).
    members: list[str] | None = None
    member_names: dict[str, str] = field(default_factory=dict)  # nom affiché de chaque membre
    reply_to: str | None = None  # événement cité (m.in_reply_to)
    # Question relayée par un bot (PBKB_MATRIX_RELAY_BOTS) : auteur du message d'origine (racine du fil
    # ou message cité), relevé par le client Matrix. None = inconnu.
    requester: str | None = None


class UserResolver:
    """@localpart:serveur → identifiant Nextcloud.

    Ordre : exceptions manuelles (map_file), puis correspondances relevées dans Synapse
    (même nom avec le suffixe .synapse.yaml, écrit par deploy/sync-matrix-users.sh : le
    « sub » OIDC de chaque compte créé par la connexion Nextcloud, c'est-à-dire l'identifiant
    interne Nextcloud, objectGUID pour les comptes AD), puis les comptes WhatsApp du pont
    (suffixe .whatsapp.yaml, écrit par deploy/sync-whatsapp-users.sh), puis la partie locale du
    compte Matrix.
    """

    def __init__(self, server_name: str, map_file: str | None = None):
        self.server_name = server_name
        self.map_file = Path(map_file) if map_file else None
        self.synced_file = self.map_file.with_suffix(".synapse.yaml") if self.map_file else None
        self.whatsapp_file = self.map_file.with_suffix(".whatsapp.yaml") if self.map_file else None
        self._cache: dict[Path, tuple[float, dict[str, str]]] = {}

    def _load(self, f: Path | None) -> dict[str, str]:
        if not f or not f.exists():
            return {}
        mtime = f.stat().st_mtime
        hit = self._cache.get(f)
        if hit and hit[0] == mtime:
            return hit[1]
        data = {str(k): str(v) for k, v in (yaml.safe_load(f.read_text("utf-8")) or {}).items()}
        self._cache[f] = (mtime, data)
        return data

    def _overrides(self) -> dict[str, str]:
        return {**self._load(self.whatsapp_file), **self._load(self.synced_file), **self._load(self.map_file)}

    def uid(self, mxid: str) -> str | None:
        over = self._overrides()
        if mxid in over:
            return over[mxid]
        m = re.fullmatch(r"@([^:]+):(.+)", mxid)
        if not m or m.group(2) != self.server_name:
            return None
        return m.group(1)


def addressed_text(msg: Incoming, bot_id: str, bot_names: list[str]) -> str | None:
    """Texte de la question si le message s'adresse au bot, sinon None."""
    body = msg.body.strip()
    # retire la citation d'une réponse (« > <@x> … » puis ligne vide)
    if body.startswith("> "):
        parts = body.split("\n\n", 1)
        body = parts[1] if len(parts) == 2 else ""
    names = [bot_id, bot_id.split(":")[0].lstrip("@")] + bot_names
    pattern = r"^\s*@?(?:" + "|".join(re.escape(n) for n in names if n) + r")\b[\s:,]*"
    mentioned = bot_id in msg.mentions or re.search(pattern, body, re.I) is not None
    if not (msg.is_direct or mentioned):
        return None
    return re.sub(pattern, "", body, flags=re.I).strip()


class Folded(str):
    """Réponse affichée repliée : une phrase « En bref » visible, le reste dans un bloc à déplier
    (Element). Le texte complet reste dans `body` (lu par l'Assistant IA, et par WhatsApp qui coupe
    lui-même les longs messages)."""

    brief: str = ""
    rest: str = ""


_BRIEF_RE = re.compile(r"^\s*(?:\*\*|_)?\s*en\s+bref\s*(?:\*\*|_)?\s*[:：]\s*(?:\*\*)?\s*(.+?)\s*$", re.I | re.M)


def fold(text: str) -> Folded:
    """Sépare la ligne « En bref : … » du reste ; sans elle, prend la première phrase du texte."""
    m = _BRIEF_RE.search(text)
    if m and m.start() < 400:  # tout en tête (après un éventuel « Compris : … »)
        brief, rest = m.group(1).strip(" *_"), (text[:m.start()] + text[m.end():]).strip()
    else:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        s = re.match(r"(.{1,220}?[.!?])(?:\s|$)", first)
        brief, rest = (s.group(1) if s else first[:220]), text
    out = Folded(f"Atlas — en bref : {brief}\n\n{rest}")
    out.brief, out.rest = brief, rest
    return out


def _html(text: str) -> str:
    return md.markdown(html.escape(text, quote=False), extensions=["nl2br", "sane_lists"])


def render(text: str, reply_to: Incoming | None = None) -> dict:
    """Contenu m.room.message en Markdown → HTML, en réponse au message reçu (si fourni)."""
    if isinstance(text, Folded) and text.rest:
        formatted = (f"<p><strong>Atlas — en bref :</strong> {html.escape(text.brief, quote=False)}</p>"
                     f"<details><summary>Détail et sources</summary>{_html(text.rest)}</details>")
    else:
        formatted = _html(text)
    content = {
        "msgtype": "m.text",
        "body": str(text),
        "format": "org.matrix.custom.html",
        "formatted_body": formatted,
    }
    if reply_to is None:
        return content
    if reply_to.thread_root:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": reply_to.thread_root,
                                   "is_falling_back": False,
                                   "m.in_reply_to": {"event_id": reply_to.event_id}}
    else:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to.event_id}}
    content["m.mentions"] = {"user_ids": [reply_to.sender]}
    return content


class Brain:
    """Décide quoi répondre. Indépendant de la bibliothèque Matrix (testable)."""

    def __init__(self, bot_id: str, bot_names: list[str], resolver: UserResolver,
                 groups_for_user: Callable[[str], list[str]],
                 ask: Callable[..., str], memory=None, index_status: Callable[[list[str]], str] | None = None,
                 alert: Callable[[str, str], None] | None = None, ignored_members: list[str] = (),
                 groups_ttl: float = 300, relay_bots: list[str] = (), relay_max_per_hour: int = 3):
        self.bot_id, self.bot_names, self.resolver = bot_id, bot_names, resolver
        self.ignored_members = set(ignored_members)  # autres bots, comptes techniques sans droits
        self.groups_ttl = groups_ttl
        self._groups_cache: dict[str, tuple[float, list[str]]] = {}
        self.groups_for_user, self.ask, self.memory = groups_for_user, ask, memory
        self.index_status = index_status
        self.alert = alert  # alert(clé, texte) : alerte d'exploitation (salon de supervision)
        self.relay_bots = set(relay_bots)
        self.relay_max_per_hour = relay_max_per_hour
        self._relays: dict[str, list[float]] = {}  # fil → heures des derniers relais (anti-boucle)
        self._human_at: dict[str, float] = {}  # fil → heure du dernier message d'une personne

    def reply(self, msg: Incoming, notify: Callable[[str], None] | None = None) -> str | None:
        if msg.sender == self.bot_id:
            return None
        question = addressed_text(msg, self.bot_id, self.bot_names)
        if question is None:
            return None
        if msg.sender in self.relay_bots:
            question = self._relay_question(msg)
            if question is None:
                log.info("message de %s commençant par le nom d'Atlas sans « Atlas, » : ignoré", msg.sender)
                return None
            return self._relay(msg, question, notify)
        uid = self.resolver.uid(msg.sender)
        if uid is None:
            return REFUSED
        m = PISTES_RE.match(question)
        if m and m.end() < len(question):  # « Atlas, pistes : … » : réponse exacte + pistes approchantes
            kw = {"pistes": True}
            question = question[m.end():].strip()
        else:
            kw = {}
        if not question or question.lower() in {"aide", "help", "?", "bonjour"}:
            if self.memory is not None and not msg.is_direct:
                return HELP + HELP_ROOM_MEMORY
            try:
                with_memory = self.memory is not None and self.memory.enabled_for(self.groups_for_user(uid))
            except Exception:
                with_memory = False
            return HELP + (HELP_MEMORY if with_memory else "")
        try:
            groups = self.groups_for_user(uid)
            if not msg.is_direct:  # salon : réponse lue par tous ses membres → leurs droits communs
                groups = self._audience(msg, groups)
            if self.index_status is not None and INDEX_STATUS_RE.match(question):
                return self.index_status(groups)
            log.info("question de %s (%s, groupes %s)", msg.sender, uid, groups)
            if self.memory is None or not groups:
                return self.ask(question, groups, uid, notify, **kw)
            mem = self.memory
            if msg.is_direct:  # message privé : mémoire personnelle (si son groupe y a droit)
                chain = self._memory(lambda: [mem.person(msg.sender, uid)] if mem.enabled_for(groups) else None)
                conv, conv_groups = msg.room_id, groups
            else:  # salon : mémoire du fil / du salon, puis celles des espaces parents ; jamais la personnelle
                chain = self._memory(lambda: self._room_chain(msg))
                conv, conv_groups = (chain[0].key if chain else ""), []
            if not chain:
                return self.ask(question, groups, uid, notify, **kw)
            done = self._memory(lambda: (mem.command_for(chain[0], question) if msg.is_direct
                                         else mem.scoped_command(chain, question)))
            if done:
                return done
            standalone, context = self._memory(lambda: mem.prepare_for(chain, conv, conv_groups, question),
                                               (question, ""))
            text = self.ask(standalone, groups, uid, notify, user_context=context, **kw)
            self._memory(lambda: mem.record_for(chain[0], conv, conv_groups, standalone))
            if hasattr(mem, "learn_for"):  # en arrière-plan, à partir du seul message adressé à Atlas
                self._memory(lambda: mem.learn_for(chain[0], question))
            if standalone != question:
                text = f"_Compris : « {standalone} »_\n\n{text}"
            return text
        except Exception as e:
            log.exception("échec de la réponse à %s", msg.event_id)
            return self._error_reply(e, msg)

    def is_relay_bot(self, mxid: str) -> bool:
        return mxid in self.relay_bots

    @staticmethod
    def _thread_key(msg: Incoming, own: bool) -> str:
        """Fil d'un message : sa racine ; pour un message hors fil, lui-même (own) ou le message cité."""
        return f"{msg.room_id}|{msg.thread_root or (msg.event_id if own else (msg.reply_to or msg.event_id))}"

    def note_message(self, msg: Incoming) -> None:
        """Appelé pour chaque message du salon, adressé à Atlas ou non : retient quand une personne a
        écrit dans un fil, pour n'accepter qu'une question relayée par message de sa part."""
        if not self.relay_bots or msg.sender == self.bot_id or msg.sender in self.relay_bots \
                or msg.sender in self.ignored_members:
            return
        self._human_at[self._thread_key(msg, own=True)] = time.monotonic()

    def _relay_question(self, msg: Incoming) -> str | None:
        """Question relayée : uniquement « Atlas, … » ou « Atlas : … » en tête du message (une phrase
        comme « Atlas confirme… » n'est pas une question)."""
        body = msg.body.strip()
        if body.startswith("> "):
            parts = body.split("\n\n", 1)
            body = parts[1] if len(parts) == 2 else ""
        names = [self.bot_id, self.bot_id.split(":")[0].lstrip("@")] + self.bot_names
        m = re.match(r"^\s*@?(?:" + "|".join(re.escape(n) for n in names if n) + r")\s*[,:]\s*", body, re.I)
        return body[m.end():].strip() if m else None

    def _relay(self, msg: Incoming, question: str, notify) -> str | None:
        """Question posée par un autre bot pour la personne qui l'a sollicité. Toujours dans un salon :
        les documents sont ceux que tous ses membres peuvent lire (demandeur compris), jamais plus ; pas
        de mémoire ; un nombre limité de relais par fil, pour qu'aucune boucle entre bots ne s'installe."""
        if msg.is_direct or msg.members is None:
            return None  # conversation privée avec un bot : personne pour qui répondre
        key = self._thread_key(msg, own=False)
        now = time.monotonic()
        recent = [t for t in self._relays.get(key, []) if now - t < 3600]
        if recent and self._human_at.get(key, 0) < recent[-1]:
            log.warning("relais de %s ignoré : déjà une question pour ce message, la personne n'a pas réécrit",
                        msg.sender)
            return None
        if len(recent) >= self.relay_max_per_hour:
            log.warning("relais de %s ignoré : %d relais dans ce fil depuis une heure", msg.sender, len(recent))
            return None
        self._relays[key] = recent + [now]
        who = msg.requester
        bad = (not who or who == self.bot_id or who in self.relay_bots or who in self.ignored_members
               or who not in msg.members)
        uid = None if bad else self.resolver.uid(who)
        if uid is None:
            log.warning("relais de %s refusé : demandeur inconnu (%s)", msg.sender, who)
            return RELAY_UNKNOWN
        if not question or question.lower() in {"aide", "help", "?", "bonjour"}:
            return None
        try:
            groups = self._audience(msg, self.groups_for_user(uid))
            log.info("question relayée par %s pour %s (%s, groupes %s)", msg.sender, who, uid, groups)
            text = self.ask(question, groups, uid, notify, pistes=True)  # l'Assistant IA nourrit une réflexion
            return fold(text) if text else text
        except Exception as e:
            log.exception("échec de la réponse relayée %s", msg.event_id)
            return self._error_reply(e, msg)

    def _error_reply(self, e: Exception, msg: Incoming) -> str:
        """Message adapté à la cause, et alerte d'exploitation (sans le texte de la question)."""
        from .claude import redact
        from .models import ModelError

        kind = e.kind if isinstance(e, ModelError) else type(e).__name__
        alerted = False
        if self.alert is not None:
            detail = redact(str(e))[0][:200]
            try:
                self.alert(kind, f"⚠️ Atlas : échec d'une réponse ({kind}) pour {msg.sender}. Détail : {detail}")
                alerted = True
            except Exception:
                log.exception("alerte d'exploitation impossible")
        if isinstance(e, ModelError) and e.kind == "unavailable":
            return MODEL_UNAVAILABLE
        if isinstance(e, ModelError) and e.kind == "too_long":
            return MODEL_TOO_LONG
        return ERROR_ALERTED if alerted else ERROR

    def _member_groups(self, mxid: str) -> list[str]:
        """Groupes d'un autre membre du salon (gardés quelques minutes) ; [] si inconnu ou en erreur :
        un membre dont on ignore les droits n'a droit à rien."""
        uid = self.resolver.uid(mxid)
        if uid is None:
            return []
        hit = self._groups_cache.get(uid)
        if hit and time.monotonic() - hit[0] < self.groups_ttl:
            return hit[1]
        try:
            groups = list(self.groups_for_user(uid))
        except Exception:
            log.exception("groupes de %s illisibles : traité comme sans droits", mxid)
            return []
        self._groups_cache[uid] = (time.monotonic(), groups)
        return groups

    def _audience(self, msg: Incoming, groups: list[str]):
        from .acl import Audience

        if msg.members is None:
            return groups
        others = [m for m in dict.fromkeys(msg.members)
                  if m not in (msg.sender, self.bot_id) and m not in self.ignored_members]
        names = [msg.member_names.get(m) or m.split(":")[0].lstrip("@") for m in others]
        return Audience(groups, [self._member_groups(m) for m in others], names)

    def _room_chain(self, msg: Incoming) -> list:
        name = msg.room_name or msg.room_id
        chain = []
        if msg.thread_root:
            chain.append(self.memory.scope("fil", f"{msg.room_id}|{msg.thread_root}", f"{name} – fil"))
        chain.append(self.memory.scope("salon", msg.room_id, name))
        chain += [self.memory.scope("espace", sid, sname or sid) for sid, sname in msg.spaces]
        return chain

    @staticmethod
    def _memory(fn, default=None):
        """La mémoire ne doit jamais empêcher de répondre."""
        try:
            return fn()
        except Exception:
            log.exception("mémoire indisponible")
            return default


# ------------------------------------------------------------------------- client matrix-nio

class MatrixBot:
    def __init__(self, homeserver: str, user_id: str, password: str, store_path: str, brain: Brain,
                 device_name: str = "Atlas (base de connaissances)", allowed_inviter_server: str | None = None,
                 access_token: str = "", summary_room: str = "", summary_dir: str = "data/resumes",
                 alert_room: str = "", alert_every: float = 900, display_name: str = ""):
        from nio import AsyncClient, AsyncClientConfig

        self.store = Path(store_path)
        self.store.mkdir(parents=True, exist_ok=True)
        self.creds_file = self.store / "credentials.json"
        self.password = password
        self.access_token = access_token
        self.summary_room = summary_room
        self.alert_room = alert_room
        self.alert_every = alert_every
        self._last_alert: dict[str, float] = {}
        self._state_cache: dict[str, tuple[float, list[dict]]] = {}
        self.summary_file = Path(summary_dir) / "a_publier.md"
        self.device_name = device_name
        self.display_name = display_name
        self.brain = brain
        self.allowed_server = allowed_inviter_server
        self.client = AsyncClient(
            homeserver, user_id, store_path=str(self.store),
            config=AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True,
                                     max_limit_exceeded=0, max_timeouts=0),
        )

    async def login(self) -> None:
        c = json.loads(self.creds_file.read_text()) if self.creds_file.exists() else None
        if c and c.get("user_id") != self.client.user:
            # Changement de compte (ex. @hermes → @atlas) : l'ancienne session est mise de côté,
            # ses clés de chiffrement restent dans le magasin (fichiers propres à chaque compte).
            log.warning("session enregistrée pour %s, compte configuré %s : nouvelle connexion",
                        c.get("user_id"), self.client.user)
            self.creds_file.rename(self.creds_file.with_name(f"credentials-{c.get('user_id', 'ancien')}.json"))
            c = None
        if c:
            self.client.restore_login(c["user_id"], c["device_id"], c["access_token"])
            if await self._session_valid():
                log.info("session Matrix restaurée (%s, appareil %s)", c["user_id"], c["device_id"])
                return
            # Session révoquée (compte désactivé, mot de passe réinitialisé…) : nouvelle connexion
            log.warning("session enregistrée refusée par le serveur : nouvelle connexion")
            self.creds_file.rename(self.creds_file.with_name("credentials-revoque.json"))
            self.client.access_token = ""
        if self.access_token:
            from nio import WhoamiResponse

            self.client.access_token = self.access_token
            who = await self.client.whoami()
            if not isinstance(who, WhoamiResponse) or not who.device_id:
                raise RuntimeError(f"jeton Matrix invalide : {who}")
            creds = {"user_id": who.user_id, "device_id": who.device_id, "access_token": self.access_token}
        else:
            resp = await self._login_with_retry()
            creds = {"user_id": resp.user_id, "device_id": resp.device_id, "access_token": resp.access_token}
        self.client.restore_login(creds["user_id"], creds["device_id"], creds["access_token"])
        self.creds_file.write_text(json.dumps(creds))
        self.creds_file.chmod(0o600)
        log.info("connecté à Matrix (%s, appareil %s)", creds["user_id"], creds["device_id"])

    async def _session_valid(self) -> bool:
        """Faux seulement si le serveur refuse explicitement le jeton (une panne réseau ne compte pas)."""
        from nio import WhoamiError

        who = await self.client.whoami()
        return not (isinstance(who, WhoamiError) and who.status_code in ("M_UNKNOWN_TOKEN", "M_FORBIDDEN"))

    async def _login_with_retry(self, attempts: int = 5, forbidden_pause: float = 900):
        """Connexion par mot de passe. Si Synapse demande d'attendre (M_LIMIT_EXCEEDED), on attend le
        délai indiqué au lieu de planter : un redémarrage en boucle prolongerait le blocage. Un mot de
        passe refusé met le bot en pause avant d'abandonner, pour la même raison."""
        from nio import LoginResponse

        for _ in range(attempts):
            resp = await self.client.login(self.password, device_name=self.device_name)
            if isinstance(resp, LoginResponse):
                return resp
            code = getattr(resp, "status_code", "")
            if code == "M_LIMIT_EXCEEDED":
                wait = (getattr(resp, "retry_after_ms", None) or 60_000) / 1000 + 5
                log.warning("connexion Matrix limitée par le serveur : nouvel essai dans %.0f s", wait)
                await asyncio.sleep(wait)
                continue
            if code == "M_FORBIDDEN":
                log.error("connexion Matrix refusée pour %s : identifiant ou mot de passe incorrect "
                          "(PBKB_MATRIX_PASSWORD). Pause de %.0f min avant arrêt.", self.client.user,
                          forbidden_pause / 60)
                await asyncio.sleep(forbidden_pause)
            raise RuntimeError(f"connexion Matrix refusée : {resp}")
        raise RuntimeError("connexion Matrix impossible : serveur toujours limité")

    def _incoming(self, room, event) -> Incoming:
        rel = (event.source.get("content", {}) or {}).get("m.relates_to") or {}
        mentions = ((event.source.get("content", {}) or {}).get("m.mentions") or {}).get("user_ids", [])
        return Incoming(room_id=room.room_id, event_id=event.event_id, sender=event.sender,
                        body=event.body or "", is_direct=room.member_count <= 2, mentions=list(mentions),
                        thread_root=rel.get("event_id") if rel.get("rel_type") == "m.thread" else None,
                        reply_to=(rel.get("m.in_reply_to") or {}).get("event_id"),
                        room_name=getattr(room, "display_name", "") or "",
                        members=list(getattr(room, "users", {}) or {}) + list(getattr(room, "invited_users", {}) or {}),
                        member_names={m: getattr(u, "display_name", "") or "" for m, u in
                                      {**(getattr(room, "invited_users", {}) or {}),
                                       **(getattr(room, "users", {}) or {})}.items()})

    async def _state(self, room_id: str) -> list[dict]:
        """État d'un salon (événements bruts), gardé 10 minutes."""
        hit = self._state_cache.get(room_id)
        if hit and time.monotonic() - hit[0] < 600:
            return hit[1]
        from nio import RoomGetStateResponse

        r = await self.client.room_get_state(room_id)
        events = r.events if isinstance(r, RoomGetStateResponse) else []
        self._state_cache[room_id] = (time.monotonic(), events)
        return events

    async def spaces_of(self, room_id: str, depth: int = 4) -> list[tuple[str, str]]:
        """Espaces parents (m.space.parent), du plus proche au plus haut : (id, nom)."""
        out: list[tuple[str, str]] = []
        seen, current = {room_id}, room_id
        for _ in range(depth):
            try:
                parents = [e["state_key"] for e in await self._state(current)
                           if e.get("type") == "m.space.parent" and (e.get("content") or {}).get("via")]
            except Exception as e:
                log.warning("espaces parents de %s illisibles : %s", current, e)
                break
            parent = next((p for p in parents if p not in seen), None)
            if parent is None:
                break
            name = ""
            try:
                name = next(((e.get("content") or {}).get("name", "") for e in await self._state(parent)
                             if e.get("type") == "m.room.name"), "")
            except Exception:
                pass
            out.append((parent, name or parent))
            seen.add(parent)
            current = parent
        return out

    async def origin_sender(self, room_id: str, event_id: str | None) -> str | None:
        """Auteur d'un événement (racine du fil ou message cité) ; l'expéditeur est lisible même si le
        contenu est chiffré. None si absent ou illisible."""
        if not event_id:
            return None
        from nio import RoomGetEventResponse

        try:
            r = await self.client.room_get_event(room_id, event_id)
        except Exception as e:
            log.warning("message d'origine %s illisible : %s", event_id, e)
            return None
        return getattr(r.event, "sender", None) if isinstance(r, RoomGetEventResponse) else None

    async def _send(self, room_id: str, content: dict) -> None:
        await self.client.room_send(room_id, "m.room.message", content, ignore_unverified_devices=True)

    async def on_message(self, room, event) -> None:
        msg = self._incoming(room, event)
        self.brain.note_message(msg)
        if msg.sender == self.client.user_id or addressed_text(msg, self.brain.bot_id, self.brain.bot_names) is None:
            return
        if self.brain.is_relay_bot(msg.sender):
            msg.requester = await self.origin_sender(room.room_id, msg.thread_root or msg.reply_to)
        elif not msg.is_direct and self.brain.memory is not None:
            msg.spaces = await self.spaces_of(room.room_id)
        await self.client.room_typing(room.room_id, True, timeout=120_000)
        loop = asyncio.get_running_loop()

        def notify(note: str) -> None:  # appelé depuis le fil de calcul (ex. escalade vers Claude)
            asyncio.run_coroutine_threadsafe(self._send(room.room_id, render(note, msg)), loop).result(30)

        try:
            text = await asyncio.to_thread(self.brain.reply, msg, notify)
        finally:
            await self.client.room_typing(room.room_id, False)
        if text:
            await self._send(room.room_id, render(text, msg))

    async def on_undecryptable(self, room, event) -> None:
        log.warning("message chiffré illisible de %s dans %s", event.sender, room.room_id)
        await self.client.request_room_key(event)
        if room.member_count <= 2:
            await self._send(room.room_id, render(UNDECRYPTABLE, Incoming(
                room.room_id, event.event_id, event.sender, "", True, [])))

    async def on_invite(self, room, event) -> None:
        if event.state_key != self.client.user_id:
            return
        server = event.sender.split(":", 1)[-1]
        if self.allowed_server and server != self.allowed_server:
            log.warning("invitation refusée de %s", event.sender)
            await self.client.room_leave(room.room_id)
            return
        await self.client.join(room.room_id)
        log.info("salon rejoint : %s (invité par %s)", room.room_id, event.sender)

    async def _room_id(self, room: str) -> str:
        """Identifiant d'un salon (alias #… ou !…), en le rejoignant si besoin."""
        from nio import JoinResponse

        if room not in self.client.rooms:
            resp = await self.client.join(room)
            if isinstance(resp, JoinResponse):
                return resp.room_id
        return room

    async def send_alert(self, key: str, text: str) -> None:
        """Alerte dans le salon de supervision, au plus une par type d'erreur toutes les 15 min."""
        now = time.monotonic()
        if not self.alert_room or now - self._last_alert.get(key, -1e9) < self.alert_every:
            return
        self._last_alert[key] = now
        await self._send(await self._room_id(self.alert_room), {"msgtype": "m.notice", "body": text})

    def install_alerts(self, loop) -> None:
        """Branche les alertes du « cerveau » (appelé depuis un fil de calcul) sur la boucle Matrix."""
        if not self.alert_room:
            return

        def alert(key: str, text: str) -> None:
            asyncio.run_coroutine_threadsafe(self.send_alert(key, text), loop).result(30)

        self.brain.alert = alert

    async def post_summaries(self, every: float = 60) -> None:
        """Publie le résumé du matin écrit par l'indexation de nuit (fichier a_publier.md)."""
        from nio import JoinResponse

        while True:
            try:
                if self.summary_room and self.summary_file.exists():
                    room_id = self.summary_room
                    if room_id not in self.client.rooms:
                        resp = await self.client.join(room_id)
                        if isinstance(resp, JoinResponse):
                            room_id = resp.room_id
                    await self._send(room_id, render(self.summary_file.read_text(encoding="utf-8")))
                    self.summary_file.unlink()
                    log.info("résumé du matin publié dans %s", room_id)
            except Exception:
                log.exception("publication du résumé du matin en échec")
            await asyncio.sleep(every)

    async def apply_display_name(self) -> None:
        """Nom affiché dans Element (profil Matrix), mis à jour seulement s'il diffère."""
        if not self.display_name:
            return
        try:
            from nio import ProfileGetDisplayNameResponse

            current = await self.client.get_displayname(self.client.user_id)
            if isinstance(current, ProfileGetDisplayNameResponse) and current.displayname == self.display_name:
                return
            await self.client.set_displayname(self.display_name)
            log.info("nom affiché : %s", self.display_name)
        except Exception:
            log.exception("nom affiché non appliqué")

    async def run(self) -> None:
        from nio import InviteMemberEvent, MegolmEvent, RoomMessageText

        await self.login()
        await self.apply_display_name()
        if self.client.should_upload_keys:
            await self.client.keys_upload()
        # Première synchronisation sans traiter l'historique (pas de réponses aux vieux messages)
        await self.client.sync(timeout=30_000, full_state=True)
        for room_id in list(self.client.invited_rooms):
            await self.client.join(room_id)
        self.client.add_event_callback(self.on_message, RoomMessageText)
        self.client.add_event_callback(self.on_undecryptable, MegolmEvent)
        self.client.add_event_callback(self.on_invite, InviteMemberEvent)
        self.install_alerts(asyncio.get_running_loop())
        log.info("bot Matrix prêt (%s)", self.client.user_id)
        poster = asyncio.create_task(self.post_summaries())
        try:
            await self.client.sync_forever(timeout=30_000, full_state=True, loop_sleep_time=500)
        finally:
            poster.cancel()

    async def close(self) -> None:
        await self.client.close()


def run_bot(services) -> None:
    s = services.s
    resolver = UserResolver(s.matrix_server_name, s.matrix_user_map_file)
    brain = Brain(s.matrix_user_id, [n.strip() for n in s.matrix_bot_names.split(",") if n.strip()],
                  resolver, services.groups_for_user,
                  lambda q, g, uid, notify, user_context="", pistes=False:
                      services.ask(q, g, uid, notify, user_context, pistes).text,
                  memory=services.memory, index_status=services.index_status,
                  ignored_members=[m.strip() for m in s.matrix_room_ignored_members.split(",") if m.strip()],
                  relay_bots=[m.strip() for m in s.matrix_relay_bots.split(",") if m.strip()],
                  relay_max_per_hour=s.matrix_relay_max_per_hour)
    bot = MatrixBot(s.matrix_homeserver, s.matrix_user_id, s.matrix_password, s.matrix_store_path,
                    brain, allowed_inviter_server=s.matrix_server_name, access_token=s.matrix_access_token,
                    summary_room=s.summary_room, summary_dir=s.summary_dir, alert_room=s.alert_room,
                    display_name=s.matrix_display_name)

    async def main():
        try:
            await bot.run()
        finally:
            await bot.close()

    asyncio.run(main())
