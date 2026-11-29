"""Couche 2 du concept : le « cerveau » validé, une fiche Markdown par équipement ou par local.

Les fiches vivent dans un dossier Nextcloud (ex. « /Base de connaissances/_Cerveau »), lisible et
corrigeable dans Obsidian. Une fiche « validée » est la version officielle : elle est prioritaire
dans les réponses et sert de référence pour les contradictions.

    ---
    type: équipement
    nom: Switch baie B2
    alias: [SW-B2]
    statut: validé            # validé | brouillon
    valeurs:
      adresse IP: 10.0.12.5
      emplacement: Local technique, niveau -1
    sources:
      - reseau.dxf, espace objet
    validé_par: jdupont
    mise_à_jour: 2026-11-29
    ---
    Notes libres (procédures, historique…).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

import yaml

from .extract import Page
from .facts import Fact, FactStore, Voted, entity_key, fold

FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)


@dataclass
class Fiche:
    nom: str
    type: str = ""
    statut: str = "brouillon"
    alias: list[str] = field(default_factory=list)
    valeurs: dict[str, str] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    notes: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def validated(self) -> bool:
        return fold(self.statut) in {"valide", "validee", "officiel", "officielle"}


def parse_fiche(text: str, default_name: str = "") -> Fiche:
    m = FRONT.match(text.lstrip("﻿"))
    meta, body = ({}, text) if not m else (yaml.safe_load(m.group(1)) or {}, m.group(2))
    if not isinstance(meta, dict):
        meta = {}
    alias = meta.get("alias") or []
    return Fiche(
        nom=str(meta.get("nom") or default_name),
        type=str(meta.get("type") or ""),
        statut=str(meta.get("statut") or "brouillon"),
        alias=[str(a) for a in (alias if isinstance(alias, list) else [alias])],
        valeurs={str(k): str(v) for k, v in (meta.get("valeurs") or {}).items() if v not in (None, "")},
        sources=[str(s) for s in (meta.get("sources") or [])],
        notes=body.strip(),
        meta=meta,
    )


def fiche_pages(f: Fiche) -> list[Page]:
    state = "Fiche VALIDÉE (version officielle)" if f.validated else "Fiche BROUILLON (non validée)"
    lines = [f"{state} — {f.nom}" + (f" ({f.type})" if f.type else "")]
    if f.alias:
        lines.append("Autres noms : " + ", ".join(f.alias))
    lines += [f"{k} : {v}" for k, v in f.valeurs.items()]
    if f.sources:
        lines.append("Sources : " + " ; ".join(f.sources))
    if f.meta.get("validé_par") or f.meta.get("mise_à_jour"):
        lines.append(f"Validée par {f.meta.get('validé_par', '?')} le {f.meta.get('mise_à_jour', '?')}")
    text = "\n".join(lines) + ("\n\n" + f.notes if f.notes else "")
    return [Page(1, text, "fiche" if f.validated else "brouillon", "fiche")]


def fiche_facts(f: Fiche) -> list[Voted]:
    """Valeurs officielles d'une fiche validée (un brouillon n'est pas une source : rien)."""
    if not f.validated:
        return []
    status = "officielle"
    out = []
    for name in [f.nom, *f.alias]:
        for k, v in f.valeurs.items():
            out.append(Voted(name, k, v, status, ["fiche"]))
    return out


def draft_fiche(entity: str, facts: FactStore) -> str:
    """Brouillon de fiche à partir des valeurs relevées (pour l'équipe, à valider dans Obsidian)."""
    rows = [r for r in facts.db.execute("SELECT * FROM facts WHERE ekey = ? ORDER BY akey", (entity_key(entity),))]
    valeurs: dict[str, str] = {}
    sources: list[str] = []
    notes: list[str] = []
    by_attr: dict[str, list] = {}
    for r in rows:
        by_attr.setdefault(r["attribute"], []).append(r)
    for att, rs in by_attr.items():
        distinct = {r["vkey"]: r for r in rs}
        best = sorted(distinct.values(), key=lambda r: (r["status"] not in ("officielle", "exacte", "confirmée"),))[0]
        valeurs[att] = best["value"]
        if len(distinct) > 1:
            notes.append(f"- ⚠️ {att} : valeurs différentes selon les documents : "
                         + " / ".join(f"{r['value']} ({r['name']}, {r['loc']})" for r in distinct.values()))
        sources += [f"{r['name']}, {r['loc']}" for r in rs]
    meta = {"type": "équipement", "nom": entity, "statut": "brouillon", "valeurs": valeurs,
            "sources": sorted(set(sources)), "mise_à_jour": dt.date.today().isoformat()}
    body = ("Brouillon généré par Hermès à partir des documents. Vérifier, corriger puis passer "
            "`statut: validé`.\n" + ("\n## Points à trancher\n" + "\n".join(notes) if notes else ""))
    return "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body + "\n"
