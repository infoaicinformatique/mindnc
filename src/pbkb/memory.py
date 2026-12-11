"""Mémoire par utilisateur : une note Markdown par personne, lisible dans Nextcloud ou Obsidian.

La note vit dans l'espace du compte de service (PBKB_MEMORY_DIR) et n'est partagée qu'avec la
personne concernée. Elle contient trois parties :

- « À retenir » : uniquement ce que la personne a demandé de mémoriser (« Atlas, retiens que… ») ;
- « Souvenirs » : mémoire à long terme apprise automatiquement, à la manière de Mem0 v2 (une seule
  passe d'extraction, ajouts seulement, le plus récent remplace un quasi-doublon), À PARTIR DES SEULS
  MESSAGES DE LA PERSONNE, jamais des réponses ni des documents. Rappel hybride : similarité
  vectorielle (collection Qdrant filtrée par personne), mots communs et fraîcheur. La personne peut
  couper l'apprentissage (« n'apprends plus »), relire, corriger ou effacer chaque souvenir ;
- « Conversation en cours » : ses dernières questions, reformulées, oubliées après
  PBKB_MEMORY_TTL_MINUTES d'inactivité, propres à un salon, effacées si ses groupes changent.

La note ne contient JAMAIS d'extrait de document ni de réponse : elle sert à comprendre la
question (« et pour le Riviera ? ») et la personne, pas à répondre. La réponse reste construite
uniquement à partir des documents autorisés, recherchés à nouveau à chaque question.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Protocol

import yaml

log = logging.getLogger("pbkb.memory")

MAX_ITEM_CHARS = 300
MAX_RETENIR = 30
MAX_CONVERSATION = 5
MAX_SOUVENIRS = 200
MAX_NEW_PER_MESSAGE = 3
DUPLICATE_SIMILARITY = 0.9  # au-delà, un nouveau souvenir remplace l'ancien (le plus récent l'emporte)

H_RETENIR = "## À retenir"
H_SOUVENIRS = "## Souvenirs"
H_CONVERSATION = "## Conversation en cours"

EXTRACT = """Tu tiens la mémoire à long terme d'un assistant technique d'hôtel, pour UN utilisateur.
On te donne le dernier message de l'utilisateur et des souvenirs déjà connus sur lui. Relève au plus 3
faits NOUVEAUX et DURABLES sur l'utilisateur lui-même, utiles pour ses prochaines questions : son métier ou
son rôle, les sites, bâtiments, locaux ou équipements dont il s'occupe, ses projets ou chantiers en cours,
ses préférences de réponse (format, longueur, langue, unités).

Interdits absolus : le contenu, les valeurs ou les chiffres tirés des documents ou des réponses ; les mots
de passe, codes, clés ou identifiants ; la santé, les opinions politiques ou religieuses, la vie privée ou
toute donnée sensible ; les faits sur d'autres personnes ; une simple question ponctuelle (« quelle est la
hauteur du salon ? » n'apprend rien sur l'utilisateur) ; ce qui est déjà dans les souvenirs.

Chaque fait est une phrase courte à la 3e personne (« Gère la maintenance du site Croisette. »).
Réponds uniquement en JSON : {"souvenirs": ["..."]} ; {"souvenirs": []} s'il n'y a rien à retenir,
ce qui est le cas le plus fréquent."""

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
class Souvenir:
    text: str
    date: str = ""  # AAAA-MM-JJ : date d'apprentissage (fraîcheur)

    def line(self) -> str:
        return f"{self.date} · {self.text}" if self.date else self.text


@dataclass
class Note:
    uid: str
    user: str
    retenir: list[str] = field(default_factory=list)
    souvenirs: list[Souvenir] = field(default_factory=list)
    learning: bool = True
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


def _souvenirs(lines: list[str]) -> list[Souvenir]:
    out = []
    for item in _bullets(lines):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s*·\s*(.+)$", item)
        out.append(Souvenir(m.group(2), m.group(1)) if m else Souvenir(item))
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
                souvenirs=_souvenirs(sections.get(H_SOUVENIRS, []))[-MAX_SOUVENIRS:],
                learning=str(meta.get("apprentissage", "oui")).lower() not in {"non", "false", "no", "0"},
                conversation=_bullets(sections.get(H_CONVERSATION, []))[-MAX_CONVERSATION:],
                room=str(meta.get("salon") or ""), conversation_at=at if isinstance(at, dt.datetime) else None,
                groups_hash=str(meta.get("groupes") or ""), exists=True)


def render(note: Note, now: dt.datetime) -> str:
    meta = {"utilisateur": note.user, "uid": note.uid, "mis_a_jour": now.isoformat(timespec="minutes"),
            "salon": note.room, "conversation_maj": note.conversation_at.isoformat(timespec="seconds")
            if note.conversation_at else "", "groupes": note.groups_hash,
            "apprentissage": "oui" if note.learning else "non"}
    lines = ["---", yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip(), "---", "",
             f"# Mémoire d'Atlas : {note.user}", "",
             "_Cette note n'est partagée qu'avec vous. Vous pouvez la modifier ou l'effacer. Elle ne contient "
             "jamais d'extrait de document. Dites « Atlas, retiens que… » ou « Atlas, oublie… »._", "",
             H_RETENIR, ""]
    lines += [f"- {x}" for x in note.retenir] or ["_(rien pour l'instant)_"]
    lines += ["", H_SOUVENIRS, "", "_Appris de vos messages (jamais des documents). Supprimez une ligne pour "
              "l'oublier ; « n'apprends plus » arrête l'apprentissage._", ""]
    lines += [f"- {x.line()}" for x in note.souvenirs] or ["_(aucun)_"]
    lines += ["", H_CONVERSATION, "", f"_Oubliée après une période d'inactivité._", ""]
    lines += [f"- {x}" for x in note.conversation] or ["_(aucune)_"]
    return "\n".join(lines) + "\n"


def _clean(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = text.splitlines()[0].strip() if text else ""
    return text.strip(" «»\"'")[:MAX_ITEM_CHARS]


_WORD = re.compile(r"[0-9a-zà-öø-ÿ]{3,}", re.I)
_STOP = {"les", "des", "est", "une", "pour", "dans", "que", "qui", "sur", "par", "avec", "pas", "son", "ses",
         "aux", "du", "quel", "quelle", "quels", "quelles", "cette", "comment", "où", "est-ce"}


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def _norm(text: str) -> str:
    return " ".join(_words(text))


def _json_list(text: str) -> list[str]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return []
    items = data.get("souvenirs", []) if isinstance(data, dict) else []
    return [" ".join(str(x).split())[:MAX_ITEM_CHARS] for x in items if isinstance(x, str) and x.strip()]


class MemoryService:
    def __init__(self, backend: Backend, folder: str, chat: Callable[[list[dict]], str] | None = None,
                 ttl_minutes: int = 30, groups: list[str] | None = None, editable: bool = True,
                 now: Callable[[], dt.datetime] = dt.datetime.now, index=None, auto: bool = True,
                 recall_k: int = 6, background: Callable[[Callable[[], None]], None] | None = None):
        self.b, self.folder = backend, "/" + folder.strip("/")
        self.chat, self.ttl = chat, dt.timedelta(minutes=ttl_minutes)
        self.groups, self.editable, self.now = set(groups or []), editable, now
        self.index, self.auto, self.recall_k = index, auto, recall_k
        self._folder_ready = False
        self._lock = threading.RLock()  # une lecture-modification-écriture de note à la fois
        if background is None:
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memoire")
            background = lambda fn: pool.submit(self._safe, fn)  # noqa: E731
        self.background = background

    @staticmethod
    def _safe(fn) -> None:
        try:
            fn()
        except Exception:
            log.exception("apprentissage de la mémoire impossible")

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

    def _sync(self, note: Note) -> None:
        """Index de rappel aligné sur la note (qui reste la référence) ; sans index, rappel par mots."""
        if self.index is None:
            return
        try:
            self.index.sync(note.uid, [s.text for s in note.souvenirs])
        except Exception as e:
            log.warning("index des souvenirs indisponible : %s", e)

    # ------------------------------------------------------------------ commandes
    def command(self, mxid: str, uid: str, text: str) -> str | None:
        """Traite « retiens que… », « oublie… », « ma mémoire »… None si ce n'en est pas une."""
        with self._lock:
            return self._command(mxid, uid, text)

    def _command(self, mxid: str, uid: str, text: str) -> str | None:
        t = text.strip()
        low = t.lower().rstrip(" ?!.").replace("’", "'")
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
        if low in {"oublie tout", "oublie ma mémoire", "efface ma mémoire", "efface tout"}:
            note = self.load(mxid, uid)
            if self.index is not None:
                try:
                    self.index.delete_user(uid)
                except Exception as e:
                    log.warning("effacement de l'index des souvenirs impossible : %s", e)
            if note is None or not note.exists:
                return "Je n'ai rien retenu sur vous."
            note.retenir, note.souvenirs, note.conversation, note.conversation_at = [], [], [], None
            self.save(mxid, note)
            return "J'ai tout oublié : votre note est vide."
        if low in {"oublie la conversation", "oublie cette conversation", "nouvelle conversation", "nouveau sujet"}:
            note = self.load(mxid, uid)
            if note is not None and note.exists and note.conversation:
                note.conversation, note.conversation_at = [], None
                self.save(mxid, note)
            return "D'accord, on repart de zéro pour la conversation."
        if low in {"n'apprends plus", "arrête d'apprendre", "arrete d'apprendre", "mémoire automatique off",
                   "ne retiens plus rien", "pause mémoire"}:
            note = self.load(mxid, uid)
            if note is None:
                return "Votre note de mémoire est illisible pour moi."
            note.learning = False
            self.save(mxid, note)
            return ("D'accord, je n'apprends plus rien de vos messages. Ce que vous me demandez explicitement de "
                    "retenir reste noté ; « oublie tout » efface le reste, « apprends à nouveau » relance l'apprentissage.")
        if low in {"apprends à nouveau", "apprends a nouveau", "reprends l'apprentissage", "mémoire automatique on",
                   "reprends la mémoire"}:
            note = self.load(mxid, uid)
            if note is None:
                return "Votre note de mémoire est illisible pour moi."
            note.learning = True
            self.save(mxid, note)
            return "C'est reparti : je retiens de nouveau ce qui vous concerne (jamais le contenu des documents)."
        m = re.match(r"^oublie\s+(?:que\s+)?(.+)$", t, re.I | re.S)
        if m:
            needle = m.group(1).strip(" .").lower()
            note = self.load(mxid, uid)
            if note is None or not note.exists:
                return "Je n'ai rien retenu sur vous."
            kept = [x for x in note.retenir if needle not in x.lower()]
            kept_s = [x for x in note.souvenirs if needle not in x.text.lower()]
            removed = len(note.retenir) - len(kept) + len(note.souvenirs) - len(kept_s)
            if not removed:
                return f"Je n'ai rien retenu qui contienne « {m.group(1).strip()} »."
            note.retenir, note.souvenirs = kept, kept_s
            self.save(mxid, note)
            self._sync(note)
            return f"C'est oublié ({removed} élément(s) retiré(s))."
        if low in {"ma mémoire", "ma memoire", "que sais-tu de moi", "qu'as-tu retenu", "mes souvenirs"}:
            note = self.load(mxid, uid)
            if note is None or not note.exists or not (note.retenir or note.souvenirs or note.conversation):
                return "Je n'ai rien retenu sur vous. Dites « Atlas, retiens que… » pour me confier quelque chose."
            lines = ["**Ce que vous m'avez demandé de retenir** (votre note : " + self.path(mxid) + ")"]
            lines += [f"- {x}" for x in note.retenir] or ["- (rien)"]
            if note.souvenirs:
                shown = note.souvenirs[-30:]
                more = len(note.souvenirs) - len(shown)
                lines += ["", f"**Ce que j'ai appris de nos échanges** ({len(note.souvenirs)})"]
                lines += [f"- {x.line()}" for x in reversed(shown)]
                if more:
                    lines.append(f"- … et {more} plus ancien(s), dans votre note")
            if not note.learning:
                lines += ["", "_Apprentissage automatique en pause (« apprends à nouveau » pour le relancer)._"]
            if note.conversation:
                lines += ["", "**Conversation en cours**"] + [f"- {x}" for x in note.conversation]
            return "\n".join(lines)
        return None

    # ------------------------------------------------------------------ rappel
    def recall(self, note: Note, question: str, k: int | None = None) -> list[Souvenir]:
        """Souvenirs utiles pour cette question : similarité (index), mots communs, fraîcheur."""
        k = k or self.recall_k
        if len(note.souvenirs) <= k:
            return list(note.souvenirs)
        vec: dict[str, float] = {}
        if self.index is not None:
            self._sync(note)
            try:
                vec = self.index.search(note.uid, question, max(k * 3, 12))
            except Exception as e:
                log.warning("rappel vectoriel impossible (%s) : rappel par mots", e)
        q = _words(question)
        today = self.now().date()
        scored = []
        for pos, s in enumerate(note.souvenirs):
            w = _words(s.text)
            lexical = len(q & w) / math.sqrt(len(q) * len(w)) if q and w else 0.0
            try:
                age = (today - dt.date.fromisoformat(s.date)).days if s.date else 365
            except ValueError:
                age = 365
            recency = math.exp(-max(age, 0) / 180)
            score = 0.65 * vec.get(s.text, 0.0) + 0.35 * lexical + 0.1 * recency
            if vec.get(s.text, 0.0) >= 0.35 or lexical > 0:
                scored.append((score, pos, s))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        return [s for _, _, s in scored[:k]]

    @staticmethod
    def context_of(note: Note, recalled: list[Souvenir]) -> str:
        lines = [f"- {x}" for x in note.retenir]
        lines += [f"- {s.text}" + (f" (appris le {s.date})" if s.date else "") for s in recalled]
        return "\n".join(lines)

    # ------------------------------------------------------------------ questions
    def prepare(self, mxid: str, uid: str, room: str, groups: list[str], question: str) -> tuple[str, str]:
        """(question autonome, contexte donné par l'utilisateur ou appris de lui)."""
        note = self.load(mxid, uid)
        if note is None or not note.exists:
            return question, ""
        context = self.context_of(note, self.recall(note, question))
        if not self._fresh(note, room, groups) or self.chat is None:
            return question, context
        history = "\n".join(f"- {x}" for x in note.conversation)
        prompt = (f"Ce que l'on sait de l'utilisateur :\n{context or '- (rien)'}\n\n"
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
        with self._lock:
            note = self.load(mxid, uid)
            if note is None:
                return
            if not self._fresh(note, room, groups):
                note.conversation = []
            note.conversation = (note.conversation + [" ".join(question.split())[:MAX_ITEM_CHARS]])[-MAX_CONVERSATION:]
            note.room, note.conversation_at, note.groups_hash = room, self.now(), groups_hash(groups)
            self.save(mxid, note)

    # ------------------------------------------------------------------ apprentissage
    def learn(self, mxid: str, uid: str, message: str) -> None:
        """Apprend en arrière-plan ce que ce message dit de la personne (n'attend pas : la réponse part avant)."""
        if self.auto and self.chat is not None and len(message.split()) >= 3:
            self.background(lambda: self.learn_now(mxid, uid, message))

    def learn_now(self, mxid: str, uid: str, message: str) -> list[str]:
        """Extraction (une passe, ajouts seulement) puis fusion dans la note. Renvoie les souvenirs ajoutés."""
        from .claude import redact

        note = self.load(mxid, uid)
        if note is None or not note.learning:
            return []
        known = self.recall(note, message, 15)
        prompt = ("Souvenirs déjà connus :\n" + ("\n".join(f"- {s.text}" for s in known) or "- (aucun)")
                  + f"\n\nDernier message de l'utilisateur :\n{message[:2000]}")
        raw = self.chat([{"role": "system", "content": EXTRACT}, {"role": "user", "content": prompt}])
        candidates = []
        for item in _json_list(raw)[:MAX_NEW_PER_MESSAGE]:
            if redact(item)[1]:  # un secret s'est glissé : on ne garde pas
                continue
            candidates.append(item if item.endswith(".") else item + ".")
        if not candidates:
            return []
        added = []
        with self._lock:
            note = self.load(mxid, uid)  # relue : elle a pu changer pendant l'extraction
            if note is None or not note.learning:
                return []
            self._sync(note)
            today = self.now().date().isoformat()
            for item in candidates:
                key = _norm(item)
                if any(_norm(s.text) == key for s in note.souvenirs):  # même fait, autrement écrit
                    continue
                same: list[Souvenir] = []
                if self.index is not None:
                    try:
                        hit = self.index.similar(uid, item)
                    except Exception:
                        hit = None
                    if hit and hit[1] >= DUPLICATE_SIMILARITY:
                        same = [s for s in note.souvenirs if s.text == hit[0]]
                note.souvenirs = [s for s in note.souvenirs if s not in same] + [Souvenir(item, today)]
                added.append(item)
            if not added:
                return []
            note.souvenirs = note.souvenirs[-MAX_SOUVENIRS:]
            self.save(mxid, note)
            self._sync(note)
        log.info("mémoire de %s : %d souvenir(s) appris", uid, len(added))
        return added
