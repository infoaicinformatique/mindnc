from pathlib import Path

import httpx
import respx

from pbkb.acl import ALL, Acl
from pbkb.answer import answer
from pbkb.config import Settings
from pbkb.extract import chunk_pages, extract_pdf, Page
from pbkb.ingest import Processors, State, run_ingest
from pbkb.nextcloud import NextcloudClient

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud, make_pdf


def test_acl_longest_prefix_and_default_deny(acl):
    assert acl.groups_for("/KB/Plans/salle.pdf") == sorted(["kb-tous", ALL])
    assert acl.groups_for("/KB/Sécurité/alarme.pdf") == sorted(["kb-securite", ALL])
    assert acl.groups_for("/Ailleurs/x.pdf") == [ALL]  # personne sauf admins
    assert acl.groups_for("/KBX/x.pdf") == [ALL]  # pas de faux préfixe
    assert ALL in acl.effective(["admin"])
    assert ALL not in acl.effective(["kb-tous"])


def test_acl_yaml(tmp_path: Path):
    p = tmp_path / "acl.yaml"
    p.write_text("default: [x]\nadmin_groups: [admin]\nrules:\n  - path: /A\n    groups: [a]\n", encoding="utf-8")
    acl = Acl.load(p)
    assert acl.groups_for("/A/f.pdf") == sorted(["a", ALL])
    assert acl.groups_for("/B/f.pdf") == sorted(["x", ALL])


def test_extract_native_and_ocr_routing():
    pdf = make_pdf(["Plan du salon Croisette. Hauteur sous plafond 4,20 m. Switch 10.0.12.5", ""])
    calls = []
    pages = extract_pdf(pdf, lambda png: calls.append(png) or "TEXTE OCR", min_native_chars=20, dpi=72)
    assert [p.method for p in pages] == ["native", "ocr"]
    assert "4,20 m" in pages[0].text and pages[1].text == "TEXTE OCR"
    assert calls and calls[0][:4] == b"\x89PNG"
    assert [p.method for p in extract_pdf(pdf, None, 20)] == ["native", "skipped"]


def test_chunking_keeps_pages_and_overlap():
    text = " ".join(f"mot{i}" for i in range(600))
    chunks = chunk_pages([Page(1, text, "native"), Page(2, "court", "native")], size=500, overlap=100)
    assert {c[0] for c in chunks} == {1, 2}
    p1 = [c for c in chunks if c[0] == 1]
    assert all(len(c[2]) <= 500 for c in p1)
    assert p1[0][2].split()[-1] in p1[1][2]  # chevauchement
    assert all(not c[2].startswith("ot") for c in p1)  # pas de mot coupé


def _ingest(nc, store, acl, tmp_path, ocr=None):
    return run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "state.json"), ["/KB"],
                      Processors(ocr=ocr, chunk_size=400, overlap=50, min_native_chars=20, dpi=72))


def test_ingest_incremental_acl_and_delete(store, acl, tmp_path):
    nc = FakeNextcloud({
        "/KB/Plans/croisette.pdf": ("e1", make_pdf(["Salon Croisette hauteur sous plafond 4,20 m"])),
        "/KB/Sécurité/alarme.pdf": ("e1", make_pdf(["Code de la centrale alarme zone cuisine"])),
        "/KB/notes.txt": ("e1", b"ignored"),
    })
    r = _ingest(nc, store, acl, tmp_path)
    assert (r.seen, r.indexed, r.errors) == (2, 2, [])

    r = _ingest(nc, store, acl, tmp_path)
    assert (r.indexed, r.unchanged) == (0, 2)

    nc.files["/KB/Plans/croisette.pdf"] = ("e2", make_pdf(["Salon Croisette hauteur 4,30 m"]))
    del nc.files["/KB/Sécurité/alarme.pdf"]
    r = _ingest(nc, store, acl, tmp_path)
    assert (r.indexed, r.deleted) == (1, 1)

    acl.rules = [("/KB", ["kb-salle"])]
    r = _ingest(nc, store, acl, tmp_path)
    assert r.acl_updated == 1
    vec = FakeEmbedder().embed(["hauteur Croisette"])[0]
    assert store.search(vec, ["kb-tous"]) == []
    assert store.search(vec, ["kb-salle"])[0].text.endswith("4,30 m")


def test_ingest_deadline_stops(store, acl, tmp_path):
    nc = FakeNextcloud({"/KB/a.pdf": ("e", make_pdf(["texte assez long pour être natif"]))})
    r = run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"],
                   Processors(chunk_size=400, overlap=50, min_native_chars=20, dpi=72), deadline=0)
    assert r.stopped_by_deadline and r.indexed == 0


def test_answer_respects_rights_and_cites(store, acl, tmp_path):
    nc = FakeNextcloud({
        "/KB/Plans/croisette.pdf": ("e1", make_pdf(["Salon Croisette hauteur sous plafond 4,20 m"])),
        "/KB/Sécurité/alarme.pdf": ("e1", make_pdf(["Code de la centrale alarme 4242 salon Croisette"])),
    })
    _ingest(nc, store, acl, tmp_path)
    llm = FakeLLM()
    a = answer("hauteur sous plafond salon Croisette", ["kb-tous"], store, FakeEmbedder(), llm)
    prompt = llm.calls[0][1]["content"]
    assert "croisette.pdf" in prompt and "4242" not in prompt  # le plan de sécurité n'est jamais envoyé
    assert "<think>" not in a.text and "[1] croisette.pdf, p. 1 — " in a.text

    a = answer("alarme", [], store, FakeEmbedder(), FakeLLM())
    assert "aucun document" in a.text

    a = answer("alarme", ["kb-securite"], store, FakeEmbedder(), llm)
    assert "4242" in llm.calls[-1][1]["content"]


@respx.mock
def test_nextcloud_webdav_walk_and_groups():
    s = Settings(nextcloud_url="https://cloud.test", nextcloud_user="svc", nextcloud_app_password="pw")
    base = "https://cloud.test/remote.php/dav/files/svc"

    def ms(entries):
        resp = "".join(
            f"<d:response><d:href>/remote.php/dav/files/svc{h}</d:href><d:propstat><d:prop>"
            + ("<d:resourcetype><d:collection/></d:resourcetype>" if d else
               f"<d:resourcetype/><d:getetag>\"{e}\"</d:getetag><oc:fileid>{fid}</oc:fileid>"
               "<d:getcontentlength>10</d:getcontentlength>")
            + "</d:prop></d:propstat></d:response>"
            for h, d, e, fid in entries)
        return httpx.Response(207, text=f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
                                        f'xmlns:oc="http://owncloud.org/ns">{resp}</d:multistatus>')

    respx.route(method="PROPFIND", url=f"{base}/KB").mock(return_value=ms([
        ("/KB/", True, "", ""), ("/KB/Plans%20salle/", True, "", ""), ("/KB/a.pdf", False, "x1", "11")]))
    respx.route(method="PROPFIND", url=f"{base}/KB/Plans%20salle").mock(return_value=ms([
        ("/KB/Plans%20salle/", True, "", ""), ("/KB/Plans%20salle/b%C3%A9.pdf", False, "x2", "12")]))
    # La fiche du compte liste tous les groupes, même ceux que le compte de service n'administre pas
    respx.get("https://cloud.test/ocs/v1.php/cloud/users/ada").mock(return_value=httpx.Response(
        200, json={"ocs": {"meta": {"statuscode": 100},
                           "data": {"id": "ada", "groups": ["kb-tous", "technique"]}}}))

    nc = NextcloudClient(s)
    files = sorted(nc.walk("/KB"), key=lambda f: f.path)
    assert [(f.path, f.file_id, f.etag) for f in files] == [
        ("/KB/Plans salle/bé.pdf", "12", "x2"), ("/KB/a.pdf", "11", "x1")]
    assert nc.user_groups("ada") == ["kb-tous", "technique"]
    assert nc.link("12") == "https://cloud.test/f/12"


@respx.mock
def test_nextcloud_login_distinct_from_internal_id():
    """Compte AD : connexion avec le login, chemins WebDAV avec l'identifiant interne (GUID)."""
    import base64

    s = Settings(nextcloud_url="https://cloud.test", nextcloud_user="43E7-GUID",
                 nextcloud_login="svc-hermes", nextcloud_app_password="pw")
    route = respx.route(method="PROPFIND", url="https://cloud.test/remote.php/dav/files/43E7-GUID/KB").mock(
        return_value=httpx.Response(207, text='<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"/>'))
    nc = NextcloudClient(s)
    list(nc.walk("/KB"))
    assert route.called
    expected = "Basic " + base64.b64encode(b"svc-hermes:pw").decode()
    assert route.calls.last.request.headers["Authorization"] == expected
    assert nc._admin_auth == ("svc-hermes", "pw")


def test_llm_error_message_is_logged(caplog):
    """Un refus du serveur de modèles (ex. contexte dépassé) apparaît en clair dans le journal."""
    import pytest
    from pbkb.models import OpenAICompat

    msg = "request (12053 tokens) exceeds the available context size (8192 tokens)"
    with respx.mock:
        respx.post("http://llm.test/v1/chat/completions").mock(
            return_value=httpx.Response(400, json={"error": msg}))
        llm = OpenAICompat("http://llm.test/v1", "k", "qwen")
        with caplog.at_level("ERROR"), pytest.raises(httpx.HTTPStatusError):
            llm.chat([{"role": "user", "content": "x"}])
    assert "HTTP 400" in caplog.text and "exceeds the available context size" in caplog.text
