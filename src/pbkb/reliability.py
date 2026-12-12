"""Traitement de fiabilité d'un fichier (nuit, après l'indexation) : relevé des valeurs et
vote majoritaire, puis — une fois tous les fichiers traités — relecture ciblée des valeurs restées
en désaccord les nuits précédentes, et recalcul des contradictions."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Callable

from .extract import Page
import json
from collections import Counter

from .facts import (Fact, FactStore, Voted, extract_from_image, extract_from_text, facts_from_dxf_text,
                    targeted_read, tiles, value_key, vote)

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
    reread_max_tries: int = 3  # nuits de relecture d'une valeur en désaccord (0 = jamais relue)
    reread_max_values: int = 40  # valeurs relues au plus par nuit
    workers: int = 1  # pages traitées en même temps (relevé et vote) : occupe les cartes la nuit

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
        if page.image is not None and self.vision is not None and self._take(image_budget):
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

    _budget_lock = threading.Lock()

    def _take(self, budget: list[int]) -> bool:
        with self._budget_lock:
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            return True

    def process_file(self, file_id: str, path: str, name: str, groups: list[str], pages: list[Page],
                     official: bool = False) -> dict[str, int]:
        from .parallel import Failed, pmap

        dxf_facts = [f for p in pages if p.method == "dxf" for f in facts_from_dxf_text(p.text)]
        budget = [self.max_image_pages]
        todo = [p for p in pages if p.text.strip()]
        results = pmap(lambda p: self.page_votes(p, dxf_facts, budget), todo, self.workers)
        voted = []
        for p, res in zip(todo, results):
            if isinstance(res, Failed):
                raise res.error
            voted += [(p.label, v) for v in res]
        self.store.replace_file(file_id, path, name, groups, voted, official)
        counts: dict[str, int] = {}
        for _, v in voted:
            counts[v.status] = counts.get(v.status, 0) + 1
        return counts

    # ------------------------------------------------------------------ relecture ciblée
    def reread(self, row, png: bytes) -> str:
        """Relit une valeur en désaccord sur l'image de sa page, en posant la question précise
        (« quelle est l'adresse IP de SW-B2 ? ») au lieu de tout relever : image entière, zooms plus
        fins (3 × 3, agrandis 3 fois) et second modèle de vision. Tranche si au moins deux lectures
        indépendantes s'accordent à la majorité stricte ; sinon la relecture est comptée et la valeur
        reste en désaccord (elle sera relue la nuit suivante, jusqu'à `reread_max_tries` fois).
        Renvoie "tranchée" ou "désaccord"."""
        if self.vision is None:
            return "désaccord"
        entity, attribute = row["entity"], row["attribute"]
        candidates = [row["value"]] + json.loads(row["alternatives"] or "[]")
        answers: dict[str, str] = {}

        def ask(reader: str, image: bytes, describe) -> str:
            try:
                return targeted_read(image, describe, entity, attribute, candidates)
            except Exception:
                log.exception("relecture ciblée en échec (%s, %s — %s)", reader, entity, attribute)
                return ""

        answers["relecture"] = ask("relecture", png, self.vision)
        if self.zoom:
            seen = [v for v in (ask("relecture-zoom", t, self.vision) for t in tiles(png, 3, 3, 0.15, 3.0)) if v]
            if seen and len({value_key(v, attribute) for v in seen}) == 1:  # zones lisibles unanimes
                answers["relecture-zoom"] = seen[0]
        if self.vision2 is not None:
            answers["relecture2"] = ask("relecture2", png, self.vision2)
        answers = {r: v for r, v in answers.items() if v}

        by_key: dict[str, list[str]] = {}
        for reader, v in answers.items():
            by_key.setdefault(value_key(v, attribute), []).append(reader)
        ranked = Counter({k: len(rs) for k, rs in by_key.items()}).most_common()
        if not ranked or ranked[0][1] < 2 or (len(ranked) > 1 and ranked[1][1] == ranked[0][1]):
            self.store.bump_retries(row["id"])
            return "désaccord"
        best = ranked[0][0]
        value = answers[by_key[best][0]]
        had_dxf = "dxf" in (row["readers"] or "").split(",")
        if had_dxf and best != row["vkey"]:
            # la relecture contredit la valeur exacte du DXF : écart réel, laissé à trancher
            self.store.bump_retries(row["id"])
            return "désaccord"
        alts = []
        for v in candidates + list(answers.values()):
            if value_key(v, attribute) != best and v not in alts:
                alts.append(v)
        self.store.settle(row["id"], value, "exacte" if had_dxf else "confirmée", sorted(by_key[best]), alts)
        log.info("valeur tranchée par relecture : %s — %s = %s (%s)", entity, attribute, value, row["path"])
        return "tranchée"
