"""Règles de droits : quel groupe LDAP peut voir quel dossier.

Fichier YAML (config/acl.yaml) :

    default: []                      # groupes autorisés si aucune règle ne correspond (vide = personne)
    admin_groups: [admin]            # voient tout
    rules:
      - path: "/Base de connaissances"
        groups: [kb-tous]
      - path: "/Base de connaissances/Sécurité"
        groups: [kb-securite]

La règle au préfixe le plus long l'emporte (un sous-dossier remplace la règle du parent,
il ne s'y ajoute pas). Par défaut, tout est refusé.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

ALL = "__admin__"  # groupe technique posé sur tous les documents pour les admins


@dataclass
class Acl:
    rules: list[tuple[str, list[str]]] = field(default_factory=list)
    default: list[str] = field(default_factory=list)
    admin_groups: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> "Acl":
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(
                f"Fichier de droits introuvable : {p}. Copiez config/acl.example.yaml."
            )
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        rules = [
            ("/" + str(r["path"]).strip("/"), [str(g) for g in r.get("groups", [])])
            for r in data.get("rules", [])
        ]
        rules.sort(key=lambda r: len(r[0]), reverse=True)
        return cls(
            rules=rules,
            default=[str(g) for g in data.get("default", [])],
            admin_groups=[str(g) for g in data.get("admin_groups", [])],
        )

    def groups_for(self, path: str) -> list[str]:
        """Groupes autorisés à lire ce document (stockés dans l'index)."""
        p = "/" + path.strip("/")
        for prefix, groups in self.rules:
            if p == prefix or p.startswith(prefix + "/") or prefix == "/":
                return sorted(set(groups) | {ALL})
        return sorted(set(self.default) | {ALL})

    def effective(self, user_groups: list[str]) -> list[str]:
        """Groupes à utiliser comme filtre de recherche pour un utilisateur."""
        eff = set(user_groups)
        if eff & set(self.admin_groups):
            eff.add(ALL)
        return sorted(eff)
