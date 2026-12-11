"""Documents bureautiques et texte : Word (.docx, .doc), Excel (.xlsx, .xlsm), texte (.txt, .csv, .log).

Lecture sans modèle (texte exact). Unités citables :
- Word : une unité par partie, délimitée par les titres (« § Raccordement électrique ») ;
  tableaux compris, ligne par ligne ;
- Excel : une unité par feuille (« feuille Inventaire »), lignes « A | B | C », valeurs calculées ;
- texte : le fichier entier.
Les anciens .doc (Word 97-2003) passent par l'outil `antiword` (inclus dans l'image Docker).
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from .extract import Page

log = logging.getLogger("pbkb.office")

WORD_EXT = (".docx", ".doc")
EXCEL_EXT = (".xlsx", ".xlsm")
TEXT_EXT = (".txt", ".csv", ".log")
OFFICE_EXT = WORD_EXT + EXCEL_EXT + TEXT_EXT

MAX_SHEET_ROWS = 5000  # au-delà, la feuille est tronquée (signalé dans le texte)


def _clean(s) -> str:
    return " ".join(str(s).split()) if s is not None else ""


# --------------------------------------------------------------------------------- Word

def _docx_blocks(doc):
    """Paragraphes et tableaux dans l'ordre du document."""
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            yield Paragraph(child, doc)
        elif tag == "tbl":
            yield Table(child, doc)


def _heading_level(par) -> int | None:
    name = (par.style.name if par.style is not None else "") or ""
    low = name.lower()
    if low == "title":
        return 0
    for prefix in ("heading ", "titre "):
        if low.startswith(prefix) and low[len(prefix):].strip().isdigit():
            return int(low[len(prefix):].strip())
    return None


def extract_docx(path: Path) -> list[Page]:
    import docx

    doc = docx.Document(str(path))
    sections: list[tuple[str, list[str]]] = [("", [])]
    for block in _docx_blocks(doc):
        if block.__class__.__name__ == "Paragraph":
            text = _clean(block.text)
            if not text:
                continue
            level = _heading_level(block)
            if level is not None and level <= 2:
                sections.append((text[:80], [text]))
            else:
                sections[-1][1].append(text)
        else:  # tableau
            rows = []
            for row in block.rows:
                cells, last = [], None
                for cell in row.cells:  # les cellules fusionnées sont répétées : on les dédoublonne
                    if cell._tc is last:
                        continue
                    last = cell._tc
                    cells.append(_clean(cell.text))
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                sections[-1][1].append("Tableau :\n" + "\n".join(rows))
    # en-têtes et pieds de page (références, indices de révision)
    extras = []
    for sec in doc.sections:
        for part in (sec.header, sec.footer):
            t = " ".join(_clean(p.text) for p in part.paragraphs if _clean(p.text))
            if t and t not in extras:
                extras.append(t)
    pages, n = [], 0
    for title, lines in sections:
        if not lines:
            continue
        n += 1
        text = "\n".join(lines)
        if n == 1 and extras:
            text = "En-tête / pied de page : " + " ; ".join(extras) + "\n" + text
        pages.append(Page(n, text, "native", f"§ {title}" if title else "début du document"))
    return pages


def extract_doc(path: Path, timeout: int = 120) -> list[Page]:
    """Ancien format Word 97-2003, via antiword (ou catdoc à défaut)."""
    for cmd in (["antiword", "-w", "0", str(path)], ["catdoc", "-w", str(path)]):
        if shutil.which(cmd[0]) is None:
            continue
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if res.returncode == 0:
            text = res.stdout.decode("utf-8", errors="replace")
            text = "\n".join(_clean(l) for l in text.splitlines() if _clean(l))
            return [Page(1, text, "native", "document")] if text else []
        log.warning("%s en échec sur %s : %s", cmd[0], path.name, res.stderr.decode(errors="replace")[-200:])
    raise RuntimeError("lecture des .doc impossible : installer antiword (ou catdoc)")


# -------------------------------------------------------------------------------- Excel

def _without_styles(path: Path) -> Path:
    """Copie du classeur sans sa feuille de styles (xl/styles.xml) : openpyxl refuse certains
    classeurs dont les styles sont mal formés, alors que leurs données sont lisibles."""
    import zipfile

    out = path.with_name(path.stem + ".sans-styles.xlsx")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            if item.filename != "xl/styles.xml":
                dst.writestr(item, src.read(item.filename))
    return out


def extract_xlsx(path: Path, max_rows: int = MAX_SHEET_ROWS) -> list[Page]:
    import openpyxl

    try:
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    except ValueError as e:
        if "stylesheet" not in str(e):
            raise
        log.warning("styles Excel illisibles, classeur relu sans mise en forme : %s", path.name)
        wb = openpyxl.load_workbook(str(_without_styles(path)), read_only=True, data_only=True)
    pages = []
    try:
        for ws in wb.worksheets:
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue
            lines, truncated = [], False
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= max_rows:
                    truncated = True
                    break
                cells = [_clean(v) for v in row]
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    lines.append(" | ".join(cells))
            if not lines:
                continue
            text = f"Feuille « {ws.title} » :\n" + "\n".join(lines)
            if truncated:
                text += f"\n(feuille tronquée aux {max_rows} premières lignes)"
            pages.append(Page(len(pages) + 1, text, "native", f"feuille {ws.title}"))
    finally:
        wb.close()
    return pages


# --------------------------------------------------------------------------------- texte

def read_text(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252"):  # cp1252 : fichiers Windows anciens
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def extract_text_file(path: Path) -> list[Page]:
    text = read_text(path).strip()
    return [Page(1, text, "native", "texte")] if text else []


def extract_office(path: Path) -> list[Page]:
    ext = path.suffix.lower()
    if ext == ".docx":
        return extract_docx(path)
    if ext == ".doc":
        return extract_doc(path)
    if ext in EXCEL_EXT:
        return extract_xlsx(path)
    return extract_text_file(path)
