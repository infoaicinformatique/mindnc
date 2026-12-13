"""Commande « pbkb scans » : volume des pages scannées en attente d'OCR."""

from pbkb.scans import describe, pending_scans

FILES = {
    "1": {"kind": "pdf", "path": "/Infos technique/DOE/Lot 1/a.pdf", "skipped": 10, "chunks": 0},
    "2": {"kind": "pdf", "path": "/Infos technique/DOE/Lot 2/b.pdf", "skipped": 2, "chunks": 5},
    "3": {"kind": "pdf", "path": "/Finance/c.pdf", "skipped": 0, "chunks": 3, "ocr_pages": 4},
    "4": {"kind": "pdf", "path": "/Finance/d.pdf", "chunks": 3},  # ancien état, sans suivi
    "5": {"kind": "cad", "path": "/Plans/x.dwg", "skipped": 7},
}


def test_compte_par_dossier():
    r = pending_scans(FILES)
    assert (r["files"], r["pages"], r["only_scans"], r["unknown"], r["ocr_done"]) == (2, 12, 1, 1, 4)
    assert r["by_folder"] == [("/Infos technique/DOE", [2, 12])]


def test_estimation_des_nuits():
    out = describe(FILES, pages_per_hour=4, night_hours=2)
    assert "12 dans 2 PDF" in out and "3.0 h d'OCR, soit 2 nuit(s)" in out
    assert "| /Infos technique/DOE | 2 | 12 |" in out
