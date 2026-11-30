"""Questions sur la base entière (« résume la base », « que contient le dossier X ? »).

La recherche par extraits ne retrouve que quelques passages proches de la question : elle ne
peut pas résumer des milliers de documents. Pour ces questions, Hermès s'appuie sur le
catalogue de l'index (data/state.json) : dossiers, nombre et type de documents, titres des
fichiers, uniquement pour les documents que la personne a le droit de voir. Le modèle en
tire un aperçu des thèmes couverts, en précisant qu'il se fonde sur les titres.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable

from .index_status import KIND_LABEL

OVERVIEW_RE = re.compile(
    r"(r[ée]sum[ée]|r[ée]sumer|synth[èe]se|aper[çc]u|vue d['’ ]ensemble|panorama|inventaire|sommaire|"
    r"que contient|qu['’]y a-t-il|qu['’]est-ce qu['’]il y a|de quoi (?:parle|traite)|quels? (?:sont les )?"
    r"(?:documents|fichiers|th[èe]mes|sujets|dossiers))", re.I)
SCOPE_RE = re.compile(r"\b(base|r[ée]pertoire|dossier|documents|fichiers|documentation|infos?)\b", re.I)

SYSTEM = """Tu es Hermès, l'assistant technique du Palm Beach (Cannes).
On te donne le CATALOGUE de la base de connaissances : dossiers, nombre de documents par type, et titres de fichiers.
Tu n'as PAS le contenu des documents. Rédige en français un aperçu clair :
1. une phrase sur l'étendue (nombre de documents, types) ;
2. les grands thèmes, regroupés par dossier, déduits des noms de dossiers et des titres (équipements, installations, fournisseurs, procédures…) ;
3. termine en proposant 3 exemples de questions précises que l'on peut poser.
N'invente aucun contenu de document : si un thème n'est qu'une supposition à partir d'un titre, présente-le comme tel. Reste concis (20 lignes maximum)."""


def is_overview(question: str) -> bool:
    return bool(OVERVIEW_RE.search(question) and SCOPE_RE.search(question))


def _visible_files(groups: list[str], data_dir: Path) -> list[dict]:
    state = data_dir / "state.json"
    try:
        files = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    except (OSError, ValueError):
        files = {}
    allowed = set(groups)
    return [f for f in files.values() if set(f.get("groups") or []) & allowed and f.get("path")]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def catalog(groups: list[str], data_dir: str | Path, roots: list[str], question: str = "",
            max_titles: int = 300, per_folder: int = 12) -> tuple[str, int, str]:
    """Catalogue texte des documents visibles. Renvoie (catalogue, nombre de documents, périmètre).
    Si la question nomme un dossier existant, le catalogue se limite à ce dossier."""
    files = _visible_files(groups, Path(data_dir))
    if not files:
        return "", 0, ""
    roots = ["/" + r.strip("/") for r in roots] or ["/"]

    def rel(path: str) -> tuple[str, str]:
        p = "/" + path.strip("/")
        root = next((r for r in roots if p.startswith(r + "/")), "")
        parts = p[len(root):].strip("/").split("/")
        return root, "/".join(parts[:-1])

    # Périmètre : un dossier nommé dans la question (racine ou sous-dossier de 1er niveau)
    q = _norm(question)
    scope = ""
    names = set()
    for f in files:
        root, folder = rel(f["path"])
        names.add(root)
        if folder:
            names.add(f"{root}/{folder.split('/')[0]}")
    for cand in sorted(names, key=len, reverse=True):
        label = _norm(cand.rsplit("/", 1)[-1])
        if label and len(label) > 3 and label in q:
            scope = cand
            break
    if scope:
        files = [f for f in files if ("/" + f["path"].strip("/")).startswith(scope + "/")]

    kinds = Counter(f.get("kind", "?") for f in files)
    by_folder: dict[str, list[str]] = defaultdict(list)
    for f in files:
        root, folder = rel(f["path"])
        top = folder.split("/")[0] if folder else "(racine)"
        if scope and scope != root:
            sub = folder.split("/")
            top = sub[1] if len(sub) > 1 else "(racine du dossier)"
        by_folder[top].append(f["path"].rsplit("/", 1)[-1])
    lines = [f"Documents : {len(files)} (" + ", ".join(f"{n} {KIND_LABEL.get(k, k)}" for k, n in kinds.most_common())
             + ")", f"Dossiers : {len(by_folder)}", ""]
    budget = max_titles
    ordered = sorted(by_folder.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for i, (folder, titles) in enumerate(ordered):
        if budget <= 0:
            rest = ordered[i:]
            lines.append(f"- … et {len(rest)} autre(s) dossier(s) : " + " ; ".join(
                f"{name} ({len(t)})" for name, t in rest[:40]))
            break
        shown = sorted(set(titles))[: max(1, min(per_folder, budget))]
        budget -= len(shown)
        more = f" … (+{len(titles) - len(shown)})" if len(titles) > len(shown) else ""
        lines.append(f"- {folder} ({len(titles)} documents) : " + " ; ".join(shown) + more)
    return "\n".join(lines), len(files), scope


def overview_answer(question: str, groups: list[str], data_dir: str | Path, roots: list[str],
                    chat: Callable[[list[dict]], str], total_hint: str = "") -> str:
    text, n, scope = catalog(groups, data_dir, roots, question)
    if not n:
        return ("Je n'ai encore aucun document indexé que vous puissiez consulter. "
                "Écrivez « état de l'index » pour voir où en est l'indexation.")
    where = f" du dossier « {scope.rsplit('/', 1)[-1]} »" if scope else ""
    reply = chat([{"role": "system", "content": SYSTEM},
                  {"role": "user", "content": f"Catalogue{where} :\n{text}\n\nDemande : {question}"}])
    if not reply.strip():
        reply = "Voici le catalogue des documents que vous pouvez consulter :\n\n" + text
    note = (f"_Aperçu établi à partir des titres et dossiers des {n} document(s) indexé(s){where} que vous pouvez "
            "consulter, pas de leur contenu. Posez une question précise pour une réponse sourcée._")
    if total_hint:
        note += f"\n_{total_hint}_"
    return reply.strip() + "\n\n" + note
