from pathlib import Path

import pytest

from pbkb import qualite as ql
from pbkb.answer import Answer
from pbkb.cli import main
from pbkb.store import Hit


def hit(name, path=None):
    return Hit(score=0.9, text="", path=path or f"/Infos technique/DOE/{name}", name=name, page=1,
               link="https://x", method="text")


def test_example_file_loads():
    qs = ql.load_questions(Path(__file__).parents[1] / "config/questions-qualite.yaml")
    assert len(qs) >= 20
    assert len({q.id for q in qs}) == len(qs)
    lant = next(q for q in qs if q.id == "doe-lanterneaux")
    assert lant.groupes == ["Technique"] and lant.domaine == "Technique"
    assert lant.contient[0] == ["lanterneau", "lanterneaux"]
    assert {q.domaine for q in qs} >= {"Technique", "Sécurité", "Finance", "RH", "Droits"}


def test_duplicate_ids_refused(tmp_path):
    f = tmp_path / "q.yaml"
    f.write_text("questions:\n  - {id: a, question: x}\n  - {id: a, question: y}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        ql.load_questions(f)


def test_score_full_and_partial():
    q = ql.Question("q", "Que disent les DOE ?", sources=["ARTELIA", "PCM5"],
                    contient=[["lanterneau", "lanterneaux"], "désenfumage"], exclut=["4,20"])
    text = "Les lanterneaux de DESENFUMAGE sont reçus [1].\n\n**Sources**\n[1] PV ARTELIA"
    crit, det = ql.score_question(q, text, [hit("PV ARTELIA.pdf")], [hit("PV ARTELIA.pdf"), hit("PCM5.pdf")])
    assert crit == {"recherche": True, "citation": True, "contenu": True, "exclusion": True}
    assert "2/2" in det["recherche"]
    # mots attendus présents seulement dans la liste des sources : ne comptent pas
    crit, det = ql.score_question(q, "Rien [1].\n\n**Sources**\n[1] lanterneaux désenfumage", [], [])
    assert crit["contenu"] is False and crit["citation"] is False


def test_refusal():
    q = ql.Question("r", "Coupe du monde ?", attendu="refus")
    ok, _ = ql.score_question(q, "Je ne trouve pas cette information dans les documents auxquels vous avez accès.", [], [])
    assert ok == {"refus": True}
    bad, det = ql.score_question(q, "La France [1].", [hit("x.pdf")], [])
    assert bad == {"refus": False} and "1 source" in det["refus"]


def test_without_sources_requires_citation():
    q = ql.Question("s", "?")
    assert ql.score_question(q, "Oui.", [], [])[0] == {"sourcée": False}
    assert ql.score_question(q, "Oui [1].", [hit("a.pdf")], [])[0] == {"sourcée": True}


def test_run_compare_and_report(tmp_path):
    qs = [ql.Question("a", "lanterneaux ?", domaine="Technique", sources=["PCM5"], contient=["désenfumage"]),
          ql.Question("b", "hors base ?", attendu="refus", domaine="Général"),
          ql.Question("c", "plante ?")]
    answers = {"lanterneaux ?": Answer("Désenfumage [1].", [hit("PCM5.pdf")]),
               "hors base ?": Answer("Je ne trouve pas cette information.", [])}

    def ask(text, groups):
        if text == "plante ?":
            raise RuntimeError("modèle indisponible")
        return answers[text]

    res = ql.run(qs, lambda q: ["Technique"], ask, lambda t, g: [hit("PCM5.pdf")], progress=lambda m: None)
    assert [r.etat for r in res] == ["OK", "OK", "ERREUR"]
    base = tmp_path / "qualite"
    ql.save(res, base / "20261213-100000", {"date": "13/12/2026"})

    answers["lanterneaux ?"] = Answer("Je ne trouve pas cette information.", [])
    res2 = ql.run(qs, lambda q: ["Technique"], ask, lambda t, g: [], progress=lambda m: None)
    before = ql.previous(base)
    worse, better = ql.compare(res2, before)
    assert [w[0] for w in worse] == ["a"] and "recherche" in worse[0][3]
    text = ql.report(res2, {"date": "x", "modeles": {"réponse": "m"}}, worse, better, before["a"]["_run"])
    assert "1 régression" in text and "| Technique |" in text and "modèle indisponible" in text


def test_judge_parses_verdict():
    q = ql.Question("j", "?", reponse="Réf")
    assert ql.judge(lambda m: '<think>…</think>{"note": 2, "motif": "conforme"}', q, "x") == (2, "conforme")
    assert ql.judge(lambda m: "bof", q, "x")[0] == 0


def test_cli_qualite(tmp_path, monkeypatch, store):
    from conftest import FakeEmbedder

    monkeypatch.chdir(tmp_path)
    (tmp_path / "q.yaml").write_text(
        "defaut: {groupes: [Technique]}\nquestions:\n"
        "  - {id: a, question: \"lanterneaux ?\", contient: [désenfumage]}\n"
        "  - {id: b, question: \"finance ?\", domaine: Finance, actif: false}\n", encoding="utf-8")

    class Svc:
        class s:
            top_k = 8
        llm = type("L", (), {"model": "qwen"})()
        embedder = FakeEmbedder()
        embedder.model = "emb"
        claude = None

        def acl(self):
            from pbkb.acl import Acl
            return Acl()

        def ask(self, q, groups):
            assert groups == ["Technique"]
            return Answer("Désenfumage [1].", [hit("PCM5.pdf")])

    Svc.store = store
    store.ensure(FakeEmbedder.dim)
    monkeypatch.setattr("pbkb.cli.get_services", lambda: Svc())
    with pytest.raises(SystemExit) as e:
        main(["qualite", "--fichier", "q.yaml"])
    assert e.value.code == 0
    reports = list((tmp_path / "data/qualite").glob("*/rapport.md"))
    assert len(reports) == 1 and "Score global : 100 %" in reports[0].read_text(encoding="utf-8")
