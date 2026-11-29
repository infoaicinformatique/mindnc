"""Traitement de fiabilité d'un fichier (nuit, après l'indexation) : relevé des valeurs et
vote majoritaire, puis — une fois tous les fichiers traités — recalcul des contradictions."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from .extract import Page
from .facts import (Fact, FactStore, Voted, extract_from_image, extract_from_text, facts_from_dxf_text,
                    tiles, vote)

log = logging.getLogger("pbkb.reliability")

TEXT_EXACT = {"native", "dxf", "fiche"}  # texte du document lui-même (pas une lecture d'image)


@dataclass
class FactEngine:
    store: FactStore
    chat: Callable[[list[dict]], str]  # gros modèle de réflexion (nuit)
    vision: Callable[[bytes, str], str] | None = None
    vision2: Callable[[bytes, str], str] | None = None  # second modèle de vision (vote)
    zoom: bool = True
    max_image_pages: int = 30  # pages image soumises au vote par fichier

    def _text(self, text: str, reader: str) -> list[Fact]:
        try:
            return extract_from_text(text, self.chat, reader)
        except Exception:
            log.exception("extraction des valeurs en échec")
            return []

    def _image(self, png: bytes, describe, reader: str) -> list[Fact]:
        try:
            return extract_from_image(png, describe, reader)
        except Exception:
            log.exception("lecture d'image en échec (%s)", reader)
            return []

    def page_votes(self, page: Page, dxf_facts: list[Fact], image_budget: list[int]) -> list[Voted]:
        if page.facts is not None:  # fiche : valeurs officielles (ou brouillon)
            return page.facts
        if page.method == "dxf":
            return vote({"dxf": facts_from_dxf_text(page.text), "texte": self._text(page.text, "texte")})
        if page.image is not None and self.vision is not None and image_budget[0] > 0:
            image_budget[0] -= 1
            reads = {"lecture": self._text(page.text, "lecture"),  # texte OCR / description
                     "vision": self._image(page.image, self.vision, "vision")}
            if self.zoom:
                reads["zoom"] = [f for t in tiles(page.image) for f in self._image(t, self.vision, "zoom")]
            if self.vision2 is not None:
                reads["vision2"] = self._image(page.image, self.vision2, "vision2")
            if dxf_facts:
                reads["dxf"] = dxf_facts
            return vote(reads)
        voted = vote({"texte": self._text(page.text, "texte")})
        if page.method in TEXT_EXACT:
            for v in voted:
                if v.status == "à confirmer":
                    v.status = "relevée"
        return voted

    def process_file(self, file_id: str, path: str, name: str, groups: list[str], pages: list[Page],
                     official: bool = False) -> dict[str, int]:
        dxf_facts = [f for p in pages if p.method == "dxf" for f in facts_from_dxf_text(p.text)]
        budget = [self.max_image_pages]
        voted = [(p.label, v) for p in pages if p.text.strip() for v in self.page_votes(p, dxf_facts, budget)]
        self.store.replace_file(file_id, path, name, groups, voted, official)
        counts: dict[str, int] = {}
        for _, v in voted:
            counts[v.status] = counts.get(v.status, 0) + 1
        return counts
