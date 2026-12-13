"""Bilan de la nuit d'indexation : durée, tentatives, fichiers vus / indexés / inchangés, erreurs
par type, fichiers restants. Écrit dans data/derniere_nuit.json (et data/journal/nuit-*.json pour
l'historique), publié dans le chat avec le résumé du matin, et lisible par `pbkb nuit`, par
« état de l'index » dans le chat et par l'outil MCP `etat_indexation`.

Le bilan ne contient aucun nom de fichier : seulement des nombres et des types d'erreur, pour
pouvoir être montré à toute personne qui interroge la base.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter
from pathlib import Path
from zoneinfo import ZoneInfo

LATEST = "derniere_nuit.json"
TZ = ZoneInfo("Europe/Paris")
KIND_LABEL = {"pdf": "PDF", "office": "Word/Excel/texte", "cad": "plans AutoCAD", "media": "vidéos/audios",
              "fiche": "fiches"}
OUTCOME_LABEL = {"ok": "✅ terminée", "partiel": "⏸️ arrêtée à l'heure de fin (reprise la nuit prochaine)",
                 "echec": "❌ en échec"}


def error_kind(err: str) -> str:
    """Type d'une erreur « chemin: message », pour les regrouper (chemin, adresses et nombres retirés)."""
    msg = err.split(": ", 1)[-1]
    msg = re.sub(r"https?://\S+", "<url>", msg)
    msg = re.sub(r"\s+for url\s+\S+", "", msg)
    return re.sub(r"\s+", " ", msg).strip()[:90] or "erreur sans message"


def build(started: float, finished: float, rep=None, attempts: int = 1, failures: list[str] = (),
          model_ready: bool = True, top_errors: int = 5) -> dict:
    """Bilan d'une nuit. `rep` est le Report de la dernière indexation aboutie (None si toutes ont échoué)."""
    failures = list(failures)
    if rep is None:
        outcome = "echec"
    else:
        outcome = "partiel" if rep.stopped_by_deadline else "ok"
    d = {"version": 1, "started": started, "finished": finished, "duration_s": round(max(0.0, finished - started)),
         "outcome": outcome, "attempts": attempts, "failures": [error_kind(f) for f in failures][-3:],
         "model_ready": model_ready}
    if rep is not None:
        kinds = Counter(error_kind(e) for e in rep.errors)
        d.update(seen=rep.seen, indexed=rep.indexed, unchanged=rep.unchanged, acl_updated=rep.acl_updated,
                 deleted=rep.deleted, skipped_pages=rep.skipped_pages, too_big=rep.too_big, empty=rep.empty,
                 unreadable=rep.unreadable, rebuilt=rep.rebuilt, remaining=rep.remaining,
                 by_kind=dict(rep.by_kind), errors=len(rep.errors),
                 error_kinds=[[k, n] for k, n in kinds.most_common(top_errors)],
                 other_error_kinds=max(0, len(kinds) - top_errors),
                 new_contradictions=rep.new_contradictions, resolved_contradictions=rep.resolved_contradictions)
    return d


def _hm(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def duration(seconds: float) -> str:
    m = int(seconds) // 60
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d}"


def render(d: dict, title: bool = True) -> str:
    """Bilan en Markdown, pour le chat et le résumé du matin."""
    day = dt.datetime.fromtimestamp(d["started"], TZ).strftime("%d/%m")
    lines = [f"## 🌙 Indexation de la nuit du {day} : {OUTCOME_LABEL[d['outcome']]}", ""] if title else []
    tries = f", {d['attempts']} tentatives" if d.get("attempts", 1) > 1 else ""
    lines.append(f"- **Durée** : {duration(d['duration_s'])} ({_hm(d['started'])} → {_hm(d['finished'])}){tries}")
    if not d.get("model_ready", True):
        lines.append("- ⚠️ **Modèle de nuit** : pas prêt à temps, indexation lancée sans OCR "
                     "(les scans seront repris)")
    if d["outcome"] == "echec":
        lines.append("- **Aucune indexation n'a abouti cette nuit.** Dernière cause : "
                     + (d["failures"][-1] if d.get("failures") else "inconnue"))
        lines.append("- Le worker réessaiera la nuit prochaine. Détail : `docker compose logs worker`.")
        return "\n".join(lines) + "\n"
    kinds = ", ".join(f"{n} {KIND_LABEL.get(k, k)}" for k, n in sorted(d.get("by_kind", {}).items()))
    lines.append(f"- **Fichiers** : {d['seen']} vus, {d['indexed']} indexés" + (f" ({kinds})" if kinds else "")
                 + f", {d['unchanged']} inchangés")
    other = [(d.get("acl_updated"), "droits mis à jour"), (d.get("deleted"), "retirés"),
             (d.get("empty"), "vides"), (d.get("too_big"), "trop volumineux"),
             (d.get("unreadable"), "plans illisibles mis de côté"),
             (d.get("skipped_pages"), "pages scannées non lues (OCR désactivé)")]
    other = [f"{n} {label}" for n, label in other if n]
    if other:
        lines.append("- **Aussi** : " + ", ".join(other))
    if d.get("rebuilt"):
        lines.append(f"- **Index reconstruit** : {d['rebuilt']}")
    if d["errors"]:
        lines.append(f"- **Erreurs** : {d['errors']} fichier(s)")
        for k, n in d.get("error_kinds", []):
            lines.append(f"    - {n} × {k}")
        if d.get("other_error_kinds"):
            lines.append(f"    - … et {d['other_error_kinds']} autre(s) type(s)")
        lines.append("    - Liste complète : `data/app/ingest_errors.txt` sur le serveur")
    else:
        lines.append("- **Erreurs** : aucune")
    if d["outcome"] == "partiel" and d.get("remaining"):
        est = f", environ {-(-d['remaining'] // d['indexed'])} nuit(s) au rythme de cette nuit" if d["indexed"] else ""
        lines.append(f"- **Reste** : {d['remaining']} fichier(s){est}")
    if d.get("attempts", 1) > 1 and d.get("failures"):
        lines.append(f"- **Pannes rattrapées** : {d['failures'][-1]}")
    return "\n".join(lines) + "\n"


def short(d: dict) -> str:
    """Une ligne, pour « état de l'index »."""
    day = dt.datetime.fromtimestamp(d["started"], TZ).strftime("%d/%m")
    if d["outcome"] == "echec":
        return f"Nuit du {day} : ❌ aucune indexation n'a abouti ({d['attempts']} tentative(s))."
    how = "terminée" if d["outcome"] == "ok" else "arrêtée à l'heure de fin"
    return (f"Nuit du {day} : {how} en {duration(d['duration_s'])}, {d['seen']} fichiers vus, "
            f"{d['indexed']} indexés, {d['unchanged']} inchangés, {d['errors']} en erreur.")


def write(d: dict, data_dir: str | Path = "data", keep: int = 30) -> Path:
    """Écrit le bilan (écriture atomique) et garde un historique des `keep` dernières nuits."""
    data = Path(data_dir)
    journal = data / "journal"
    journal.mkdir(parents=True, exist_ok=True)
    text = json.dumps(d, ensure_ascii=False, indent=1)
    stamp = dt.datetime.fromtimestamp(d["started"], TZ).strftime("%Y%m%d")
    (journal / f"nuit-{stamp}.json").write_text(text, encoding="utf-8")
    for old in sorted(journal.glob("nuit-*.json"))[:-keep]:
        old.unlink()
    latest = data / LATEST
    tmp = latest.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(latest)
    return latest


def read(data_dir: str | Path = "data") -> dict | None:
    try:
        return json.loads((Path(data_dir) / LATEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
