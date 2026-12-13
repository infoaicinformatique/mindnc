"""Résumé du matin : ce qui a été indexé dans la nuit, les contradictions nouvelles ou résolues
et les valeurs en désaccord entre lectures. Écrit dans data/resumes/ ; le bot Matrix le publie
dans le salon configuré, et il peut être déposé dans Nextcloud (lisible dans Obsidian)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .facts import FactStore


def _visible(groups_json: str, allowed: set[str] | None) -> bool:
    if allowed is None:
        return True
    return bool(set(json.loads(groups_json or "[]")) & allowed)


def build_summary(facts: FactStore | None, ingest_summary: str, resolved: int, allowed_groups: set[str] | None = None,
                  today: dt.date | None = None, max_items: int = 30, night_block: str = "") -> str:
    """Résumé du matin. `night_block` (bilan de la nuit en Markdown) remplace la ligne `ingest_summary` ;
    sans relevé des valeurs (`facts` None), le résumé se limite à ce bilan."""
    today = today or dt.date.today()
    # Contradictions recalculées sur les seules sources visibles (le champ « groups » est une union).
    def visible(rows):
        return [v for v in (facts.visible_contradiction(c, allowed_groups) for c in rows) if v is not None]

    head = [f"# Résumé du matin — {today.strftime('%d/%m/%Y')}", ""]
    head += [night_block.rstrip(), ""] if night_block else [f"**Indexation de la nuit** : {ingest_summary}.", ""]
    if facts is None:
        return "\n".join(head).rstrip() + "\n"
    new = visible(facts.contradictions(unreported_only=True))
    still = [c for c in visible(facts.contradictions()) if c["reported"]]
    disagreements = [r for r in facts.disagreements() if _visible(r["groups"], allowed_groups)]
    lines = head
    if new:
        lines.append(f"## ⚠️ {len(new)} nouvelle(s) contradiction(s) à trancher")
        for c in new[:max_items]:
            lines.append(f"- **{c['entity']} — {c['attribute']}** ({c['kind']})")
            for d in json.loads(c["detail"]):
                lines.append(f"    - {d['valeur']}{' — fiche validée' if d['officielle'] else ''} : "
                             + " ; ".join(d["sources"]))
        if len(new) > max_items:
            lines.append(f"- … et {len(new) - max_items} autre(s)")
        lines += ["", "Pour trancher : inscrire la bonne valeur dans la fiche de l'équipement (statut « validé »). "
                      "Commande utile : `pbkb fiche-brouillon \"<équipement>\"`.", ""]
    else:
        lines += ["Aucune nouvelle contradiction.", ""]
    if still:
        lines += [f"{len(still)} contradiction(s) déjà signalée(s) restent ouvertes.", ""]
    if resolved:
        lines += [f"✅ {resolved} contradiction(s) résolue(s) depuis hier.", ""]
    if disagreements:
        lines.append(f"## {len(disagreements)} valeur(s) lue(s) différemment selon les lectures (vote sans majorité)")
        for r in disagreements[:max_items]:
            alts = ", ".join(json.loads(r["alternatives"] or "[]"))
            tries = r["retries"] or 0
            note = f", relue {tries} fois sans majorité" if tries else ""
            lines.append(f"- {r['entity']} — {r['attribute']} : {r['value']} ou {alts} ({r['name']}, {r['loc']}{note})")
        lines += ["", "Ces valeurs sont relues automatiquement les nuits suivantes (question ciblée, zooms fins) ; "
                      "celles qui restent sans majorité sont à trancher dans une fiche.", ""]
    return "\n".join(lines).rstrip() + "\n"


def write_summary(text: str, out_dir: str | Path, today: dt.date | None = None) -> Path:
    """Écrit le résumé daté + un fichier « a_publier.md » que le bot publie puis supprime."""
    today = today or dt.date.today()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    dated = out / f"{today.isoformat()}.md"
    dated.write_text(text, encoding="utf-8")
    (out / "a_publier.md").write_text(text, encoding="utf-8")
    return dated
