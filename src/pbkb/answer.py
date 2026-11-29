"""Réponse aux questions : recherche filtrée par droits, puis réponse du modèle local
strictement fondée sur les extraits, avec citations et signalement des contradictions."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import OpenAICompat
from .store import Hit, Store

SYSTEM = """Tu es Hermès, l'assistant technique du Palm Beach (Cannes).
Règles impératives :
1. Réponds UNIQUEMENT à partir des extraits fournis. N'invente rien, ne complète pas avec tes connaissances.
2. Après chaque information, cite sa source entre crochets, ex. [2]. Une phrase sans source est interdite.
3. Si les extraits ne permettent pas de répondre, dis-le clairement : « Je ne trouve pas cette information dans les documents auxquels vous avez accès. »
4. Si deux extraits se contredisent (adresse IP, emplacement, référence, cote…), ne choisis pas : écris « ⚠️ Contradiction » et donne chaque version avec sa source.
5. Ne fais aucun calcul de tête. Donne les valeurs relevées avec leurs sources ; si un calcul est demandé, indique qu'il doit être vérifié.
6. Les cotes issues d'un plan AutoCAD (« Cotes (valeurs du dessin) ») sont exactes ; les descriptions visuelles et les transcriptions peuvent contenir des erreurs : signale-le si ta réponse en dépend.
7. Réponds en français, de façon brève et précise."""


@dataclass
class Answer:
    text: str
    sources: list[Hit]


NOTE = {"ocr": " (OCR)", "vision": " (lu par le modèle de vision)", "transcript": " (transcription)"}
CHECK = {"ocr": " (OCR — à vérifier)", "vision": " (lecture visuelle — à vérifier)",
         "transcript": " (transcription — à vérifier)"}


def format_context(hits: list[Hit]) -> str:
    return "\n\n".join(
        f"[{i}] {h.name}, {h.label}{NOTE.get(h.method, '')}\n{h.text}"
        for i, h in enumerate(hits, start=1)
    )


def answer(question: str, groups: list[str], store: Store, embedder: OpenAICompat,
           llm: OpenAICompat, k: int = 8) -> Answer:
    if not groups:
        return Answer("Vous n'avez accès à aucun document de la base de connaissances. "
                      "Contactez AIC Informatique pour obtenir les droits.", [])
    vec = embedder.embed([question])[0]
    hits = store.search(vec, groups, k)
    if not hits:
        return Answer("Je ne trouve pas cette information dans les documents auxquels vous avez accès.", [])
    text = llm.chat([
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Extraits :\n\n{format_context(hits)}\n\nQuestion : {question}"},
    ])
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    cited = sorted({int(n) for n in re.findall(r"\[(\d+)\]", text) if 1 <= int(n) <= len(hits)})
    used = [hits[n - 1] for n in cited]
    lines = [text, "", "**Sources**"]
    if cited:
        for n in cited:
            h = hits[n - 1]
            lines.append(f"[{n}] {h.name}, {h.label}{CHECK.get(h.method, '')} — {h.link}")
    else:
        lines.append("_Aucune source citée par le modèle : réponse à considérer comme non vérifiée._")
    return Answer("\n".join(lines), used)
