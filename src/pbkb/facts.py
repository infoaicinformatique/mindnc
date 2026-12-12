"""Valeurs importantes, vote majoritaire et contradictions.

Une « valeur » (fait) = (équipement ou local, attribut, valeur) relevée dans un document, avec sa
source et la manière dont elle a été lue. Les valeurs servent à :

- **voter** : une valeur lue sur une image (scan, plan rendu) est relue plusieurs fois par des
  méthodes différentes (image entière, zooms, second modèle de vision, texte OCR, DXF). Accord →
  « confirmée » ; désaccord → signalée ;
- **détecter les contradictions** entre documents (adresse IP, emplacement, référence, cote…) ;
- **annoter les réponses** (« valeur confirmée », « contradiction connue »).

Stockage : SQLite (data/facts.db), reconstructible à tout moment depuis les documents.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger("pbkb.facts")

# --------------------------------------------------------------------------- normalisation

ATTR_SYNONYMS = {
    "ip": ["ip", "adresse ip", "@ip", "adresse", "ip address", "ipv4"],
    "emplacement": ["emplacement", "localisation", "position", "local", "lieu", "situation", "niveau"],
    "reference": ["reference", "ref", "modele", "model", "type", "designation"],
    "numero de serie": ["numero de serie", "n de serie", "serie", "sn", "s/n", "serial"],
    "hauteur sous plafond": ["hauteur sous plafond", "hsp"],
    "puissance": ["puissance", "p", "kva", "kw"],
    "calibre": ["calibre", "intensite", "courant"],
    "vlan": ["vlan"],
    "mac": ["mac", "adresse mac"],
}
_ATTR_INDEX = {syn: key for key, syns in ATTR_SYNONYMS.items() for syn in syns}

UNITS_MM = {"mm": 1, "cm": 10, "dm": 100, "m": 1000, "km": 1_000_000}


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.lower()).strip()


def entity_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")


def attr_key(s: str) -> str:
    f = re.sub(r"[^a-z0-9@/ ]+", " ", fold(s))
    f = re.sub(r"\s+", " ", f).strip()
    return _ATTR_INDEX.get(f, f)


def value_key(value: str, attribute: str = "") -> str:
    """Forme canonique pour comparer deux valeurs : « 2,85 m » = « 2850 mm » ; IP sans zéros parasites."""
    v = fold(value)
    ip = re.fullmatch(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(/\d+)?", v)
    if ip:
        return ".".join(str(int(x)) for x in ip.groups()[:4]) + (ip.group(5) or "")
    m = re.fullmatch(r"(-?\d+(?:[.,]\d+)?)\s*(mm|cm|dm|m|km)", v)
    if m:
        mm = float(m.group(1).replace(",", ".")) * UNITS_MM[m.group(2)]
        return f"{mm:g} mm"
    num = re.fullmatch(r"-?\d+(?:[.,]\d+)?", v)
    if num:
        return f"{float(v.replace(',', '.')):g}"
    return re.sub(r"[^a-z0-9.:/+-]+", " ", v).strip()


# ------------------------------------------------------------------------------- modèle

@dataclass
class Fact:
    entity: str
    attribute: str
    value: str
    reader: str = "texte"  # méthode de lecture (texte, dxf, vision, zoom, vision2, ocr, fiche…)
    excerpt: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return entity_key(self.entity), attr_key(self.attribute)

    @property
    def vkey(self) -> str:
        return value_key(self.value, self.attribute)


@dataclass
class Voted:
    entity: str
    attribute: str
    value: str
    status: str  # "exacte" | "officielle" | "confirmée" | "à confirmer" | "désaccord"
    readers: list[str] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)


def vote(reads: dict[str, list[Fact]], exact_readers: Iterable[str] = ("dxf",)) -> list[Voted]:
    """Vote par (entité, attribut) entre lecteurs indépendants.

    - un lecteur « exact » (DXF) l'emporte, mais un désaccord avec lui reste signalé ;
    - sinon ≥ 2 lecteurs d'accord et majorité stricte → « confirmée » ;
    - un seul lecteur → « à confirmer » ; égalité ou tous différents → « désaccord ».
    """
    exact_readers = set(exact_readers)
    by_key: dict[tuple, dict[str, list[Fact]]] = defaultdict(lambda: defaultdict(list))
    for reader, facts in reads.items():
        for f in facts:
            by_key[f.key][f.vkey].append(Fact(f.entity, f.attribute, f.value, reader, f.excerpt))
    out: list[Voted] = []
    for _, variants in by_key.items():
        counts = Counter({vk: len({f.reader for f in fs}) for vk, fs in variants.items()})
        (best, n), *rest = counts.most_common()
        sample = variants[best][0]
        readers = sorted({f.reader for f in variants[best]})
        alts = [variants[vk][0].value for vk in counts if vk != best]
        exact = [vk for vk, fs in variants.items() if any(f.reader in exact_readers for f in fs)]
        if exact:
            best = exact[0]
            sample = variants[best][0]
            readers = sorted({f.reader for f in variants[best]})
            alts = [variants[vk][0].value for vk in counts if vk != best]
            status = "exacte" if not alts else "désaccord"
        elif rest and rest[0][1] == n:
            status = "désaccord"
        elif n >= 2:
            status = "confirmée"
        else:
            status = "à confirmer" if not rest else "désaccord"
        out.append(Voted(sample.entity, sample.attribute, sample.value, status, readers, alts))
    return out


# ------------------------------------------------------------------------ extraction LLM

EXTRACT_RULES = (
    "Relève les valeurs techniques importantes, chacune rattachée à un équipement ou à un local "
    "précis : adresse IP, VLAN, adresse MAC, emplacement, référence ou modèle, numéro de série, "
    "puissance, calibre, cote ou dimension (avec unité), hauteur sous plafond. Pour l'équipement, "
    "utilise son repère ou son nom tel qu'écrit (ex. « SW-B2 », « Salon Croisette »). Ignore ce "
    "qui n'est rattaché à rien. N'invente rien, recopie les valeurs exactement.\n"
    'Réponds UNIQUEMENT par un tableau JSON : [{"entite": "...", "attribut": "...", "valeur": "...", '
    '"extrait": "..."}] (extrait = quelques mots du document). Tableau vide [] si rien.'
)


def parse_json_facts(text: str, reader: str) -> list[Fact]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        e, a, v = (str(it.get(k, "")).strip() for k in ("entite", "attribut", "valeur"))
        if e and a and v and len(v) < 200:
            out.append(Fact(e, a, v, reader, str(it.get("extrait", ""))[:200]))
    return out


def extract_from_text(text: str, chat: Callable[[list[dict]], str], reader: str = "texte") -> list[Fact]:
    if len(text.strip()) < 20:
        return []
    return parse_json_facts(chat([{"role": "system", "content": EXTRACT_RULES},
                                  {"role": "user", "content": text[:12000]}]), reader)


def extract_from_image(png: bytes, describe: Callable[[bytes, str], str], reader: str) -> list[Fact]:
    return parse_json_facts(describe(png, "Image d'un document technique du Palm Beach. " + EXTRACT_RULES), reader)


REREAD_PROMPT = (
    "Image d'un document technique du Palm Beach. Lis sur l'image la valeur « {attribute} » de "
    "« {entity} ». Des lectures précédentes ont donné des valeurs différentes ({candidates}) : l'une "
    "d'elles peut être juste, ou aucune. Recopie exactement ce qui est écrit, sans rien deviner. "
    'Réponds UNIQUEMENT en JSON : {{"valeur": "...", "lisible": true}} ; '
    '{{"valeur": "", "lisible": false}} si la valeur n\'est pas visible ou pas lisible sur cette image.'
)


def targeted_read(png: bytes, describe: Callable[[bytes, str], str], entity: str, attribute: str,
                  candidates: list[str]) -> str:
    """Relecture ciblée d'une seule valeur sur une image. Renvoie "" si illisible ou absente."""
    prompt = REREAD_PROMPT.format(entity=entity, attribute=attribute, candidates=" ; ".join(candidates))
    text = re.sub(r"<think>.*?</think>", "", describe(png, prompt), flags=re.S)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return ""
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict) or data.get("lisible") is False:
        return ""
    v = str(data.get("valeur", "")).strip()
    return v if 0 < len(v) < 200 else ""


def tiles(png: bytes, nx: int = 2, ny: int = 2, overlap: float = 0.1, scale: float = 2.0) -> list[bytes]:
    """Zooms : découpe l'image en nx × ny zones qui se chevauchent, agrandies."""
    from PIL import Image

    im = Image.open(io.BytesIO(png)).convert("RGB")
    w, h = im.size
    tw, th = w / nx, h / ny
    out = []
    for j in range(ny):
        for i in range(nx):
            box = (max(0, int(i * tw - overlap * tw)), max(0, int(j * th - overlap * th)),
                   min(w, int((i + 1) * tw + overlap * tw)), min(h, int((j + 1) * th + overlap * th)))
            crop = im.crop(box)
            crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            buf = io.BytesIO()
            crop.save(buf, "PNG")
            out.append(buf.getvalue())
    return out


DXF_ID_TAGS = ("REPERE", "REP", "TAG", "NOM", "NAME", "ID", "REF", "REFERENCE", "LABEL")


def facts_from_dxf_text(text: str) -> list[Fact]:
    """Valeurs exactes tirées des attributs de blocs DXF (« BLOC × n : A=1, B=2 ; A=3, … »)."""
    out = []
    for line in text.splitlines():
        m = re.match(r"- (\S+) × \d+ : (.*)", line)
        if not m:
            continue
        for inst in m.group(2).split(" ; "):
            attrs = dict(kv.split("=", 1) for kv in inst.split(", ") if "=" in kv)
            tag = next((t for t in DXF_ID_TAGS if attrs.get(t)), None)
            if not tag:
                continue
            for k, v in attrs.items():
                if v and k != tag:
                    out.append(Fact(attrs[tag], k, v, "dxf", f"bloc {m.group(1)}"))
    return out


# ----------------------------------------------------------------------------- stockage

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY, file_id TEXT, path TEXT, name TEXT, loc TEXT,
  entity TEXT, ekey TEXT, attribute TEXT, akey TEXT, value TEXT, vkey TEXT,
  status TEXT, readers TEXT, alternatives TEXT, official INTEGER DEFAULT 0, groups TEXT, created TEXT,
  retries INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS facts_key ON facts(ekey, akey);
CREATE INDEX IF NOT EXISTS facts_file ON facts(file_id);
CREATE TABLE IF NOT EXISTS contradictions (
  ekey TEXT, akey TEXT, entity TEXT, attribute TEXT, detail TEXT, kind TEXT, groups TEXT,
  status TEXT, first_seen TEXT, last_seen TEXT, reported INTEGER DEFAULT 0,
  PRIMARY KEY (ekey, akey));
"""


class FactStore:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(facts)")}
        if "retries" not in cols:  # base créée avant la relecture ciblée
            with self.db:
                self.db.execute("ALTER TABLE facts ADD COLUMN retries INTEGER DEFAULT 0")

    def replace_file(self, file_id: str, path: str, name: str, groups: list[str],
                     voted: list[tuple[str, Voted]], official: bool = False) -> None:
        now = dt.datetime.now().isoformat(timespec="seconds")
        with self.db:
            self.db.execute("DELETE FROM facts WHERE file_id = ?", (file_id,))
            self.db.executemany(
                "INSERT INTO facts (file_id, path, name, loc, entity, ekey, attribute, akey, value, vkey, status,"
                " readers, alternatives, official, groups, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(file_id, path, name, loc, v.entity, entity_key(v.entity), v.attribute, attr_key(v.attribute),
                  v.value, value_key(v.value, v.attribute), v.status, ",".join(v.readers),
                  json.dumps(v.alternatives, ensure_ascii=False), int(official), json.dumps(groups), now)
                 for loc, v in voted])

    def delete_file(self, file_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM facts WHERE file_id = ?", (file_id,))

    def set_groups(self, file_id: str, groups: list[str]) -> None:
        with self.db:
            self.db.execute("UPDATE facts SET groups = ? WHERE file_id = ?", (json.dumps(groups), file_id))

    def for_files(self, file_ids: Iterable[str]) -> list[sqlite3.Row]:
        ids = list(file_ids)
        if not ids:
            return []
        q = f"SELECT * FROM facts WHERE file_id IN ({','.join('?' * len(ids))})"
        return list(self.db.execute(q, ids))

    def disagreements(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM facts WHERE status = 'désaccord' ORDER BY path, loc"))

    def disagreements_to_reread(self, max_tries: int, exclude_files: Iterable[str] = ()) -> list[sqlite3.Row]:
        """Valeurs en désaccord à relire : moins de `max_tries` relectures, fichier non traité cette
        nuit, et pas déjà tranchées par une fiche validée (même équipement, même attribut)."""
        if max_tries <= 0:
            return []
        skip = set(exclude_files)
        settled = {(r["ekey"], r["akey"]) for r in self.db.execute("SELECT ekey, akey FROM facts WHERE official = 1")}
        rows = self.db.execute("SELECT * FROM facts WHERE status = 'désaccord' AND official = 0 "
                               "AND COALESCE(retries, 0) < ? ORDER BY path, loc", (max_tries,))
        return [r for r in rows if r["file_id"] not in skip and (r["ekey"], r["akey"]) not in settled]

    def settle(self, fact_id: int, value: str, status: str, readers: list[str], alternatives: list[str]) -> None:
        """Une relecture ciblée a tranché : la valeur retenue remplace celle du vote."""
        with self.db:
            self.db.execute("UPDATE facts SET value = ?, vkey = ?, status = ?, readers = ?, alternatives = ?, "
                            "retries = COALESCE(retries, 0) + 1 WHERE id = ?",
                            (value, value_key(value, self._attr(fact_id)), status, ",".join(readers),
                             json.dumps(alternatives, ensure_ascii=False), fact_id))

    def bump_retries(self, fact_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE facts SET retries = COALESCE(retries, 0) + 1 WHERE id = ?", (fact_id,))

    def _attr(self, fact_id: int) -> str:
        r = self.db.execute("SELECT attribute FROM facts WHERE id = ?", (fact_id,)).fetchone()
        return r["attribute"] if r else ""

    # ------------------------------------------------------------------ contradictions
    def refresh_contradictions(self) -> tuple[int, int]:
        """Recalcule les contradictions entre documents. Renvoie (nouvelles, résolues)."""
        now = dt.datetime.now().isoformat(timespec="seconds")
        rows = list(self.db.execute("SELECT * FROM facts WHERE status != 'désaccord'"))
        groups: dict[tuple, list[sqlite3.Row]] = defaultdict(list)
        for r in rows:
            groups[(r["ekey"], r["akey"])].append(r)
        current: dict[tuple, tuple[str, str, str, str, list[str]]] = {}
        for key, rs in groups.items():
            values = {r["vkey"] for r in rs}
            if len(values) < 2 or len({r["file_id"] for r in rs}) < 2:
                continue
            official = [r for r in rs if r["official"]]
            kind = "écart avec la fiche" if official else "contradiction"
            by_value = defaultdict(list)
            for r in rs:
                by_value[r["vkey"]].append(r)
            detail = [{"valeur": v[0]["value"], "officielle": any(x["official"] for x in v),
                       "sources": sorted({f"{x['name']}, {x['loc']}" for x in v})} for v in by_value.values()]
            grp = sorted({g for r in rs for g in json.loads(r["groups"] or "[]")})
            current[key] = (rs[0]["entity"], rs[0]["attribute"], json.dumps(detail, ensure_ascii=False), kind, grp)
        known = {(r["ekey"], r["akey"]): r for r in self.db.execute("SELECT * FROM contradictions")}
        new = resolved = 0
        with self.db:
            for key, (ent, att, detail, kind, grp) in current.items():
                k = known.get(key)
                if k is None or k["status"] == "résolue":
                    new += 1
                    self.db.execute(
                        "INSERT OR REPLACE INTO contradictions VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                        (*key, ent, att, detail, kind, json.dumps(grp), "ouverte", now, now))
                else:
                    self.db.execute("UPDATE contradictions SET detail=?, kind=?, groups=?, last_seen=? "
                                    "WHERE ekey=? AND akey=?", (detail, kind, json.dumps(grp), now, *key))
            for key, k in known.items():
                if key not in current and k["status"] == "ouverte":
                    resolved += 1
                    self.db.execute("UPDATE contradictions SET status='résolue', last_seen=?, reported=0 "
                                    "WHERE ekey=? AND akey=?", (now, *key))
        return new, resolved

    def contradictions(self, status: str | None = "ouverte", unreported_only: bool = False) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM contradictions WHERE 1=1", []
        if status:
            q += " AND status = ?"
            args.append(status)
        if unreported_only:
            q += " AND reported = 0"
        return list(self.db.execute(q + " ORDER BY entity, attribute", args))

    def mark_reported(self) -> None:
        with self.db:
            self.db.execute("UPDATE contradictions SET reported = 1")

    def contradictions_for(self, keys: Iterable[tuple[str, str]],
                           groups: Iterable[str] | None = None) -> list[dict]:
        """Contradictions ouvertes sur ces valeurs, limitées aux sources visibles par ces groupes."""
        ks = set(keys)
        rows = [r for r in self.contradictions() if (r["ekey"], r["akey"]) in ks]
        out = []
        for r in rows:
            v = self.visible_contradiction(r, groups)
            if v is not None:
                out.append(v)
        return out

    def visible_contradiction(self, c: sqlite3.Row, groups: Iterable[str] | None) -> dict | None:
        """La contradiction telle que la voient ces groupes (None = sans restriction).

        Le champ « groups » d'une contradiction est l'union des groupes de ses sources : il ne
        suffit pas pour décider de l'afficher. On la recalcule à partir des seules valeurs des
        documents visibles, sans rien révéler des autres (ni valeur, ni nom, ni leur existence).
        Renvoie None si, vue ainsi, il n'y a plus de contradiction.
        """
        out = dict(c)
        if groups is None:
            return out
        from .acl import can_see

        rows = [r for r in self.db.execute(
            "SELECT * FROM facts WHERE ekey = ? AND akey = ? AND status != 'désaccord'", (c["ekey"], c["akey"]))
            if can_see(json.loads(r["groups"] or "[]"), groups)]
        if len({r["vkey"] for r in rows}) < 2 or len({r["file_id"] for r in rows}) < 2:
            return None
        by_value = defaultdict(list)
        for r in rows:
            by_value[r["vkey"]].append(r)
        detail = [{"valeur": v[0]["value"], "officielle": any(x["official"] for x in v),
                   "sources": sorted({f"{x['name']}, {x['loc']}" for x in v})} for v in by_value.values()]
        out["detail"] = json.dumps(detail, ensure_ascii=False)
        out["kind"] = "écart avec la fiche" if any(r["official"] for r in rows) else "contradiction"
        out["groups"] = json.dumps(sorted({g for r in rows for g in json.loads(r["groups"] or "[]")}))
        return out
