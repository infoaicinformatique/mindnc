"""Correspondance comptes WhatsApp du pont (mautrix-whatsapp) → comptes Nextcloud.

Le pont représente chaque contact WhatsApp par un compte « fantôme » du serveur du chat :
@whatsapp_<numéro>:serveur, ou @whatsapp_lid-<identifiant>:serveur quand WhatsApp ne donne
qu'un identifiant interne (LID). La base du pont garde, pour chaque LID, le numéro vérifié par
WhatsApp (table whatsmeow_lid_map). On relie ce numéro au téléphone de la fiche Nextcloud
(annuaire AD) : seul un numéro porté par un et un seul compte donne des droits.
"""

from __future__ import annotations

import json
import re

import yaml


def normalize_phone(raw: str, default_cc: str = "33") -> str:
    """Numéro en chiffres avec indicatif, sans « + » (33612345678) ; "" si illisible.
    « 06 12 34 56 78 », « +33 6 12… », « 0033 6… » et « 33612345678 » donnent la même chose."""
    s = raw.strip()
    if not s:
        return ""
    plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    if plus:
        pass
    elif digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 10:
        digits = default_cc + digits[1:]
    return digits if 8 <= len(digits) <= 15 else ""


def _jid_user(value: str) -> str:
    """Partie « utilisateur » d'un JID WhatsApp : 33612345678@s.whatsapp.net:12 → 33612345678."""
    return str(value).split("@", 1)[0].split(":", 1)[0].strip()


def load_lid_map(text: str) -> dict[str, str]:
    """LID -> numéro, depuis du JSON ({"lid": "pn", …} ou [{"lid":…, "pn":…}, …])."""
    data = json.loads(text or "{}") or {}
    if isinstance(data, list):
        data = {d.get("lid"): d.get("pn") for d in data if isinstance(d, dict)}
    out = {}
    for lid, pn in data.items():
        lid, pn = _jid_user(lid or ""), _jid_user(pn or "")
        if lid and pn:
            out[lid] = pn
    return out


def build_map(lid_map: dict[str, str], phones: dict[str, list[str]], server: str,
              prefix: str = "whatsapp_") -> tuple[dict[str, str], dict[str, list[str]]]:
    """(@fantôme -> uid Nextcloud, bilan). Un numéro porté par plusieurs comptes n'est relié à
    personne (« ambigus ») : on ne choisit jamais entre deux personnes."""
    mapping: dict[str, str] = {}
    report: dict[str, list[str]] = {"ambigus": [], "lid_sans_compte": []}
    for phone, uids in sorted(phones.items()):
        if len(set(uids)) != 1:
            report["ambigus"].append(phone)
            continue
        mapping[f"@{prefix}{phone}:{server}"] = uids[0]
    for lid, pn in sorted(lid_map.items()):
        phone = normalize_phone("+" + pn)
        uids = phones.get(phone) or []
        if len(set(uids)) == 1:
            mapping[f"@{prefix}lid-{lid}:{server}"] = uids[0]
        elif not uids:
            report["lid_sans_compte"].append(lid)
    return mapping, report


def render_yaml(mapping: dict[str, str]) -> str:
    head = ("# Écrit par `pbkb whatsapp-comptes` (deploy/sync-whatsapp-users.sh) : ne pas modifier à la main.\n"
            "# Compte fantôme WhatsApp du pont → identifiant Nextcloud (téléphone de la fiche = numéro WhatsApp).\n")
    return head + (yaml.safe_dump(dict(sorted(mapping.items())), allow_unicode=True, sort_keys=False)
                   if mapping else "{}\n")
