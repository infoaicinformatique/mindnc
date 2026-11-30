"""Mémoire par utilisateur : une note Markdown par personne, lisible dans Nextcloud ou Obsidian.

La note vit dans l'espace du compte de service (PBKB_MEMORY_DIR) et n'est partagée qu'avec la
personne concernée. Elle contient deux parties :

- « À retenir » : uniquement ce que la personne a demandé de mémoriser (« Hermès, retiens que… ») ;
- « Conversation en cours » : ses dernières questions, reformulées, oubliées après
  PBKB_MEMORY_TTL_MINUTES d'inactivité, propres à un salon, effacées si ses groupes changent.

La note ne contient JAMAIS d'extrait de document ni de réponse : elle sert à comprendre la
question (« et pour le Riviera ? »), pas à répondre. La réponse reste construite uniquement à
partir des documents autorisés, recherchés à nouveau à chaque question.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Protocol

import yaml

log = logging.getLogger("pbkb.memory")

MAX_ITEM_CHARS = 300
MAX_RETENIR = 30
MAX_CONVERSATION = 5

H_RETENIR = "## À retenir"
H_CONVERSATION = "## Conversation en cours"

REFORMULATE = """Tu reformules la DERNIÈRE question d'un utilisateur en une question autonome, compréhensible
sans l'historique, en t'appuyant sur ses questions précédentes et sur ce qu'il a demandé de retenir.
Règles : n'ajoute aucune information qui n'est ni dans l'historique ni dans la question ; ne réponds pas à
la question ; si elle est déjà autonome, recopie-la telle quelle. Réponds uniquement par la question."""


class Backend(Protocol):
    def read_text(self, path: str) -> str | None: ...
    def upload(self, path: str, data: bytes) -> None: ...
    def mkdir(self, path: str) -> None: ...
    def share_with_user(self, path: str, uid: str, permissions: int = 1) -> None: ...


@dataclass
class Note:
    uid: str
    user: str
    retenir: list[str] = field(default_factory=list)
    conversation: list[str] = field(default_factory=list)
    room: str = ""
    conversation_at: dt.datetime | None = None
    groups_hash: str = ""
    exists: bool = False


def groups_hash(groups: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(groups)).encode()).hexdigest()[:12]


def file_name(mxid: str) -> str:
    """@jean.dupont:serveur → jean.dupont.md (nom lisible, unique par compte Matrix)."""
    local = mxid.split(":", 1)[0].lstrip("@").lower()
    safe = re.sub(r"[^a-z0-9._-]", "_", local).strip("._") or "utilisateur"
    return f"{safe}.md"


def _bullets(lines: list[str]) -> list[str]:
    out = []
    for line in lines:
        m = re.match(r"^\s*[-*]\s+(.*\S)\s*$", line)
        if m:
            out.append(m.group(1)[:MAX_ITEM_CHARS])
    return out


def parse(text: str, uid: str, user: str) -> Note | None:
    """Lit une note. None si elle appartient à un autre identifiant (on ne s'en sert pas)."""
    meta: dict = {}
    body = text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if m:
        try:
            meta = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            meta = {}
        body = m.group(2)
    if str(meta.get("uid", uid)) != uid:
        return None
    sections: dict[str, list[str]] = {}
    current = None
    for line in body.splitlines():
        if line.startswith("## "):
            current = line.strip()
            sections[current] = []
        elif current:
            sections[current].append(line)
    at = meta.get("conversation_maj")
    if isinstance(at, str):
        try:
            at = dt.datetime.fromisoformat(at)
        except ValueError:
            at = None
    return Note(uid=uid, user=str(meta.get("utilisateur") or user),
                retenir=_bullets(sections.get(H_RETENIR, []))[:MAX_RETENIR],
                conversation=_bullets(sections.get(H_CONVERSATION, []))[-MAX_CONVERSATION:],
                room=str(meta.get("salon") or ""), conversation_at=at if isinstance(at, dt.datetime) else None,
                groups_hash=str(meta.get("groupes") or ""), exists=True)


def render(note: Note, now: dt.datetime) -> str:
    meta = {"utilisateur": note.user, "uid": note.uid, "mis_a_jour": now.isoformat(timespec="minutes"),
            "salon": note.room, "conversation_maj": note.conversation_at.isoformat(timespec="seconds")
            if note.conversation_at else "", "groupes": note.groups_hash}
    lines = ["---", yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip(), "---", "",
             f"# Mémoire d'Hermès : {note.user}", "",
             "_Cette note n'est partagée qu'avec vous. Vous pouvez la modifier ou l'effacer. Elle ne contient "
             "jamais d'extrait de document. Dites « Hermès, retiens que… » ou « Hermès, oublie… »._", "",
             H_RETENIR, ""]
    lines += [f"- {x}" for x in note.retenir] or ["_(rien pour l'instant)_"]
    lines += ["", H_CONVERSATION, "", f"_Oubliée après une période d'inactivité._", ""]
    lines += [f"- {x}" for x in note.conversation] or ["_(aucune)_"]
    return "\n".join(lines) + "\n"


def _clean(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = text.splitlines()[0].strip() if text else ""
    return text.strip(" «»\"'")[:MAX_ITEM_CHARS]


class MemoryService:
    def __init__(self, backend: Backend, folder: str, chat: Callable[[list[dict]], str] | None = None,
                 ttl_minutes: int = 30, groups: list[str] | None = None, editable: bool = True,
                 now: Callable[[], dt.datetime] = dt.datetime.now):
        self.b, self.folder = backend, "/" + folder.strip("/")
        self.chat, self.ttl = chat, dt.timedelta(minutes=ttl_minutes)
        self.groups, self.editable, self.now = set(groups or []), editable, now
        self._folder_ready = False

    # ------------------------------------------------------------------ lecture / écriture
    def enabled_for(self, groups: list[str]) -> bool:
        return not self.groups or bool(self.groups & set(groups))

    def path(self, mxid: str) -> str:
        return f"{self.folder}/{file_name(mxid)}"

    def load(self, mxid: str, uid: str) -> Note | None:
        """None si la note existe mais n'appartient pas à cet identifiant."""
        user = mxid.split(":", 1)[0].lstrip("@")
        text = self.b.read_text(self.path(mxid))
        if text is None:
            return Note(uid=uid, user=user)
        note = parse(text, uid, user)
        if note is None:
            log.warning("note %s : identifiant différent de %s, ignorée", self.path(mxid), uid)
        return note

    def save(self, mxid: str, note: Note) -> None:
        if not self._folder_ready:
            self.b.mkdir(self.folder)
            self._folder_ready = True
        created = not note.exists
        self.b.upload(self.path(mxid), render(note, self.now()).encode("utf-8"))
        note.exists = True
        if created:
            try:
                self.b.share_with_user(self.path(mxid), note.uid, 3 if self.editable else 1)
            except Exception as e:  # la note reste utilisable par le bot
                log.warning("partage de %s avec %s impossible : %s", self.path(mxid), note.uid, e)

    def _fresh(self, note: Note, room: str, groups: list[str]) -> bool:
        return bool(note.conversation and note.conversation_at and note.room == room
                    and note.groups_hash == groups_hash(groups)
                    and self.now() - note.conversation_at <= self.ttl)

    # ------------------------------------------------------------------ commandes
    def command(self, mxid: str, uid: str, text: str) -> str | None:
        """Traite « retiens que… », « oublie… », « ma mémoire ». None si ce n'en est pas une."""
        t = text.strip()
        low = t.lower().rstrip(" ?!.")
        m = re.match(r"^(?:retiens|souviens[- ]toi|m[ée]morise)(?:\s+que|\s*:)?\s+(.+)$", t, re.I | re.S)
        if m:
            item = " ".join(m.group(1).split())[:MAX_ITEM_CHARS].rstrip(".") + "."
            note = self.load(mxid, uid)
            if note is None:
                return "Votre note de mémoire est illisible pour moi : je ne peux rien y ajouter."
            if item.lower() not in (x.lower() for x in note.retenir):
                note.retenir = (note.retenir + [item])[-MAX_RETENIR:]
                self.save(mxid, note)
            return f"C'est noté : « {item} » Vous pouvez relire ou modifier votre note dans Nextcloud ({self.path(mxid)})."
        if low in {"oublie tout", "oublie ma mémoire", "efface ma mémoire"}:
            note = self.load(mxid, uid)
            if note is None or not note.exists:
                return "Je n'ai rien retenu sur vous."
            note.retenir, note.conversation, note.conversation_at = [], [], None
            self.save(mxid, note)
            return "J'ai tout oublié : votre note est vide."
        if low in {"oublie la conversation", "oublie cette conversation", "nouvelle conversation", "nouveau sujet"}:
            note = self.load(mxid, uid)
            if note is not None and note.exists and note.conversation:
                note.conversation, note.conversation_at = [], None
                self.save(mxid, note)
            return "D'accord, on repart de zéro pour la conversation."
        m = re.match(r"^oublie\s+(?:que\s+)?(.+)$", t, re.I | re.S)
        if m:
            needle = m.group(1).strip(" .").lower()
            note = self.load(mxid, uid)
            if note is None or not note.exists:
                return "Je n'ai rien retenu sur vous."
            kept = [x for x in note.retenir if needle not in x.lower()]
            removed = len(note.retenir) - len(kept)
            if not removed:
                return f"Je n'ai rien retenu qui contienne « {m.group(1).strip()} »."
            note.retenir = kept
            self.save(mxid, note)
            return f"C'est oublié ({removed} élément(s) retiré(s))."
        if low in {"ma mémoire", "ma memoire", "que sais-tu de moi", "qu'as-tu retenu", "qu’as-tu retenu"}:
            note = self.load(mxid, uid)
            if note is None or not note.exists or not (note.retenir or note.conversation):
                return "Je n'ai rien retenu sur vous. Dites « Hermès, retiens que… » pour me confier quelque chose."
            lines = ["**Ce que j'ai retenu** (votre note : " + self.path(mxid) + ")"]
            lines += [f"- {x}" for x in note.retenir] or ["- (rien)"]
            if note.conversation:
                lines += ["", "**Conversation en cours**"] + [f"- {x}" for x in note.conversation]
            return "\n".join(lines)
        return None

    # ------------------------------------------------------------------ questions
    def prepare(self, mxid: str, uid: str, room: str, groups: list[str], question: str) -> tuple[str, str]:
        """(question autonome, contexte donné par l'utilisateur)."""
        note = self.load(mxid, uid)
        if note is None or not note.exists:
            return question, ""
        context = "\n".join(f"- {x}" for x in note.retenir)
        if not self._fresh(note, room, groups) or self.chat is None:
            return question, context
        history = "\n".join(f"- {x}" for x in note.conversation)
        prompt = (f"Ce que l'utilisateur a demandé de retenir :\n{context or '- (rien)'}\n\n"
                  f"Ses questions précédentes :\n{history}\n\nDernière question : {question}")
        try:
            standalone = _clean(self.chat([{"role": "system", "content": REFORMULATE},
                                           {"role": "user", "content": prompt}]))
        except Exception as e:
            log.warning("reformulation impossible : %s", e)
            standalone = ""
        return (standalone or question), context

    def record(self, mxid: str, uid: str, room: str, groups: list[str], question: str) -> None:
        """Ajoute la question (autonome) à la conversation en cours."""
        note = self.load(mxid, uid)
        if note is None:
            return
        if not self._fresh(note, room, groups):
            note.conversation = []
        note.conversation = (note.conversation + [" ".join(question.split())[:MAX_ITEM_CHARS]])[-MAX_CONVERSATION:]
        note.room, note.conversation_at, note.groups_hash = room, self.now(), groups_hash(groups)
        self.save(mxid, note)
