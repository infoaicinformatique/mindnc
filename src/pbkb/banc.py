"""Banc d'essai de fiabilité sur de vrais documents (« pbkb banc-essai »).

Traite une dizaine de plans ou de PDF de Nextcloud exactement comme la nuit (lecture, OCR,
vision, relevé des valeurs, vote, puis relecture ciblée des désaccords), mais sans rien indexer
et sans toucher à la base des valeurs : tout est écrit dans data/banc/<date>/.

Le rapport donne, par fichier : durée, pages par méthode de lecture, valeurs par statut, et les
valeurs en désaccord. Avec un fichier de vérité (CSV « fichier;equipement;attribut;valeur »), il
mesure aussi l'essentiel : la part des valeurs annoncées « confirmées » ou « exactes » qui sont
réellement justes, et les valeurs attendues que le relevé a manquées.

Sans vérité, le banc écrit « verite-a-completer.csv » : la liste de ce qu'il a relevé, à corriger
à la main (valeur juste dans la dernière colonne), puis à redonner avec --verite.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .facts import FactStore, attr_key, entity_key, value_key
from .ingest import KINDS, Processors, _page_image, extract_file

TRUSTED = ("exacte", "officielle", "confirmée")


@dataclass
class FileResult:
    path: str
    seconds: float = 0.0
    methods: Counter = field(default_factory=Counter)
    status: Counter = field(default_factory=Counter)
    reread: Counter = field(default_factory=Counter)
    error: str = ""


@dataclass
class TruthScore:
    checked: Counter = field(default_factory=Counter)  # statut → valeurs comparées à la vérité
    right: Counter = field(default_factory=Counter)  # statut → valeurs justes
    wrong: list[tuple] = field(default_factory=list)  # (fichier, entité, attribut, relevé, statut, attendu)
    missed: list[tuple] = field(default_factory=list)  # (fichier, entité, attribut, attendu)


def bench_kind(path: str) -> str | None:
    kind = KINDS.get(Path(path).suffix.lower())
    return kind if kind in ("pdf", "cad", "office") else None


def run_bench(files: list[tuple[str, Path]], proc: Processors, facts: FactStore, reread: bool = True,
              progress: Callable[[str], None] = print) -> list[FileResult]:
    """files : (chemin Nextcloud, copie locale). Le moteur de proc.facts doit écrire dans `facts`."""
    engine = proc.facts
    results = []
    for i, (path, local) in enumerate(files, start=1):
        res = FileResult(path)
        progress(f"[{i}/{len(files)}] {path}")
        t0 = time.monotonic()
        try:
            kind = bench_kind(path)
            pages = extract_file(kind, local, proc, lambda: None)
            res.methods.update(p.method for p in pages)
            res.status.update(engine.process_file(f"banc-{i}", path, Path(path).name, ["banc"], pages))
            if reread and kind in ("pdf", "cad"):
                images: dict[str, bytes | None] = {}
                for row in facts.disagreements_to_reread(1):
                    if row["file_id"] != f"banc-{i}":
                        continue
                    if row["loc"] not in images:
                        images[row["loc"]] = _page_image(kind, local, row["loc"], proc)
                    if images[row["loc"]] is not None:
                        res.reread[engine.reread(row, images[row["loc"]])] += 1
        except Exception as e:  # un fichier en échec n'arrête pas le banc
            res.error = f"{type(e).__name__}: {e}"[:300]
        res.seconds = time.monotonic() - t0
        results.append(res)
    return results


def load_truth(path: str | Path) -> dict[tuple[str, str, str], tuple[str, str, str, str]]:
    """CSV « fichier;equipement;attribut;valeur » (séparateur ; ou ,). Le fichier est son nom seul.
    Une colonne « valeur_juste » non vide (modèle verite-a-completer.csv) remplace « valeur »."""
    text = Path(path).read_text(encoding="utf-8-sig")
    dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=";,")
    out = {}
    for row in csv.DictReader(text.splitlines(), dialect=dialect):
        row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        value = row.get("valeur_juste") or row.get("valeur", "")
        if not (row.get("fichier") and row.get("equipement") and row.get("attribut") and value):
            continue
        name = Path(row["fichier"]).name
        out[(name.lower(), entity_key(row["equipement"]), attr_key(row["attribut"]))] = (
            name, row["equipement"], row["attribut"], value)
    return out


def score(facts: FactStore, truth: dict) -> TruthScore:
    sc = TruthScore()
    seen = set()
    for r in facts.db.execute("SELECT * FROM facts ORDER BY path, loc"):
        key = (r["name"].lower(), r["ekey"], r["akey"])
        if key not in truth:
            continue
        seen.add(key)
        name, ent, att, expected = truth[key]
        sc.checked[r["status"]] += 1
        if r["vkey"] == value_key(expected, att):
            sc.right[r["status"]] += 1
        else:
            sc.wrong.append((name, r["entity"], r["attribute"], r["value"], r["status"], expected))
    sc.missed = [(n, e, a, v) for key, (n, e, a, v) in sorted(truth.items()) if key not in seen]
    return sc


def write_truth_template(facts: FactStore, path: Path) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["fichier", "equipement", "attribut", "valeur", "statut", "page", "valeur_juste"])
        for r in facts.db.execute("SELECT * FROM facts ORDER BY path, loc, entity, attribute"):
            w.writerow([r["name"], r["entity"], r["attribute"], r["value"], r["status"], r["loc"], ""])


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f} %" if b else "—"


def report(results: list[FileResult], facts: FactStore, models: dict[str, str], sc: TruthScore | None,
           reread: bool) -> str:
    total = Counter()
    for r in results:
        total.update(r.status)
    rr = Counter()
    for r in results:
        rr.update(r.reread)
    lines = [f"# Banc d'essai de fiabilité — {dt.datetime.now():%d/%m/%Y %H:%M}", "",
             "Modèles : " + " ; ".join(f"{k} = {v or 'désactivé'}" for k, v in models.items()), "",
             "| Fichier | Durée | Pages (méthode) | Valeurs par statut | Relecture | Erreur |",
             "| --- | --- | --- | --- | --- | --- |"]
    for r in results:
        meth = ", ".join(f"{n} {m}" for m, n in sorted(r.methods.items())) or "—"
        stat = ", ".join(f"{n} {s}" for s, n in sorted(r.status.items())) or "aucune"
        rel = ", ".join(f"{n} {s}" for s, n in sorted(r.reread.items())) or "—"
        lines.append(f"| {Path(r.path).name} | {r.seconds:.0f} s | {meth} | {stat} | {rel} | {r.error or ''} |")
    n = sum(total.values())
    lines += ["", f"**Total** : {n} valeurs relevées en {sum(r.seconds for r in results) / 60:.1f} min — "
              + ", ".join(f"{k} {v} ({_pct(v, n)})" for k, v in sorted(total.items()))]
    if reread:
        lines.append(f"Relecture ciblée des désaccords : {rr['tranchée']} tranchée(s), "
                     f"{rr['désaccord']} toujours en désaccord.")
    dis = facts.disagreements()
    if dis:
        lines += ["", "## Valeurs en désaccord (à vérifier sur le document)"]
        for r in dis[:60]:
            alts = ", ".join(json.loads(r["alternatives"] or "[]"))
            lines.append(f"- {r['name']}, {r['loc']} — {r['entity']} / {r['attribute']} : {r['value']} ou {alts}")
    if sc is not None:
        trusted = sum(sc.checked[s] for s in TRUSTED)
        trusted_ok = sum(sc.right[s] for s in TRUSTED)
        checked = sum(sc.checked.values())
        lines += ["", "## Comparaison avec la vérité", "",
                  f"**Valeurs annoncées fiables (exacte, confirmée) justes : {trusted_ok}/{trusted} "
                  f"({_pct(trusted_ok, trusted)})** — c'est le chiffre qui compte : Atlas les présente sans réserve.",
                  f"Toutes valeurs comparées : {sum(sc.right.values())}/{checked} justes ({_pct(sum(sc.right.values()), checked)}).",
                  "", "| Statut | Comparées | Justes |", "| --- | --- | --- |"]
        for s in sorted(sc.checked):
            lines.append(f"| {s} | {sc.checked[s]} | {sc.right[s]} ({_pct(sc.right[s], sc.checked[s])}) |")
        if sc.wrong:
            lines += ["", "### Valeurs fausses"]
            lines += [f"- {f} — {e} / {a} : relevé « {v} » ({s}), attendu « {x} »"
                      + (" ⚠️ annoncée fiable" if s in TRUSTED else "") for f, e, a, v, s, x in sc.wrong]
        if sc.missed:
            lines += ["", f"### Valeurs attendues non relevées ({len(sc.missed)})"]
            lines += [f"- {f} — {e} / {a} : {v}" for f, e, a, v in sc.missed[:80]]
    return "\n".join(lines) + "\n"
