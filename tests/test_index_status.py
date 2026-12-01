import json
import time

from pbkb.index_status import StatusWriter, describe
from pbkb.matrixbot import INDEX_STATUS_RE, Brain, Incoming, UserResolver


def test_regex():
    for t in ["état de l'index", "Etat de l’indexation ?", "statut index", "état de la base", "index", "indexation ?"]:
        assert INDEX_STATUS_RE.match(t), t
    for t in ["Quel est l'état du disjoncteur ?", "index des plans du salon", "Hauteur du salon ?"]:
        assert not INDEX_STATUS_RE.match(t), t


def test_describe_filtre_par_groupes_et_progression(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({
        "1": {"path": "/IT/a.pdf", "groups": ["Technique", "__admin__"], "kind": "pdf", "chunks": 3},
        "2": {"path": "/IT/b.docx", "groups": ["Technique", "__admin__"], "kind": "office", "chunks": 5},
        "3": {"path": "/Secu/c.pdf", "groups": ["kb-securite", "__admin__"], "kind": "pdf", "chunks": 2},
        "4": {"path": "/IT/scan.pdf", "groups": ["Technique", "__admin__"], "kind": "pdf", "chunks": 0}}))
    w = StatusWriter(tmp_path / "ingest_status.json", every=0)
    w.start(10)
    w.step(indexed=2, errors=0, done=4)
    txt = describe(["Technique"], tmp_path)
    assert "**2**" in txt and "1 PDF" in txt and "1 Word/Excel/texte" in txt
    assert "c.pdf" not in txt and "Secu" not in txt  # aucun nom de fichier
    assert "Sans texte exploitable pour l'instant : 1 PDF" in txt  # le scan n'est pas compté comme interrogeable
    assert "en cours" in txt and "4 / 10 fichiers examinés (40 %)" in txt
    assert "**0**" in describe(["Salle"], tmp_path)
    w.finish()
    assert "terminée" in describe(["Technique"], tmp_path)
    # interrompue : plus d'activité depuis longtemps
    w.start(10)
    data = json.loads((tmp_path / "ingest_status.json").read_text())
    data["updated"] = time.time() - 3600
    (tmp_path / "ingest_status.json").write_text(json.dumps(data))
    assert "interrompue" in describe(["Technique"], tmp_path)


def test_describe_sans_fichier_de_progression(tmp_path):
    assert "pas encore été construit" in describe(["Technique"], tmp_path)
    (tmp_path / "state.json").write_text("{}")
    assert "en cours" in describe(["Technique"], tmp_path)  # state.json modifié à l'instant


def test_brain_commande_etat_index():
    seen = []
    brain = Brain("@hermes:s", ["Hermès"], UserResolver("s"), lambda uid: ["Technique"],
                  lambda *a, **k: "question", index_status=lambda g: seen.append(g) or "ÉTAT")
    msg = lambda b: Incoming("!r:s", "$e", "@jean:s", b, True, [])  # noqa: E731
    assert brain.reply(msg("état de l'index")) == "ÉTAT" and seen == [["Technique"]]
    assert brain.reply(msg("Hauteur du salon ?")) == "question"


def test_run_ingest_ecrit_la_progression(tmp_path, store, acl):
    from conftest import FakeEmbedder, FakeNextcloud, make_pdf
    from pbkb.ingest import Processors, State, run_ingest

    nc = FakeNextcloud({"/KB/a.pdf": ("e1", make_pdf(["Salon Croisette hauteur 4,20 m"])),
                        "/KB/b.pdf": ("e2", make_pdf(["Salon Riviera hauteur 3,80 m"]))})
    w = StatusWriter(tmp_path / "ingest_status.json", every=0)
    run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "state.json"), ["/KB"], Processors(), status=w)
    st = json.loads((tmp_path / "ingest_status.json").read_text())
    assert st["running"] is False and st["total"] == 2 and st["done"] == 2 and st["indexed"] == 2
