"""Mode « pistes » : réponse exacte + éléments approchants, sourcés, sans perdre les droits."""

from pbkb.answer import PISTES, answer
from pbkb.ingest import Processors, State, run_ingest
from pbkb.matrixbot import Brain, Incoming, UserResolver

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud, make_pdf


def _ingest(store, acl, tmp_path, files):
    run_ingest(FakeNextcloud(files), store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"],
               Processors(chunk_size=200, overlap=20, min_native_chars=10, dpi=72))


def test_pistes_consigne_et_droits(store, acl, tmp_path):
    _ingest(store, acl, tmp_path, {
        "/KB/Plans/baie-a.pdf": ("e", make_pdf(["Baie VDI lot 20 local technique, marque ECO 42U"])),
        "/KB/Plans/baie-b.pdf": ("e", make_pdf(["Baie scénographique local régie, liens cuivre et fibre"])),
        "/KB/Sécurité/codes.pdf": ("e", make_pdf(["Baie sécurité code 4321"])),
    })
    llm = FakeLLM()
    answer("référence de la baie scéno", ["kb-tous"], store, FakeEmbedder(), llm, pistes=5)
    system = next(c[0]["content"] for c in llm.calls if c[0]["role"] == "system")
    assert "Pistes approchantes (à vérifier)" in system and "au plus 5" in system.lower()
    assert all("4321" not in c[-1]["content"] for c in llm.calls)  # droits inchangés

    llm2 = FakeLLM()
    answer("référence de la baie scéno", ["kb-tous"], store, FakeEmbedder(), llm2)
    assert all("Pistes approchantes" not in c[0]["content"] for c in llm2.calls)  # mode strict par défaut


def test_pistes_diversite_par_document(store, acl, tmp_path):
    long_doc = make_pdf([f"Baie VDI page {i} : câblage cuivre, brassage, fibre optique" for i in range(8)])
    _ingest(store, acl, tmp_path, {
        "/KB/Plans/gros.pdf": ("e", long_doc),
        "/KB/Plans/autre.pdf": ("e", make_pdf(["Baie de brassage du bâtiment B, câblage cuivre"])),
    })
    llm = FakeLLM()
    answer("baie câblage cuivre", ["kb-tous"], store, FakeEmbedder(), llm, k=6, pistes=3)
    prompt = next(c[1]["content"] for c in llm.calls if c[0]["role"] == "system")
    assert prompt.count("gros.pdf") <= 2 and "autre.pdf" in prompt


def test_prefixe_pistes_en_direct():
    seen = []

    def ask(q, g, uid=None, notify=None, pistes=False):
        seen.append((q, pistes))
        return "ok"

    b = Brain("@atlas:pbcannes.org", ["Atlas"], UserResolver("pbcannes.org"), lambda uid: ["kb-tous"], ask)
    m = Incoming("!r:pbcannes.org", "$e", "@jean:pbcannes.org", "pistes : baie scéno ?", True, [])
    b.reply(m)
    assert seen[-1] == ("baie scéno ?", True)
    b.reply(Incoming("!r:pbcannes.org", "$f", "@jean:pbcannes.org", "baie scéno ?", True, []))
    assert seen[-1] == ("baie scéno ?", False)


def test_consigne_interdit_les_valeurs_deduites():
    assert "Ne déduis JAMAIS une valeur" in PISTES
