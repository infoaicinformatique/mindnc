"""Recherche par mots exacts et synonymes, fusionnée avec la recherche par le sens."""

from pbkb.answer import retrieve
from pbkb.motscles import Lexicon, fuse, lexicon, query_terms, terms_of
from pbkb.store import Hit

from conftest import FakeEmbedder


def _index(store, docs):
    """docs : (file_id, chemin, texte, groupes)."""
    emb = FakeEmbedder()
    store.ensure(emb.dim)
    for fid, path, text, groups in docs:
        name = path.rsplit("/", 1)[-1]
        store.upsert(fid, {"file_id": fid, "path": path, "name": name, "kind": "pdf", "groups": groups,
                           "link": ""}, [(1, 0, text)], emb.embed([f"{name}\n{text}"]), {})
    return emb


def test_terms_keep_acronyms_and_drop_stopwords():
    assert terms_of("as tu des information sur la partie rack informatique du palm beach ?") == \
        ["rack", "informatique", "palm", "beach"]
    assert terms_of("et sur CCTP ?") == ["cctp"]
    assert "b2" in terms_of("Quels équipements dans la baie B2 ?")


def test_synonyms_expand_both_ways():
    lx = Lexicon([["rack", "baie de brassage"], ["cctp", "cahier des clauses techniques particulières"]])
    assert "baie de brassage" in query_terms("le rack informatique", lx)
    assert "rack" in query_terms("où est la baie de brassage ?", lx)
    assert query_terms("la facture", lx) == ["facture"]


def test_lexicon_file_reloaded(tmp_path):
    f = tmp_path / "syn.yaml"
    f.write_text("synonymes:\n  - [devis, offre de prix]\n", encoding="utf-8")
    assert lexicon(f).groups == [["devis", "offre de prix"]]
    assert lexicon(tmp_path / "absent.yaml").groups == []


def test_keyword_search_finds_folder_name_and_respects_rights(store):
    filler = [(f"f{i}", f"/Base de connaissances/Divers/note {i}.pdf",
               f"Intervention du service technique numéro {i} sur l'éclairage et la piscine.", ["kb-tous"])
              for i in range(30)]
    _index(store, filler + [
        ("cctp", "/Base de connaissances/Marchés/CCTP/Lot 14.pdf",
         "Lot 14 courants faibles : fourniture et pose des équipements actifs.", ["kb-technique"]),
        ("rh", "/Base de connaissances/RH/CCTP mutuelle.pdf", "Garanties santé.", ["kb-rh"]),
    ])
    hits = store.keyword_search(["cctp"], ["kb-tous", "kb-technique"], 5)
    assert [h.file_id for h in hits] == ["cctp"]  # trouvé par le dossier ; le fichier RH reste invisible
    assert store.keyword_search(["cctp"], ["kb-tous"], 5) == []


def test_frequent_words_are_ignored(store):
    _index(store, [(f"f{i}", f"/kb/doc {i}.pdf", f"Palm Beach Cannes page {i}", ["g"]) for i in range(120)])
    assert store.keyword_search(["palm"], ["g"], 5) == []


def test_retrieve_brings_exact_match_back(store, tmp_path):
    syn = tmp_path / "syn.yaml"
    syn.write_text("synonymes:\n  - [rack, baie de brassage]\n", encoding="utf-8")
    # journaux d'intervention : proches de la question par le sens, sans le mot « rack »
    docs = [(f"f{i}", f"/kb/Service technique {i}.docx",
             f"Informatique de caisse du restaurant, Palm Beach, intervention {i}.", ["g"]) for i in range(60)]
    docs.append(("baie", "/kb/Réseau/Recette.pdf", "Baie de brassage B2 : deux commutateurs 48 ports.", ["g"]))
    emb = _index(store, docs)
    without = retrieve("rack informatique du palm beach", ["g"], store, emb, 4, keywords=False)
    assert "baie" not in [h.file_id for h in without]
    hits = retrieve("rack informatique du palm beach", ["g"], store, emb, 4, synonyms_file=str(syn))
    assert "baie" in [h.file_id for h in hits]


def test_fuse_rewards_hits_in_both_lists():
    h = lambda fid: Hit(0, fid, "", "", 1, "", "", file_id=fid)  # noqa: E731
    assert [x.file_id for x in fuse([h("a"), h("b")], [h("b"), h("c")], k=3)][0] == "b"


class _ReformLLM:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def chat(self, messages, **kw):
        self.calls.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_reformulate_parses_lines_and_survives_errors():
    from pbkb.answer import reformulate
    llm = _ReformLLM("1. baie de brassage VDI\n- alimentation onduleur baie\n\nrack informatique\nlocal informatique")
    assert reformulate("rack informatique", llm, 3) == ["baie de brassage VDI", "alimentation onduleur baie",
                                                       "local informatique"]
    assert reformulate("x", _ReformLLM(RuntimeError("down")), 3) == []
    assert reformulate("x", llm, 0) == [] and len(llm.calls) == 1


def test_retrieve_multi_finds_what_a_single_search_misses(store):
    from pbkb.answer import retrieve_multi
    docs = [(f"f{i}", f"/kb/Service technique {i}.docx", f"Informatique de caisse, intervention {i}.", ["g"])
            for i in range(60)]
    docs.append(("asi", "/kb/Lot 19/Onduleur 60 kVA.pdf", "Onduleur 60 kVA armoire SAFEPOWER rackable.", ["g"]))
    emb = _index(store, docs)
    single = retrieve_multi("rack informatique", ["g"], store, emb, 4, keywords=False)
    assert "asi" not in [h.file_id for h in single]
    hits = retrieve_multi("rack informatique", ["g"], store, emb, 4, keywords=False,
                          llm=_ReformLLM("onduleur alimentation baie"), reformulations=2, multi_k=6)
    assert "asi" in [h.file_id for h in hits] and len(hits) <= 6


def test_cjk_characters_are_removed():
    from pbkb.answer import strip_cjk
    assert strip_cjk("les plans 蒙élec confirment") == "les plans élec confirment"
    assert strip_cjk("Baie VDI 800 x 600 [1]") == "Baie VDI 800 x 600 [1]"
