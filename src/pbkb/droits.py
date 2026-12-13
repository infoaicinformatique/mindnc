"""Contrôle des droits par domaine (finance, RH, technique…) : `pbkb droits`.

Trois usages, sans rien modifier :

- `pbkb droits` : bilan de config/acl.yaml face à l'index (documents par domaine, dossiers sans
  règle propre, droits qui seront mis à jour à la prochaine indexation, groupes inconnus) ;
- `pbkb droits --user <identifiant ou e-mail>` : ce que voit une personne, domaine par domaine ;
- `pbkb droits --profils config/profils.yaml` : vérifie, pour un compte de chaque profil, les
  domaines qu'il doit voir et ceux qu'il ne doit pas voir (code de sortie 1 en cas d'écart).

Les documents comptés sont ceux de data/state.json (un enregistrement par document indexé, avec
les groupes écrits dans l'index), sans aucun nom de fichier affiché.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .acl import ALL, Acl, can_see


def _norm(path: str) -> str:
    return "/" + str(path).strip().strip("/")


def _under(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def rule_of(acl: Acl, path: str) -> str | None:
    """Chemin de la règle qui s'applique à ce document (la plus longue), ou None (règle par défaut)."""
    p = _norm(path)
    for prefix, _groups in acl.rules:  # triées de la plus longue à la plus courte
        if _under(p, prefix):
            return prefix
    return None


def load_index(state_file: str | Path) -> dict[str, dict]:
    """Documents indexés : file_id -> {path, groups}. Vide si l'index n'a jamais été construit."""
    try:
        files = json.loads(Path(state_file).read_text(encoding="utf-8")).get("files", {})
    except (OSError, ValueError):
        return {}
    return {fid: d for fid, d in files.items() if isinstance(d, dict) and d.get("path")}


@dataclass
class Audit:
    per_rule: Counter = field(default_factory=Counter)  # règle (None = défaut) -> documents
    uncovered: Counter = field(default_factory=Counter)  # dossier de domaine sans règle propre -> documents
    stale: int = 0  # documents dont les droits dans l'index diffèrent d'acl.yaml
    unknown_groups: list[str] = field(default_factory=list)  # groupes d'acl.yaml portés par aucun compte
    outside_roots: list[str] = field(default_factory=list)  # règles hors des dossiers indexés


def audit(acl: Acl, index: dict[str, dict], roots: list[str], known_groups: set[str] | None = None) -> Audit:
    """Bilan des droits.

    Un « dossier de domaine » est un sous-dossier direct d'un dossier indexé (PBKB_NEXTCLOUD_ROOTS).
    S'il n'a pas de règle à lui, il hérite de celle du dossier indexé (ou de `default`) : c'est
    ainsi qu'un nouveau dossier Finance deviendrait lisible par tous. On le signale."""
    a = Audit()
    roots = [_norm(r) for r in roots]
    for d in index.values():
        path = _norm(d["path"])
        rule = rule_of(acl, path)
        a.per_rule[rule] += 1
        if sorted(d.get("groups") or []) != acl.groups_for(path):
            a.stale += 1
        for root in roots:
            if path.startswith(root + "/"):
                rest = path[len(root) + 1:].split("/")
                if len(rest) > 1:  # document dans un sous-dossier : rest[0] est le dossier de domaine
                    domain = f"{root}/{rest[0]}"
                    if rule is None or len(rule) < len(domain):
                        a.uncovered[domain] += 1
                break
    if known_groups is not None:
        # (admin_groups non contrôlés : un sous-admin ne voit en général pas les comptes administrateurs)
        used = {g for _p, gs in acl.rules for g in gs} | set(acl.default)
        a.unknown_groups = sorted(used - set(known_groups))
    a.outside_roots = [p for p, _g in acl.rules if roots and not any(_under(p, r) or _under(r, p) for r in roots)]
    return a


def format_audit(acl: Acl, a: Audit) -> str:
    lines = ["Domaines (règles de config/acl.yaml) :"]
    for prefix, groups in sorted(acl.rules):
        lines.append(f"  {prefix}\n      groupes : {', '.join(groups) or 'personne'}"
                     f" — {a.per_rule.get(prefix, 0)} document(s) indexé(s)")
    lines.append(f"  (sans règle → défaut : {', '.join(acl.default) or 'personne'})"
                 f" — {a.per_rule.get(None, 0)} document(s) indexé(s)")
    lines.append(f"Administrateurs (voient tout) : {', '.join(acl.admin_groups) or 'aucun'}")
    warn = []
    for folder, n in sorted(a.uncovered.items()):
        warn.append(f"⚠ {folder} n'a pas de règle à lui ({n} document(s)) : il hérite des droits du dossier "
                    "parent. Ajoutez une règle si c'est un domaine à part (finance, RH…).")
    if a.stale:
        warn.append(f"⚠ {a.stale} document(s) ont encore les anciens droits dans l'index : ils seront mis à "
                    "jour à la prochaine indexation (nuit, ou `pbkb ingest`).")
    for g in a.unknown_groups:
        warn.append(f"⚠ groupe « {g} » : aucun compte Nextcloud visible n'en fait partie (faute de frappe, "
                    "groupe vide, ou membres hors des groupes administrés par le compte de service ?).")
    for p in a.outside_roots:
        warn.append(f"⚠ règle {p} : hors des dossiers indexés (PBKB_NEXTCLOUD_ROOTS), sans effet.")
    lines += warn or ["✔ Aucun problème détecté."]
    return "\n".join(lines)


def access(acl: Acl, user_groups: list[str]) -> list[tuple[str, bool]]:
    """Pour chaque domaine (règle), la personne peut-elle le lire ?"""
    eff = acl.effective(user_groups)
    return [(prefix, can_see(acl.groups_for(prefix), eff)) for prefix, _g in sorted(acl.rules)]


def visible_count(acl: Acl, index: dict[str, dict], user_groups: list[str]) -> int:
    eff = acl.effective(user_groups)
    return sum(1 for d in index.values() if can_see(d.get("groups") or [], eff))


def format_user(who: str, uid: str, groups: list[str], acl: Acl, index: dict[str, dict]) -> str:
    lines = [f"Compte Nextcloud : {uid}" + (f" (trouvé par l'e-mail {who})" if who != uid else ""),
             f"Groupes : {', '.join(groups) or 'aucun'}"]
    if set(groups) & set(acl.admin_groups):
        lines.append("Administrateur de la base : voit tout.")
    for prefix, ok in access(acl, groups):
        lines.append(f"  {'✔' if ok else '✘'} {prefix}")
    lines.append(f"Documents indexés lisibles : {visible_count(acl, index, groups)} sur {len(index)}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------ profils de test
@dataclass
class Profile:
    nom: str
    compte: str
    voit: list[str]
    ne_voit_pas: list[str]


def load_profiles(path: str | Path) -> list[Profile]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Fichier de profils introuvable : {p}. Copiez config/profils.example.yaml.")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return [Profile(nom=str(x.get("nom") or x.get("compte")), compte=str(x["compte"]),
                    voit=[_norm(v) for v in x.get("voit") or []],
                    ne_voit_pas=[_norm(v) for v in x.get("ne_voit_pas") or []])
            for x in data.get("profils") or []]


@dataclass
class ProfileResult:
    profile: Profile
    uid: str | None = None
    groups: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # écarts constatés
    documents: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors


def check_profile(pr: Profile, acl: Acl, resolve, index: dict[str, dict], search=None) -> ProfileResult:
    """resolve(compte) -> (uid, groupes) ; search(groupes effectifs) -> chemins des extraits trouvés
    (facultatif : recherche réelle dans Qdrant, pour vérifier aussi l'index)."""
    res = ProfileResult(pr)
    try:
        res.uid, res.groups = resolve(pr.compte)
    except Exception as e:  # compte introuvable, Nextcloud injoignable…
        res.errors.append(f"compte {pr.compte} : {e}")
        return res
    eff = acl.effective(res.groups)
    for path in pr.voit:
        if not can_see(acl.groups_for(path), eff):
            res.errors.append(f"devrait voir {path}, mais ne le voit pas")
    for path in pr.ne_voit_pas:
        if can_see(acl.groups_for(path), eff):
            res.errors.append(f"ne devrait pas voir {path}, mais le voit")
        # un sous-dossier peut être ouvert plus largement que son parent : on le signale aussi
        for prefix, _g in acl.rules:
            allowed = any(_under(prefix, v) and len(v) > len(path) for v in pr.voit)  # exception voulue
            if prefix != path and _under(prefix, path) and not allowed and can_see(acl.groups_for(prefix), eff):
                res.errors.append(f"ne devrait pas voir {path}, mais voit son sous-dossier {prefix}")
    for doc in index.values():
        doc_path = _norm(doc["path"])
        if can_see(doc.get("groups") or [], eff):
            res.documents += 1
            if _forbidden(doc_path, pr):
                res.errors.append(f"l'index lui donne encore un document de {_domain_of(doc_path, pr.ne_voit_pas)}"
                                  " (droits mis à jour à la prochaine indexation)")
    if search is not None:
        for path in search(eff):
            p = _norm(path)
            if _forbidden(p, pr):
                res.errors.append(f"la recherche lui renvoie un extrait de {_domain_of(p, pr.ne_voit_pas)}")
    # même message une seule fois
    res.errors = list(dict.fromkeys(res.errors))
    return res


def _forbidden(path: str, pr: Profile) -> bool:
    """Le document est-il dans un domaine interdit au profil (hors exception plus précise de `voit`) ?"""
    no = max((x for x in pr.ne_voit_pas if _under(path, x)), key=len, default=None)
    yes = max((v for v in pr.voit if _under(path, v)), key=len, default=None)
    return no is not None and (yes is None or len(yes) < len(no))


def _domain_of(path: str, prefixes: list[str]) -> str:
    return max((x for x in prefixes if _under(path, x)), key=len, default=path)


def format_profiles(results: list[ProfileResult]) -> str:
    lines = []
    for r in results:
        head = f"{'✔' if r.ok else '✘'} {r.profile.nom} ({r.profile.compte}"
        head += f" → {r.uid})" if r.uid and r.uid != r.profile.compte else ")"
        lines.append(head)
        if r.uid is not None:
            lines.append(f"    groupes : {', '.join(r.groups) or 'aucun'} — {r.documents} documents lisibles")
        lines += [f"    ✘ {e}" for e in r.errors]
    bad = sum(not r.ok for r in results)
    lines.append(f"{len(results) - bad} profils conformes sur {len(results)}." if results else "Aucun profil.")
    return "\n".join(lines)


def known_groups_from(nc) -> set[str]:
    """Groupes portés par au moins un compte visible du compte admin/sous-admin."""
    import time

    nc._email_index(time.monotonic(), 0)  # remplit aussi le cache des groupes de chaque compte
    return {g for _t, gs in nc._group_cache.values() for g in gs} | {ALL}
