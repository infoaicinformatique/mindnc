"""Recherche par mots exacts, en complément de la recherche par le sens.

La recherche vectorielle classe mal les sigles (« CCTP », « DOE », « TVA ») et les mots courts
(« baie », « rack ») : un extrait qui « ressemble » à la question peut passer devant le document qui
contient le mot exact. Ici, les mots significatifs de la question (et leurs synonymes, tirés de
config/synonymes.yaml) sont cherchés tels quels dans le texte des extraits ET dans le chemin du
fichier (dossier compris). Les deux listes sont ensuite fusionnées par rang (RRF).

Rien n'est propre à un domaine : les synonymes sont dans un fichier de réglage, un par sujet
(technique, finance, RH…), modifiable à chaud.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger("pbkb.motscles")

# Mots trop généraux pour départager des documents (les mots très fréquents dans la base sont en plus
# écartés automatiquement à la recherche, voir Store.keyword_search).
STOP = set("""
a à au aux avec ce ces cet cette comment dans de des du elle en est et être il ils je la le les leur
leurs lui ma mais me mes moi mon ne nos notre nous on ou où par pas pour qu que quel quelle quelles
quels qui sa se ses son sont sur ta te tes toi ton tu un une vos votre vous y as ai avez avoir fait
faire peux peut pouvez sais savez dis dit donne donner trouve trouver cherche chercher montre
information informations info infos document documents fichier fichiers partie parties sujet concernant
propos besoin merci bonjour svp stp tout tous toute toutes quoi combien quand pourquoi est-ce
""".split())

_TOKEN = re.compile(r"[0-9A-Za-zÀ-ÖØ-öø-ÿ][0-9A-Za-zÀ-ÖØ-öø-ÿ+._/-]*")


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


@dataclass
class Lexicon:
    """Groupes de termes équivalents (synonymes, sigles et leur forme développée)."""
    groups: list[list[str]] = field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> "Lexicon":
        p = Path(path)
        if not p.exists():
            return cls()
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            log.exception("fichier de synonymes illisible : %s (ignoré)", p)
            return cls()
        groups = []
        for g in data.get("synonymes", []) or []:
            terms = [_norm(str(t)) for t in (g or []) if str(t).strip()]
            if len(terms) >= 2:
                groups.append(terms)
        return cls(groups)

    def expand(self, question: str, terms: list[str]) -> list[str]:
        """Ajoute les synonymes des termes (ou expressions) présents dans la question."""
        q = " " + " ".join(t.lower() for t in _TOKEN.findall(question)) + " "
        out = list(terms)
        for g in self.groups:
            if any(f" {t} " in q for t in g):
                out += [t for t in g if t not in out]
        return out


_cache: dict[str, tuple[float, Lexicon]] = {}


def lexicon(path: str | Path = "config/synonymes.yaml") -> Lexicon:
    """Synonymes, relus si le fichier change (modifiable à chaud, comme acl.yaml)."""
    p = Path(path)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return Lexicon()
    hit = _cache.get(str(p))
    if hit and hit[0] == mtime:
        return hit[1]
    lx = Lexicon.load(p)
    _cache[str(p)] = (mtime, lx)
    return lx


def terms_of(question: str) -> list[str]:
    """Mots significatifs : sigles (CCTP, B2, R+1), mots de 4 lettres ou plus hors mots vides."""
    out: list[str] = []
    for tok in _TOKEN.findall(question):
        tok = tok.strip("._/-")
        low = tok.lower()
        if not low or low in STOP:
            continue
        acronym = len(tok) >= 2 and (tok.isupper() or any(c.isdigit() for c in tok))
        if (acronym or len(low) >= 4) and low not in out:
            out.append(low)
    return out


def query_terms(question: str, lx: Lexicon | None = None) -> list[str]:
    terms = terms_of(question)
    return (lx or Lexicon()).expand(question, terms)


def fuse(*lists, k: int, c: int = 60):
    """Fusion par rang (Reciprocal Rank Fusion) : chaque liste vote 1/(c + rang)."""
    score: dict[tuple, float] = {}
    first: dict[tuple, object] = {}
    for hits in lists:
        for rank, h in enumerate(hits):
            key = (h.file_id, h.page, h.text)
            score[key] = score.get(key, 0.0) + 1.0 / (c + rank + 1)
            first.setdefault(key, h)
    order = sorted(score, key=lambda key: -score[key])
    return [first[key] for key in order[:k]]
