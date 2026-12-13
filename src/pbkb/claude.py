"""Questions complexes : Claude (Anthropic) sur extraits FILTRÉS uniquement.

Avant tout envoi :
1. les extraits des dossiers ou groupes sensibles (plans de sécurité…) sont retirés, même si
   l'utilisateur a le droit de les voir ;
2. mots de passe, codes d'accès, clés et jetons sont masqués dans les extraits restants ;
3. l'envoi est journalisé (qui, quand, quels documents, combien de masquages) dans
   data/claude_audit.jsonl — jamais le texte lui-même.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .store import Hit

log = logging.getLogger("pbkb.claude")

TRIGGERS = re.compile(
    r"\b(approfondi[rs]?|analyse[rz]?|compare[rz]?|comparaison|synth[eè]se|explique en d[ée]tail|"
    r"pourquoi|diagnosti\w*|recommand\w*|que me conseilles)\b|^!claude\b", re.I)
ESCALATE_TOKEN = "[[COMPLEXE]]"

SECRET_PATTERNS = [
    # « mot de passe : xxx », « mdp=xxx », « code alarme 4242 », « PIN 1234 », « clé wifi : xxx »
    re.compile(r"(?i)\b(mot[s]? de passe|mdp|password|passwd|pwd|passphrase|code (?:d['’]acc[eè]s|alarme|porte|"
               r"coffre|digicode)|digicode|code pin|pin|cl[eé] (?:wifi|wpa|wep|api|de licence)|wpa2?(?:-psk)?|"
               r"secret|token|jeton|identifiants?)\b"
               # jusqu'à 3 mots de précision avant « : » (« mot de passe GTB : xxx »), sinon la valeur suit
               # ou un mot de liaison (« le mot de passe est xxx », « le code PIN vaut xxx »)
               r"((?:\s+[^\s:=]+){0,3}\s*[:=]\s*|\s+(?:est|sont|vaut|valent|c['’]est|=)\s+|\s*)(\S+)"),
    re.compile(r"\b(?:sk|pk|ghp|xox[bp]|AKIA)[-_A-Za-z0-9]{16,}\b"),  # clés d'API connues
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
]


# Mots courants qui suivent un mot-clé sans être un secret (« identifiant une baie », « le PIN du lecteur »)
COMMON_WORDS = {"un", "une", "le", "la", "les", "l", "de", "du", "des", "d", "et", "ou", "à", "a", "au", "aux",
                "en", "pour", "par", "sur", "dans", "avec", "sans", "qui", "que", "dont", "ce", "cet", "cette",
                "ces", "son", "sa", "ses", "leur", "leurs", "mon", "ma", "mes", "votre", "vos", "notre", "nos",
                "n", "ne", "pas", "plus", "est", "sont", "non", "oui"}


# Mots-clés qui sont aussi des mots ordinaires : sans séparateur, la valeur doit avoir l'air d'un secret
WEAK_KEYWORDS = {"identifiant", "identifiants", "pin", "secret", "token", "jeton"}


def looks_secret(keyword: str, value: str) -> bool:
    """Valeur qui suit un mot-clé SANS séparateur (« code alarme 4242 », « mdp Azerty123! »). Un mot courant
    n'est jamais masqué (« le mot de passe de la GTB », « identifiant une baie ») ; après un mot-clé faible
    (identifiant, PIN, jeton…), seule une valeur avec chiffre, symbole ou majuscule interne l'est.
    Avec « : », « = » ou « est », tout est masqué."""
    core = value.rstrip(".,;)»\"'’")
    if not core or core.lower().strip("«(\"'’") in COMMON_WORDS:
        return False
    if keyword.lower() not in WEAK_KEYWORDS:
        return True
    return bool(re.search(r"[\d_\W]", core) or re.search(r"[a-zà-ÿ][A-Z]", core))


def redact(text: str) -> tuple[str, int]:
    n = 0

    def keep_label(m: re.Match) -> str:
        nonlocal n
        if m.lastindex and m.lastindex >= 3 and not m.group(2).strip() and not looks_secret(m.group(1), m.group(3)):
            return m.group(0)
        n += 1
        return f"{m.group(1)}{m.group(2)}[MASQUÉ]" if m.lastindex and m.lastindex >= 3 else "[MASQUÉ]"

    for p in SECRET_PATTERNS:
        text = p.sub(keep_label, text)
    return text, n


@dataclass
class Filtered:
    hits: list[Hit]
    excluded: int
    redactions: int


def filter_hits(hits: list[Hit], excluded_paths: list[str], excluded_groups: list[str]) -> Filtered:
    """Retire les extraits des dossiers ou groupes sensibles, masque les secrets des autres."""
    kept, excluded, red = [], 0, 0
    for h in hits:
        p = "/" + h.path.strip("/")
        if any(p == x or p.startswith(x.rstrip("/") + "/") for x in excluded_paths) or \
                set(h.groups) & set(excluded_groups):
            excluded += 1
            continue
        text, n = redact(h.text)
        red += n
        kept.append(replace(h, text=text))
    return Filtered(kept, excluded, red)


def should_escalate(question: str) -> bool:
    return bool(TRIGGERS.search(question))


class ClaudeClient:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "high", audit_file: str = "data/claude_audit.jsonl",
                 client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()  # ANTHROPIC_API_KEY (ou profil `ant auth login`)
        self.client = client
        self.model = model
        self.effort = effort
        self.audit = Path(audit_file)

    def ask(self, system: str, user: str) -> str:
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # en cas de refus, relance automatique sur un modèle de repli
        )
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude a refusé de répondre à cette question")
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def log(self, uid: str | None, question_len: int, filtered: Filtered) -> None:
        self.audit.parent.mkdir(parents=True, exist_ok=True)
        with self.audit.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "date": dt.datetime.now().isoformat(timespec="seconds"), "utilisateur": uid,
                "modele": self.model, "longueur_question": question_len,
                "documents": sorted({f"{h.name} ({h.label})" for h in filtered.hits}),
                "extraits_envoyes": len(filtered.hits), "extraits_exclus": filtered.excluded,
                "masquages": filtered.redactions}, ensure_ascii=False) + "\n")
