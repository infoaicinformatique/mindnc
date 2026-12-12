"""Extraction du texte des PDF, page par page, avec aiguillage natif / OCR.

- PDF natif (texte sélectionnable) → extraction directe, sans modèle.
- Page scannée (peu ou pas de texte) → rendu à 300 dpi et OCR par le modèle de vision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import pymupdf


@dataclass
class Page:
    """Unité citable : page de PDF, présentation AutoCAD, passage de vidéo…"""
    number: int  # 1-based, ordre dans le document
    text: str
    method: str  # "native" | "ocr" | "skipped" | "dxf" | "vision" | "transcript"
    loc: str = ""  # libellé de citation (« p. 3 », « présentation A1 », « 02:15–03:10 ») ; vide = « p. N »
    # Non indexés, utilisés par le vote majoritaire : image de la page (scan, plan rendu)
    # et valeurs déjà connues (fiche).
    image: bytes | None = field(default=None, repr=False, compare=False)
    facts: list | None = field(default=None, repr=False, compare=False)

    @property
    def label(self) -> str:
        return self.loc or f"p. {self.number}"


def extract_pdf(data: bytes, ocr: Callable[[bytes], str] | None, min_native_chars: int = 40,
                dpi: int = 300, workers: int = 1) -> list[Page]:
    """Les pages scannées sont rendues une à une (pymupdf n'est pas multi-fils), puis lues par l'OCR
    `workers` à la fois. Une page dont l'OCR échoue fait échouer le fichier (il sera repris)."""
    from .parallel import Failed, pmap

    pages: list[Page] = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        for i, page in enumerate(doc, start=1):
            text = page.get_text("text").strip()
            if len(text) >= min_native_chars:
                pages.append(Page(i, text, "native"))
                continue
            if ocr is None:
                pages.append(Page(i, text, "skipped" if not text else "native"))
                continue
            pages.append(Page(i, "", "ocr", image=page.get_pixmap(dpi=dpi).tobytes("png")))
    scanned = [p for p in pages if p.method == "ocr"]
    for p, text in zip(scanned, pmap(ocr, [p.image for p in scanned], workers)):
        if isinstance(text, Failed):
            raise text.error
        p.text = text.strip()
    return pages


def chunk_pages(pages: list[Page], size: int = 1200, overlap: int = 200) -> list[tuple[int, int, str]]:
    """Découpe en morceaux (page, index, texte), sans jamais mélanger deux pages
    (pour que chaque citation pointe vers une page précise)."""
    out: list[tuple[int, int, str]] = []
    for p in pages:
        text = " ".join(p.text.split()) if p.text else ""
        if not text:
            continue
        idx, start = 0, 0
        while start < len(text):
            end = min(len(text), start + size)
            if end < len(text):
                # coupe sur un espace pour ne pas casser une valeur (ex. « 2,85 m »)
                cut = text.rfind(" ", start + size // 2, end)
                if cut > start:
                    end = cut
            out.append((p.number, idx, text[start:end].strip()))
            idx += 1
            if end >= len(text):
                break
            start = max(end - overlap, start + 1)
            sp = text.find(" ", start)
            if 0 <= sp < end:
                start = sp + 1
    return out
