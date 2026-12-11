import subprocess
from types import SimpleNamespace

import docx
import openpyxl
import pytest

from pbkb.ingest import Processors, State, kind_of, run_ingest
from pbkb.office import extract_doc, extract_docx, extract_office, extract_text_file, extract_xlsx

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud


def make_docx(path):
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "PB-TECH-012 indice C"
    d.add_paragraph("Procédure de maintenance de la baie B2")
    d.add_heading("Raccordement électrique", level=1)
    d.add_paragraph("La baie est alimentée par le TGBT, départ 14, calibre 32 A.")
    t = d.add_table(rows=3, cols=3)
    t.cell(0, 0).text, t.cell(0, 1).text, t.cell(0, 2).text = "Équipement", "IP", "Emplacement"
    t.cell(1, 0).text, t.cell(1, 1).text, t.cell(1, 2).text = "SW-B2", "10.0.12.5", "Local technique -1"
    t.cell(2, 0).merge(t.cell(2, 2)).text = "Ligne fusionnée"
    d.add_heading("Contacts", level=2)
    d.add_paragraph("Astreinte AIC Informatique.")
    d.save(path)
    return path


def make_xlsx(path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inventaire"
    ws.append(["Équipement", "Référence", "IP"])
    ws.append(["SW-B2", "Aruba 6100", "10.0.12.5"])
    ws.append([])
    ws.append(["AP-Salon", "Aruba 515", None])
    vide = wb.create_sheet("Vide")
    cachee = wb.create_sheet("Brouillon")
    cachee.append(["ne doit pas apparaître"])
    cachee.sheet_state = "hidden"
    wb.save(path)
    return path


def test_docx_sections_tables_header(tmp_path):
    pages = extract_docx(make_docx(tmp_path / "proc.docx"))
    assert [p.loc for p in pages] == ["début du document", "§ Raccordement électrique", "§ Contacts"]
    assert pages[0].text.startswith("En-tête / pied de page : PB-TECH-012 indice C")
    sec = pages[1].text
    assert "calibre 32 A" in sec and "SW-B2 | 10.0.12.5 | Local technique -1" in sec
    assert "Ligne fusionnée" in sec and "Ligne fusionnée | Ligne fusionnée" not in sec  # cellules fusionnées
    assert all(p.method == "native" for p in pages)


def test_xlsx_sheets(tmp_path):
    pages = extract_xlsx(make_xlsx(tmp_path / "inv.xlsx"))
    assert [p.loc for p in pages] == ["feuille Inventaire"]  # feuille vide et feuille cachée ignorées
    assert "SW-B2 | Aruba 6100 | 10.0.12.5" in pages[0].text and "AP-Salon | Aruba 515" in pages[0].text
    assert "ne doit pas apparaître" not in pages[0].text
    assert "tronquée" in extract_xlsx(tmp_path / "inv.xlsx", max_rows=2)[0].text


def test_text_encodings(tmp_path):
    (tmp_path / "a.txt").write_bytes("Hauteur sous plafond : 2,85 m — salle Croisette".encode("cp1252"))
    (tmp_path / "b.txt").write_bytes("﻿Note UTF-8 : équipement".encode("utf-8"))
    assert "2,85 m — salle Croisette" in extract_text_file(tmp_path / "a.txt")[0].text
    assert extract_text_file(tmp_path / "b.txt")[0].text == "Note UTF-8 : équipement"
    (tmp_path / "vide.txt").write_text("  \n")
    assert extract_text_file(tmp_path / "vide.txt") == []


def test_doc_via_antiword(tmp_path, monkeypatch):
    doc = tmp_path / "ancien.doc"
    doc.write_bytes(b"\xd0\xcf\x11\xe0fake")
    calls = []

    def fake_run(cmd, capture_output, timeout):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="Ancien  document\n\n  Câblage   B2\n".encode(), stderr=b"")

    monkeypatch.setattr("pbkb.office.shutil.which", lambda c: "/usr/bin/" + c)
    monkeypatch.setattr(subprocess, "run", fake_run)
    pages = extract_doc(doc)
    assert calls[0][:3] == ["antiword", "-w", "0"] and pages[0].text == "Ancien document\nCâblage B2"
    monkeypatch.setattr("pbkb.office.shutil.which", lambda c: None)
    with pytest.raises(RuntimeError, match="antiword"):
        extract_doc(doc)


def test_ingest_office_files_and_answer(tmp_path, store, acl):
    from pbkb.answer import answer
    assert kind_of("/KB/a.DOCX") == kind_of("/KB/a.doc") == kind_of("/KB/a.xlsx") == kind_of("/KB/a.txt") == "office"
    assert kind_of("/KB/a.md") is None  # Markdown : seulement les fiches
    nc = FakeNextcloud({
        "/KB/Docs/proc.docx": ("e", make_docx(tmp_path / "p.docx").read_bytes()),
        "/KB/Docs/inv.xlsx": ("e", make_xlsx(tmp_path / "i.xlsx").read_bytes()),
        "/KB/Docs/note.txt": ("e", "Code couleur des câbles : bleu = réseau".encode()),
    })
    rep = run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"],
                     Processors(chunk_size=600, overlap=50))
    assert rep.errors == [] and rep.by_kind == {"office": 3}
    llm = FakeLLM()
    answer("adresse IP SW-B2 Aruba inventaire", ["kb-tous"], store, FakeEmbedder(), llm)
    prompt = llm.calls[-1][1]["content"]
    assert "inv.xlsx, feuille Inventaire" in prompt or "proc.docx, § Raccordement électrique" in prompt


def test_extract_office_dispatch(tmp_path):
    assert extract_office(make_docx(tmp_path / "x.docx"))[0].loc == "début du document"
    assert extract_office(make_xlsx(tmp_path / "x.xlsx"))[0].loc == "feuille Inventaire"


def _break_styles(path):
    """Remplace xl/styles.xml par une feuille de styles que openpyxl refuse (deux arrêts de dégradé
    à la même position, comme « progetti Contract 2021_2024.xlsx »)."""
    import zipfile

    bad = ('<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fills count="1">'
           '<fill><gradientFill><stop position="0"><color rgb="FF000000"/></stop>'
           '<stop position="0"><color rgb="FFFFFFFF"/></stop></gradientFill></fill></fills></styleSheet>')
    broken = path.with_name("casse.xlsx")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(broken, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, bad if item.filename == "xl/styles.xml" else src.read(item.filename))
    return broken


def test_xlsx_bad_stylesheet_read_without_styles(tmp_path):
    broken = _break_styles(make_xlsx(tmp_path / "inv.xlsx"))
    with pytest.raises(ValueError, match="stylesheet"):
        openpyxl.load_workbook(str(broken), read_only=True)  # le cas réel : openpyxl refuse le classeur
    pages = extract_xlsx(broken)
    assert "SW-B2 | Aruba 6100 | 10.0.12.5" in pages[0].text
