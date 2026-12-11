from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FakeEmbedder, FakeNextcloud, make_pdf
from pbkb import cad
from pbkb.config import Settings
from pbkb.ingest import Processors, State, _only_ocr_added, run_ingest


def test_usages_de_la_vision():
    s = Settings(vlm_uses="ocr")
    assert s.vlm_for("ocr") and not s.vlm_for("plans") and not s.vlm_for("videos")
    assert Settings().vlm_for("videos")  # comportement par défaut inchangé
    assert Settings(llm_extra_json='{"reasoning_effort": "low"}').vlm_extra == {"reasoning_effort": "low"}


def test_only_ocr_added():
    assert _only_ocr_added("pdf", "", "ocr") and _only_ocr_added("pdf", "faits", "ocr,faits")
    assert not _only_ocr_added("pdf", "faits", "ocr") and not _only_ocr_added("cad", "", "vision")


def test_ocr_active_ne_retraite_que_les_pdf_scannes(tmp_path, store, acl):
    nc = FakeNextcloud({"/KB/texte.pdf": ("e1", make_pdf(["Salon Croisette hauteur sous plafond 4,20 m. " * 3])),
                        "/KB/scan.pdf": ("e2", make_pdf([""]))})
    state = State(tmp_path / "state.json")
    run_ingest(nc, store, FakeEmbedder(), acl, state, ["/KB"], Processors(min_native_chars=20, dpi=50))
    by_path = {v["path"]: v for v in state.files.values()}
    assert by_path["/KB/scan.pdf"]["skipped"] == 1 and by_path["/KB/texte.pdf"]["skipped"] == 0

    ocr_calls = []
    proc = Processors(ocr=lambda png: ocr_calls.append(1) or "Etiquette baie SW-C3", min_native_chars=20, dpi=50)
    rep = run_ingest(nc, store, FakeEmbedder(), acl, state, ["/KB"], proc)
    assert rep.indexed == 1 and rep.unchanged == 1 and len(ocr_calls) == 1  # seul le scan est retraité
    assert all(v["caps"] == "ocr" for v in state.files.values())

    # ancien état sans « skipped » : le PDF est téléchargé et contrôlé, pas réindexé s'il n'a pas de scan
    for v in state.files.values():
        v.pop("skipped"); v["caps"] = ""
    rep = run_ingest(nc, store, FakeEmbedder(), acl, state, ["/KB"], proc)
    assert rep.indexed == 1 and rep.unchanged == 1


def test_extract_dwg_replis(tmp_path, monkeypatch):
    dwg = tmp_path / "plan.dwg"; dwg.write_bytes(b"x")
    out = tmp_path / "dxf"; out.mkdir()
    calls = []

    def fake_conv(src, out_dir, cmd):
        calls.append(cmd)
        raise cad.ConversionError("structure invalide")

    monkeypatch.setattr(cad, "dwg_to_dxf", fake_conv)
    monkeypatch.setattr(cad, "dwg_texts", lambda p: ["TGBT salle Croisette", "Disjoncteur 400 A"])
    pages = cad.extract_dwg(dwg, out, "dwg2dxf --as r2018 -y -o {output} {input}")
    assert calls == ["dwg2dxf --as r2018 -y -o {output} {input}", "dwg2dxf -m --as r2018 -y -o {output} {input}"]
    assert pages[0].method == "dwg-texte" and "Disjoncteur 400 A" in pages[0].text

    monkeypatch.setattr(cad, "dwg_texts", lambda p: [])
    with pytest.raises(cad.ConversionError, match="plan illisible"):
        cad.extract_dwg(dwg, out, "dwg2dxf --as r2018 -y -o {output} {input}")


def test_caracteres_invalides():
    assert cad._clean("Salle\udce9  A") == "Salle? A"


def test_dwg_texts_tolere_nan(tmp_path, monkeypatch):
    dwg = tmp_path / "p.dwg"; dwg.write_bytes(b"x")

    def fake_run(args, **kw):
        (tmp_path / "p.json").write_text('{"objects": [{"points": [[ -nan, -nan ], [1, inf]], '
                                         '"text_value": "TGBT\\\\PSalle"}, {"text": "TGBT\\\\PSalle"}]}')
    monkeypatch.setattr(cad.subprocess, "run", fake_run)
    assert cad.dwg_texts(dwg) == ["TGBT Salle"]  # nan toléré, texte dédoublonné, \P (saut MTEXT) retiré


def test_extract_dwg_keeps_every_cause(tmp_path, monkeypatch):
    """Plan illisible : le message garde les causes des trois essais et la version du DWG."""
    dwg = tmp_path / "plan.dwg"; dwg.write_bytes(b"AC1032" + b"\0" * 20)
    out = tmp_path / "dxf"; out.mkdir()
    n = iter(range(1, 3))
    monkeypatch.setattr(cad, "dwg_to_dxf", lambda *a: (_ for _ in ()).throw(cad.ConversionError(f"essai {next(n)}")))

    def fake_run(args, **kw):
        return SimpleNamespace(returncode=1, stderr=b"ERROR 0x40 section map invalide")
    monkeypatch.setattr(cad.subprocess, "run", fake_run)
    with pytest.raises(cad.ConversionError) as e:
        cad.extract_dwg(dwg, out, "dwg2dxf --as r2018 -y -o {output} {input}")
    msg = str(e.value)
    assert "AC1032 AutoCAD 2018" in msg and "essai 1" in msg and "essai 2" in msg
    assert "lecture DWG directe en échec (code 1) : ERROR 0x40 section map invalide" in msg


def test_dwg_version(tmp_path):
    p = tmp_path / "a.dwg"
    p.write_bytes(b"AC1027xxxx")
    assert cad.dwg_version(p) == "AC1027 AutoCAD 2013"
    p.write_bytes(b"%PDF-1")
    assert cad.dwg_version(p) == "en-tête '%PDF-1'"


def _dwg_nc():
    return FakeNextcloud({"/KB/Plans/a.dwg": ("e1", b"AC1032 contenu"),
                          "/KB/Plans/vide.pdf": ("e1", b""),
                          "/KB/Plans/ok.pdf": ("e1", make_pdf(["Salon Croisette hauteur 4,20 m"]))})


def test_unreadable_plan_and_empty_file_set_aside(tmp_path, store, acl, monkeypatch):
    """Plan illisible signalé une fois puis mis de côté ; fichier vide compté à part, sans erreur.
    Les deux sont retentés si le fichier change dans Nextcloud, et le plan si le convertisseur change."""
    import pbkb.ingest as ing

    tries = []

    def fake_dwg(*a, **kw):
        tries.append(1)
        raise cad.ConversionError("plan illisible (AC1032 AutoCAD 2018) : …")
    monkeypatch.setattr(ing, "extract_dwg", fake_dwg)
    nc, state = _dwg_nc(), lambda: State(tmp_path / "s.json")
    proc = Processors(chunk_size=400, overlap=50, min_native_chars=20, dpi=72, cad_tool="libredwg 0.13.3")

    rep = run_ingest(nc, store, FakeEmbedder(), acl, state(), ["/KB"], proc)
    assert rep.indexed == 1 and rep.empty == 1 and rep.unreadable == 1 and len(rep.errors) == 1
    assert "1 fichiers vides" in rep.summary() and "1 plan(s) illisible(s)" in rep.summary()

    rep = run_ingest(nc, store, FakeEmbedder(), acl, state(), ["/KB"], proc)  # nuit suivante : rien à refaire
    assert rep.unchanged == 3 and not rep.errors and len(tries) == 1

    nc.files["/KB/Plans/vide.pdf"] = ("e2", make_pdf(["Plan renvoyé dans Nextcloud"]))
    rep = run_ingest(nc, store, FakeEmbedder(), acl, state(), ["/KB"], proc)
    assert rep.indexed == 1 and rep.empty == 0 and len(tries) == 1

    proc.cad_tool = "libredwg 0.15"  # LibreDWG mis à jour : le plan est retenté
    rep = run_ingest(nc, store, FakeEmbedder(), acl, state(), ["/KB"], proc)
    assert len(tries) == 2 and rep.unreadable == 1
