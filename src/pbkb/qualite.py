"""Contrôle de la qualité des réponses (« pbkb qualite »).

Un jeu de questions types (config/questions-qualite.yaml), chacune avec ce qu'on attend : les
documents qui doivent servir de source, les mots qui doivent figurer dans la réponse, ceux qui ne
doivent pas y figurer, ou un refus (question hors de la base, ou posée sans les droits). La commande
pose chaque question exactement comme Atlas et Open WebUI (mêmes droits, même recherche, même
modèle), note chaque critère, et compare au passage précédent pour signaler les régressions.

Critères notés pour une question (seuls ceux qui sont renseignés comptent) :
- réponse   : la base répond au lieu de dire qu'elle ne trouve pas (sauf « refus_accepte: true ») ;
- recherche : au moins une source attendue parmi les extraits retrouvés (chaque mot de la source
              attendue doit figurer dans le chemin ou le nom du document, dans n'importe quel ordre) ;
- citation  : au moins une source attendue parmi les sources citées dans la réponse ;
- contenu   : tous les mots attendus sont présents (une liste = l'un des mots au choix) ;
- exclusion : aucun mot interdit (valeur fausse connue, autre domaine…) ;
- refus     : pour « attendu: refus », la réponse commence par dire qu'elle ne trouve pas (les extraits
              écartés qu'elle cite ensuite ne comptent pas) ;
- sourcée   : sans autre critère de source, la réponse cite au moins un document ;
- juge      : avec --juge et une réponse de référence, le modèle compare (note 0, 1 ou 2).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import yaml

REFUS = ("je ne trouve pas", "aucun document", "je ne peux pas repondre", "n'avez acces a aucun",
         "ne permettent pas de repondre")


def norm(text: str) -> str:
    """Minuscules, sans accents, apostrophes droites, espaces simples : comparaison tolérante."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = t.replace("’", "'").replace(" ", " ")
    return re.sub(r"\s+", " ", t)


@dataclass
class Question:
    id: str
    question: str
    domaine: str = "Général"
    groupes: list[str] = field(default_factory=list)
    utilisateur: str = ""        # uid Nextcloud dont on applique les droits
    email: str = ""              # ou adresse e-mail du compte Nextcloud
    sources: list[str] = field(default_factory=list)      # morceaux du chemin ou du nom des documents attendus
    contient: list = field(default_factory=list)          # mot, ou liste de mots au choix
    exclut: list[str] = field(default_factory=list)
    attendu: str = ""            # "refus" : la base ne doit pas répondre
    reponse: str = ""            # réponse de référence (relecture humaine et --juge)
    refus_accepte: bool = False  # « je ne trouve pas » est aussi une bonne réponse (ex. secret masqué)
    a_valider: bool = False      # question proposée, attendus pas encore confirmés par un humain
    actif: bool = True


def load_questions(path: str | Path) -> list[Question]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Jeu de questions introuvable : {p}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    defaut = data.get("defaut") or {}
    out, seen = [], set()
    for raw in data.get("questions") or []:
        item = {**defaut, **raw}
        known = {k: item[k] for k in Question.__dataclass_fields__ if k in item}
        q = Question(**known)
        q.id = str(q.id)
        if q.id in seen:
            raise ValueError(f"Identifiant de question en double : {q.id}")
        seen.add(q.id)
        q.groupes = [str(g) for g in q.groupes or []]
        q.sources = [str(s) for s in q.sources or []]
        q.exclut = [str(s) for s in q.exclut or []]
        q.contient = [[str(x) for x in c] if isinstance(c, list) else str(c) for c in q.contient or []]
        out.append(q)
    return out


@dataclass
class Result:
    id: str
    domaine: str
    question: str
    criteres: dict[str, bool] = field(default_factory=dict)
    details: dict[str, str] = field(default_factory=dict)
    reponse: str = ""
    sources_citees: list[str] = field(default_factory=list)
    secondes: float = 0.0
    erreur: str = ""
    a_valider: bool = False

    @property
    def score(self) -> float:
        if self.erreur:
            return 0.0
        return sum(self.criteres.values()) / len(self.criteres) if self.criteres else 0.0

    @property
    def etat(self) -> str:
        if self.erreur:
            return "ERREUR"
        if self.criteres and all(self.criteres.values()):
            return "OK"
        return "PARTIEL" if self.score >= 0.5 else "ÉCHEC"


def _matches(expected: str, hit) -> bool:
    """Chaque mot attendu figure dans le chemin ou le nom du document, dans n'importe quel ordre :
    « CFA R+2 » reconnaît « PLAN DOE CFA - PALM BEACH - R+2-Z1.pdf »."""
    where = norm(getattr(hit, "path", "")) + " " + norm(getattr(hit, "name", ""))
    return all(w in where for w in norm(expected).split())


def _found(expected: list[str], hits) -> list[str]:
    return [e for e in expected if any(_matches(e, h) for h in hits)]


def body(answer_text: str) -> str:
    """Texte de la réponse sans la liste « Sources » (dont les noms de fichiers fausseraient le contenu)."""
    return answer_text.split("**Sources**")[0]


def is_refusal(answer_text: str) -> bool:
    """La réponse commence par dire qu'elle ne trouve pas. Le modèle cite souvent ensuite les extraits
    qu'il a écartés (« les extraits concernent un devis… [1] ») : ces citations n'annulent pas le refus."""
    t = norm(body(answer_text)).strip()
    return any(r in t[:250] for r in REFUS)


def score_question(q: Question, answer_text: str, cited: list, retrieved: list) -> tuple[dict, dict]:
    crit, det = {}, {}
    text = norm(body(answer_text))
    refused = is_refusal(answer_text)
    if q.attendu == "refus":
        crit["refus"] = refused
        det["refus"] = ("refus correct" + (f" ({len(cited)} extrait(s) écarté(s) cité(s))" if cited else "")
                        if refused else f"a répondu au lieu de refuser ({len(cited)} source(s) citée(s))")
        return crit, det
    if not q.refus_accepte:
        crit["réponse"] = not refused
        det["réponse"] = "la base n'a pas su répondre" if refused else "réponse donnée"
    if q.sources:
        got = _found(q.sources, retrieved)
        crit["recherche"] = bool(got)
        det["recherche"] = f"{len(got)}/{len(q.sources)} source(s) attendue(s) retrouvée(s)" + (
            f" ; manquent : {', '.join(s for s in q.sources if s not in got)}" if len(got) < len(q.sources) else "")
        got = _found(q.sources, cited)
        crit["citation"] = bool(got)
        det["citation"] = f"{len(got)}/{len(q.sources)} citée(s)" + (
            f" : {', '.join(got)}" if got else "")
    else:
        crit["sourcée"] = bool(cited)
        det["sourcée"] = f"{len(cited)} source(s) citée(s)"
    if q.contient:
        missing = []
        for c in q.contient:
            alts = c if isinstance(c, list) else [c]
            if not any(norm(a) in text for a in alts):
                missing.append(" ou ".join(alts))
        crit["contenu"] = not missing
        det["contenu"] = "tous les mots attendus" if not missing else "manque : " + " ; ".join(missing)
    if q.exclut:
        bad = [x for x in q.exclut if norm(x) in text]
        crit["exclusion"] = not bad
        det["exclusion"] = "aucun mot interdit" if not bad else "contient : " + ", ".join(bad)
    return crit, det


JUGE = """Tu compares la réponse d'un assistant documentaire à une réponse de référence rédigée par un humain.
Note 2 si la réponse donne l'essentiel de la référence sans erreur, 1 si elle est incomplète mais sans erreur,
0 si elle se trompe, contredit la référence ou ne répond pas. Les détails supplémentaires exacts ne pénalisent pas.
Réponds uniquement en JSON : {"note": 0|1|2, "motif": "une phrase"}"""


def judge(chat: Callable[[list[dict]], str], q: Question, answer_text: str) -> tuple[int, str]:
    out = chat([{"role": "system", "content": JUGE},
                {"role": "user", "content": f"Question : {q.question}\n\nRéférence : {q.reponse}\n\n"
                                            f"Réponse de l'assistant : {body(answer_text)}"}])
    out = re.sub(r"<think>.*?</think>", "", out or "", flags=re.S)
    m = re.search(r"\{.*\}", out, flags=re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
        return max(0, min(2, int(d.get("note", 0)))), str(d.get("motif", "")).strip()
    except (ValueError, TypeError):
        return 0, f"verdict illisible : {out[:120]}"


def run(questions: list[Question], groups_for: Callable[[Question], list[str]],
        ask: Callable[[str, list[str]], object], retrieve: Callable[[str, list[str]], list],
        chat: Callable[[list[dict]], str] | None = None, progress: Callable[[str], None] = print) -> list[Result]:
    """ask(question, groupes) → Answer (texte + sources citées) ; retrieve(question, groupes) → extraits."""
    results = []
    for i, q in enumerate(questions, start=1):
        r = Result(q.id, q.domaine, q.question, a_valider=q.a_valider)
        t0 = time.monotonic()
        try:
            groups = groups_for(q)
            retrieved = retrieve(q.question, groups) if groups and q.sources else []
            a = ask(q.question, groups)
            cited = list(getattr(a, "sources", []) or [])
            r.reponse = a.text
            r.sources_citees = [f"{h.name}, {h.label}" for h in cited]
            r.criteres, r.details = score_question(q, a.text, cited, retrieved)
            if chat is not None and q.reponse and q.attendu != "refus":
                note, motif = judge(chat, q, a.text)
                r.criteres["juge"] = note == 2
                r.details["juge"] = f"{note}/2 — {motif}"
        except Exception as e:  # une question en erreur ne doit pas arrêter le passage
            r.erreur = f"{type(e).__name__}: {e}"
        r.secondes = time.monotonic() - t0
        results.append(r)
        progress(f"[{i}/{len(questions)}] {r.etat:7} {q.id} ({r.secondes:.0f} s)")
    return results


def save(results: list[Result], out: Path, meta: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    data = {"meta": meta, "resultats": [{**asdict(r), "score": r.score, "etat": r.etat} for r in results]}
    (out / "resultats.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def previous(base: Path, current: Path | None = None) -> dict[str, dict] | None:
    """Résultats du dernier passage précédent (dossier data/qualite/<date>), par identifiant."""
    runs = sorted(p for p in base.glob("*/resultats.json") if current is None or p.parent != current)
    if not runs:
        return None
    data = json.loads(runs[-1].read_text(encoding="utf-8"))
    return {r["id"]: r | {"_run": runs[-1].parent.name} for r in data.get("resultats", [])}


def compare(results: list[Result], before: dict[str, dict] | None) -> tuple[list[tuple], list[tuple]]:
    """(régressions, progrès) : (id, état avant, état maintenant, critères perdus ou gagnés).

    Seuls les critères notés dans les deux passages comptent : un critère ajouté au barème (ou une
    question modifiée) ne crée pas de fausse régression."""
    worse, better = [], []
    if not before:
        return worse, better
    for r in results:
        b = before.get(r.id)
        if not b:
            continue
        was = b.get("etat", "?")
        if r.erreur and not b.get("erreur"):
            worse.append((r.id, was, r.etat, ["erreur"]))
            continue
        if b.get("erreur") and not r.erreur:
            better.append((r.id, was, r.etat, ["plus d'erreur"]))
            continue
        old = b.get("criteres", {})
        common = [k for k in r.criteres if k in old]
        lost = [k for k in common if old[k] and not r.criteres[k]]
        won = [k for k in common if r.criteres[k] and not old[k]]
        if lost:
            worse.append((r.id, was, r.etat, lost))
        elif won:
            better.append((r.id, was, r.etat, won))
    return worse, better


def _pct(x: float) -> str:
    return f"{100 * x:.0f} %"


def report(results: list[Result], meta: dict, worse: list[tuple], better: list[tuple],
           before_run: str = "") -> str:
    n = len(results)
    total = sum(r.score for r in results) / n if n else 0.0
    ok = sum(r.etat == "OK" for r in results)
    lines = [f"# Qualité des réponses — {meta.get('date', '')}", "",
             f"**Score global : {_pct(total)}** — {ok}/{n} question(s) entièrement réussie(s).",
             "Modèles : " + " ; ".join(f"{k} = {v}" for k, v in meta.get("modeles", {}).items()), ""]
    if before_run:
        if worse:
            lines.append(f"**⚠️ {len(worse)} régression(s)** par rapport au passage du {before_run} :")
            lines += [f"- {i} : {a} → {b}" + (f" (perdu : {', '.join(c)})" if c else "") for i, a, b, c in worse]
        else:
            lines.append(f"Aucune régression par rapport au passage du {before_run}.")
        if better:
            lines.append(f"Progrès ({len(better)}) : " + ", ".join(f"{i} ({a} → {b})" for i, a, b, _ in better))
        lines.append("")
    doms: dict[str, list[Result]] = {}
    for r in results:
        doms.setdefault(r.domaine, []).append(r)
    lines += ["| Domaine | Questions | Score | Réussies |", "| --- | --- | --- | --- |"]
    for d, rs in sorted(doms.items()):
        lines.append(f"| {d} | {len(rs)} | {_pct(sum(r.score for r in rs) / len(rs))} | "
                     f"{sum(r.etat == 'OK' for r in rs)} |")
    lines += ["", "| Question | Domaine | État | Score | Critères | Durée |", "| --- | --- | --- | --- | --- | --- |"]
    for r in results:
        crit = ", ".join(f"{'✅' if v else '❌'} {k}" for k, v in r.criteres.items()) or r.erreur
        flag = " *(à valider)*" if r.a_valider else ""
        lines.append(f"| {r.id}{flag} | {r.domaine} | {r.etat} | {_pct(r.score)} | {crit} | {r.secondes:.0f} s |")
    lines += ["", "## Détail des questions non réussies", ""]
    misses = [r for r in results if r.etat != "OK"]
    if not misses:
        lines.append("Toutes les questions sont réussies.")
    for r in misses:
        lines += [f"### {r.id} — {r.etat}", "", f"> {r.question}", ""]
        if r.erreur:
            lines.append(f"Erreur : `{r.erreur}`")
        lines += [f"- {k} : {v}" for k, v in r.details.items()]
        if r.sources_citees:
            lines.append("- sources citées : " + " ; ".join(r.sources_citees))
        excerpt = body(r.reponse).strip().replace("\n", " ")
        if excerpt:
            lines.append(f"- réponse : {excerpt[:600]}{'…' if len(excerpt) > 600 else ''}")
        lines.append("")
    pending = [r.id for r in results if r.a_valider]
    if pending:
        lines += [f"_{len(pending)} question(s) encore à valider (attendus proposés, non confirmés) : "
                  f"{', '.join(pending)}._"]
    return "\n".join(lines).rstrip() + "\n"


def stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")
