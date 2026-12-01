from pathlib import Path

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
