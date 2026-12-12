"""Cache du texte OCR, page par page.

La clé est l'empreinte SHA-256 du modèle et de l'image de la page : une réindexation (changement
d'embeddings, de droits, de découpage…) retrouve le texte sans rappeler le modèle, tandis qu'un
changement de modèle d'OCR donne une nouvelle clé et relit la page. Les réponses vides ne sont pas
gardées (souvent un budget de jetons épuisé : on réessaiera)."""

from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import Callable

log = logging.getLogger("pbkb.ocr_cache")


class OcrCache:
    def __init__(self, directory: str | Path, model: str):
        self.dir = Path(directory)
        self.model = model
        self.hits = self.misses = 0

    def _path(self, png: bytes) -> Path:
        h = hashlib.sha256(self.model.encode() + b"\0" + png).hexdigest()
        return self.dir / h[:2] / f"{h}.txt"

    def get(self, png: bytes) -> str | None:
        p = self._path(png)
        return p.read_text(encoding="utf-8") if p.exists() else None

    def put(self, png: bytes, text: str) -> None:
        if not text.strip():
            return
        p = self._path(png)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{threading.get_ident()}.tmp")  # pages lues en parallèle
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)

    def wrap(self, ocr: Callable[[bytes], str]) -> Callable[[bytes], str]:
        def cached(png: bytes) -> str:
            hit = self.get(png)
            if hit is not None:
                self.hits += 1
                return hit
            self.misses += 1
            text = ocr(png)
            self.put(png, text)
            return text

        return cached
