"""Retours des utilisateurs d'Open WebUI (👍/👎, motif, commentaire) : rapport des questions qui échouent.

Source : l'export des évaluations d'Open WebUI (API `/api/v1/evaluations/feedbacks/all/export`, clé d'API
d'un administrateur, ou bouton « Exporter » de Administration › Évaluations). Chaque évaluation contient une
copie de toute la conversation ; on n'en garde que le strict nécessaire : la question posée juste avant la
réponse notée, un court extrait de cette réponse et les documents cités. Ni nom, ni e-mail, ni reste de la
conversation ne sont conservés.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# Motifs proposés par Open WebUI (identifiants internes → libellés).
MOTIFS = {
    "accurate_information": "informations exactes",
    "followed_instructions_perfectly": "a bien suivi la demande",
    "showcased_creativity": "créatif",
    "positive_attitude": "ton agréable",
    "attention_to_detail": "attention aux détails",
    "thorough_explanation": "explication complète",
    "dont_like_the_style": "style qui ne plaît pas",
    "too_verbose": "trop long",
    "not_helpful": "pas utile",
    "not_factually_correct": "faux",
    "didnt_fully_follow_instructions": "n'a pas suivi la demande",
    "refused_when_it_shouldnt_have": "refus injustifié",
    "being_lazy": "réponse bâclée",
    "other": "autre",
}


@dataclass
class Retour:
    date: dt.datetime
    note: int  # 1 = 👍, -1 = 👎
    modele: str
    question: str = ""
    extrait: str = ""
    motif: str = ""
    commentaire: str = ""
    etiquettes: list[str] = field(default_factory=list)
    note_detaillee: int | None = None  # 1 à 10, si la personne l'a donnée
    sources: list[str] = field(default_factory=list)
    personne: str = ""  # identifiant interne d'Open WebUI : sert seulement à compter les personnes


def fetch_export(base_url: str, api_key: str, since: dt.datetime | None = None, verify=True,
                 timeout: float = 60) -> list[dict]:
    """Télécharge l'export des évaluations (clé d'API d'un administrateur d'Open WebUI)."""
    import httpx

    params = {"start_date": int(since.timestamp())} if since else {}
    r = httpx.get(f"{base_url.rstrip('/')}/api/v1/evaluations/feedbacks/all/export", params=params,
                  headers={"Authorization": f"Bearer {api_key}"}, verify=verify, timeout=timeout)
    r.raise_for_status()
    return r.json()


def load_export(path: str | Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


_DETAILS = re.compile(r"<details\b.*?</details>", re.S)
_THINK = re.compile(r"<think>.*?</think>", re.S)


def _texte(content) -> str:
    """Texte d'un message (chaîne ou liste de parties), sans appels d'outils ni raisonnement."""
    if isinstance(content, list):
        content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    content = _THINK.sub("", _DETAILS.sub("", content or ""))
    return re.sub(r"\s+", " ", content).strip()


def _court(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _messages(snapshot: dict | None) -> dict:
    chat = (snapshot or {}).get("chat") or {}
    inner = chat.get("chat") if isinstance(chat.get("chat"), dict) else chat
    return ((inner or {}).get("history") or {}).get("messages") or {}


_LIEN = re.compile(r"\[([^\]]{2,200})\]\((?:https?://|/)[^)\s]+\)")


def _sources(msg: dict) -> list[str]:
    """Documents cités : sources jointes par Open WebUI, sinon liens Markdown de la réponse (liste Sources)."""
    noms = []
    for s in msg.get("sources") or msg.get("citations") or []:
        src = s.get("source") or {}
        nom = src.get("name") or src.get("id") or ""
        for m in s.get("metadata") or []:
            nom = nom or m.get("name") or m.get("source") or ""
        if nom and nom not in noms:
            noms.append(nom)
    if not noms:
        texte = msg.get("content") if isinstance(msg.get("content"), str) else ""
        for nom in _LIEN.findall(_THINK.sub("", _DETAILS.sub("", texte or ""))):
            if nom not in noms:
                noms.append(nom)
    return noms


def parse(fb: dict, max_question: int = 500, max_extrait: int = 300) -> Retour | None:
    """Une évaluation de l'export → Retour réduit au nécessaire (None si ce n'est pas un 👍/👎)."""
    data, meta = fb.get("data") or {}, fb.get("meta") or {}
    if fb.get("type", "rating") != "rating":
        return None
    try:
        note = int(data.get("rating"))
    except (TypeError, ValueError):
        return None
    if note not in (1, -1):
        return None
    msgs = _messages(fb.get("snapshot"))
    msg = msgs.get(meta.get("message_id") or "") or {}
    parent = msgs.get(msg.get("parentId") or "") or {}
    details = data.get("details") or {}
    try:
        detaillee = int(details["rating"]) if details.get("rating") is not None else None
    except (TypeError, ValueError):
        detaillee = None
    ts = fb.get("updated_at") or fb.get("created_at") or 0
    return Retour(
        date=dt.datetime.fromtimestamp(ts, dt.timezone.utc),
        note=note,
        modele=data.get("model_id") or meta.get("model_id") or "",
        question=_court(_texte(parent.get("content")), max_question),
        extrait=_court(_texte(msg.get("content")), max_extrait),
        motif=data.get("reason") or "",
        commentaire=_court(re.sub(r"\s+", " ", data.get("comment") or "").strip(), max_question),
        etiquettes=[t for t in (data.get("tags") or []) if isinstance(t, str)],
        note_detaillee=detaillee,
        sources=_sources(msg),
        personne=fb.get("user_id") or "",
    )


def select(export: list[dict], since: dt.datetime | None = None, modele: str = "") -> list[Retour]:
    """Retours de la période, limités aux modèles dont l'identifiant contient `modele` (vide = tous)."""
    out = []
    for fb in export:
        r = parse(fb)
        if r is None or (since and r.date < since):
            continue
        if modele and modele.lower() not in r.modele.lower():
            continue
        out.append(r)
    return sorted(out, key=lambda r: r.date)


def _motif(m: str) -> str:
    return MOTIFS.get(m, m) if m else "non précisé"


def build_report(retours: list[Retour], debut: dt.datetime, fin: dt.datetime, tz=None,
                 max_items: int = 40) -> str:
    def loc(d: dt.datetime) -> dt.datetime:
        return d.astimezone(tz) if tz else d

    pos = [r for r in retours if r.note > 0]
    neg = [r for r in retours if r.note < 0]
    lines = [f"# Retours des utilisateurs — du {loc(debut):%d/%m/%Y} au {loc(fin):%d/%m/%Y}", ""]
    if not retours:
        return "\n".join(lines + ["Aucun 👍/👎 sur la période.", ""])
    taux = round(100 * len(pos) / len(retours))
    personnes = len({r.personne for r in retours if r.personne})
    lines += [f"**{len(retours)} avis** de {personnes} personne(s) : 👍 {len(pos)} · 👎 {len(neg)} "
              f"(**{taux} % satisfaits**).", ""]
    modeles = Counter(r.modele for r in retours)
    if len(modeles) > 1:
        lines += ["Par modèle : " + " ; ".join(
            f"{m or '?'} {sum(r.note > 0 for r in retours if r.modele == m)}👍/"
            f"{sum(r.note < 0 for r in retours if r.modele == m)}👎" for m, _ in modeles.most_common()), ""]
    if neg:
        lines.append("## Pourquoi ça n'a pas plu")
        lines += [f"- {_motif(m)} : {n}" for m, n in Counter(r.motif for r in neg).most_common()]
        tags = Counter(t for r in neg for t in r.etiquettes)
        if tags:
            lines.append("- étiquettes : " + ", ".join(f"{t} ({n})" for t, n in tags.most_common(10)))
        sans_source = sum(not r.sources for r in neg)
        if sans_source:
            lines.append(f"- réponses 👎 sans aucun document cité : {sans_source} (document absent, non indexé "
                         "ou non trouvé par la recherche ?)")
        lines += ["", f"## Questions avec 👎 ({len(neg)})"]
        for r in reversed(neg[-max_items:]):
            lines.append(f"### {loc(r.date):%d/%m %H:%M} — {r.question or '(question introuvable)'}")
            info = [f"motif : {_motif(r.motif)}"]
            if r.note_detaillee is not None:
                info.append(f"note {r.note_detaillee}/10")
            if r.etiquettes:
                info.append("étiquettes : " + ", ".join(r.etiquettes))
            lines.append("- " + " · ".join(info))
            if r.commentaire:
                lines.append(f"- commentaire : « {r.commentaire} »")
            lines.append(f"- réponse : {r.extrait or '(vide)'}")
            lines.append("- documents cités : " + (", ".join(r.sources[:5]) if r.sources else "aucun"))
            lines.append("")
        if len(neg) > max_items:
            lines += [f"… et {len(neg) - max_items} autre(s) 👎 plus ancien(s).", ""]
    if pos:
        lines.append("## Ce qui a plu")
        lines += [f"- {_motif(m)} : {n}" for m, n in Counter(r.motif for r in pos).most_common()]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_report(text: str, out_dir: str | Path, fin: dt.datetime, keep: int = 26) -> Path:
    """Écrit le rapport dans <out_dir>/retours-AAAAMMJJ.md et ne garde que les `keep` derniers."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"retours-{fin:%Y%m%d}.md"
    path.write_text(text, encoding="utf-8")
    for old in sorted(out.glob("retours-*.md"))[:-keep]:
        old.unlink()
    return path
