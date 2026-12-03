"""Cache OCR, relecture ciblée des scans, et comparatif « pbkb ocr-test »."""

import json

import httpx
import pytest

from pbkb.ingest import Processors, State, mark_for_reocr, run_ingest
from pbkb.ocr_cache import OcrCache
from tests.conftest import FakeEmbedder, FakeNextcloud, make_pdf
from pbkb.ocr_test import (SamplePage, critical_values, markdown_table, parse_models, parse_prices, run_models,
                           similarity, summarize)


def test_cache_evite_un_second_appel_et_depend_du_modele(tmp_path):
    calls = []
    ocr = lambda png: calls.append(png) or "Etiquette SW-C3"  # noqa: E731
    c1 = OcrCache(tmp_path, "modele-a").wrap(ocr)
    assert c1(b"img") == "Etiquette SW-C3" and c1(b"img") == "Etiquette SW-C3" and len(calls) == 1
    OcrCache(tmp_path, "modele-b").wrap(ocr)(b"img")  # autre modèle : nouvelle lecture
    assert len(calls) == 2


def test_cache_ne_garde_pas_les_reponses_vides(tmp_path):
    calls = []
    c = OcrCache(tmp_path, "m").wrap(lambda png: calls.append(1) or "  ")
    c(b"x"), c(b"x")
    assert len(calls) == 2


def test_reindexation_ne_relit_pas_les_scans(tmp_path, store, acl):
    """Index vidé (changement d'embeddings) : le texte OCR revient du cache, sans appel au modèle."""
    calls = []
    ocr = OcrCache(tmp_path / "cache", "vlm").wrap(lambda png: calls.append(1) or "Etiquette baie SW-C3")
    nc = FakeNextcloud({"/KB/scan.pdf": ("e1", make_pdf([""]))})
    st = State(tmp_path / "s.json")
    proc = Processors(ocr=ocr, min_native_chars=20, dpi=50)
    run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)
    assert len(calls) == 1 and list(st.files.values())[0]["ocr_pages"] == 1
    st.files.clear()
    store.drop()
    run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)
    assert len(calls) == 1
    # ancien état sans « ocr_pages » : l'index (méthode ocr des morceaux) suffit à retrouver le scan
    for v in st.files.values():
        v.pop("ocr_pages")
    assert mark_for_reocr(st, store) == 1


def test_relire_ocr_ne_marque_que_les_pdf_scannes(tmp_path, store):
    st = State(tmp_path / "s.json")
    st.files = {"a": {"kind": "pdf", "path": "/KB/a.pdf", "etag": "1", "ocr_pages": 2},
                "b": {"kind": "pdf", "path": "/KB/b.pdf", "etag": "1", "ocr_pages": 0},
                "c": {"kind": "office", "path": "/KB/c.docx", "etag": "1"},
                "d": {"kind": "pdf", "path": "/Autre/d.pdf", "etag": "1", "ocr_pages": 1}}
    assert mark_for_reocr(st, store, "/KB") == 1
    assert st.files["a"]["etag"] == "relire-ocr" and st.files["b"]["etag"] == "1" and st.files["d"]["etag"] == "1"
    assert mark_for_reocr(st, store) == 2


def _fake(text, usage=(1000, 500)):
    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_comparatif_couts_et_exactitude():
    from pbkb.models import OpenAICompat

    pages = [SamplePage("p1", "/KB/a.pdf", 1, b"png")]
    good = OpenAICompat("http://x/v1", "k", "bon", client=_fake("Switch SW-C3 IP 10.0.13.1"))
    bad = OpenAICompat("http://x/v1", "k", "moyen", client=_fake("Switch SW-C3 IP 10.0.18.1", (2000, 1000)))
    results = run_models(pages, [("bon", good), ("moyen", bad)], progress=lambda *_: None)
    rows = summarize(pages, results, parse_prices(["bon=1.2/6"]), {"p1": "Switch SW-C3 IP 10.0.13.1"}, 3900)
    assert rows[0]["exactitude"] == "100.0 %" and rows[0]["valeurs critiques"] == "2/2"
    assert rows[1]["valeurs critiques"] == "1/2"
    assert rows[0]["coût/page ($)"] == round((1000 * 1.2 + 500 * 6) / 1e6, 4)
    assert rows[0]["coût 3900 pages ($)"] == round((1000 * 1.2 + 500 * 6) / 1e6 * 3900, 1)
    assert "| modèle |" in markdown_table(rows)


def test_modele_distant_exige_une_cle_hors_ligne_de_commande():
    with pytest.raises(ValueError, match="PBKB_OCRTEST_KEY_GEMINI"):
        parse_models(["gemini=gemini-4-neon@https://api.example/v1"], "http://vlm/v1", "k", {}, env={})
    (label, c), = parse_models(["gemini=gemini-4-neon@https://api.example/v1"], "http://vlm/v1", "k", {},
                               env={"PBKB_OCRTEST_KEY_GEMINI": "s3cret",
                                    "PBKB_OCRTEST_EXTRA_GEMINI": json.dumps({"reasoning_effort": "low"})})
    assert label == "gemini" and c.base == "https://api.example/v1" and c.extra == {"reasoning_effort": "low"}


def test_valeurs_critiques_et_similarite():
    assert critical_values("IP 10.0.13.1, réf. SW-C3, baie B2") >= {"10.0.13.1", "SW-C3"}
    assert similarity("a  b c", "a b c") == 1.0
