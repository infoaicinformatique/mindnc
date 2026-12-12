"""Dans un salon, la réponse est lue par tous ses membres : Atlas n'utilise que les documents
lisibles par chacun d'eux (demandeur compris)."""


from pbkb.acl import ALL, Audience, can_see
from pbkb.answer import answer
from pbkb.facts import FactStore, Voted
from pbkb.ingest import Processors, State, run_ingest
from pbkb.matrixbot import Brain, Incoming, UserResolver

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud, make_pdf

SERVER = "pbcannes.org"
BOT = "@atlas:pbcannes.org"
JEAN, MARIE, PAUL = "@jean.dupont:pbcannes.org", "@marie.martin:pbcannes.org", "@paul:pbcannes.org"
HERMES, EXTERNE = "@hermes:pbcannes.org", "@x:autre.org"


def test_can_see_et_audience():
    assert can_see(["kb-tous", ALL], ["kb-tous"])
    assert not can_see(["kb-securite", ALL], ["kb-tous"])
    room = Audience(["kb-tous", "kb-securite"], [["kb-tous"]])
    assert can_see(["kb-tous", ALL], room) and not can_see(["kb-securite", ALL], room)
    # document ouvert à deux groupes : lisible si chacun a l'un des deux
    assert can_see(["a", "b"], Audience(["a"], [["b"], ["a", "c"]]))
    assert not can_see(["a", "b"], Audience(["a"], [["b"], []]))  # un membre sans droits
    assert list(room) == ["kb-tous", "kb-securite"]  # reste une liste ordinaire pour le reste du code


def _indexed(store, acl, tmp_path):
    nc = FakeNextcloud({
        "/KB/Plans/salon.pdf": ("e", make_pdf(["Salon Croisette : hauteur sous plafond 4,20 m"])),
        "/KB/Sécurité/codes.pdf": ("e", make_pdf(["Local technique Croisette : code d'acces 4321, hauteur 2,50 m"])),
    })
    run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"],
               Processors(chunk_size=600, overlap=50, min_native_chars=10))


def test_recherche_limitee_aux_documents_communs(store, acl, tmp_path):
    _indexed(store, acl, tmp_path)
    vec = FakeEmbedder().embed(["Croisette hauteur code local technique"])[0]
    seul = {h.name for h in store.search(vec, ["kb-tous", "kb-securite"], 8)}
    assert seul == {"salon.pdf", "codes.pdf"}
    salon = {h.name for h in store.search(vec, Audience(["kb-tous", "kb-securite"], [["kb-tous"]]), 8)}
    assert salon == {"salon.pdf"}
    assert store.search(vec, Audience(["kb-tous", "kb-securite"], [["kb-tous"], []]), 8) == []

    a = answer("code du local technique Croisette", Audience(["kb-securite"], [["kb-tous"]], ["Marie Martin"]), store,
               FakeEmbedder(), FakeLLM())
    assert a.sources == [] and "pas accessibles à Marie Martin, membre de ce salon" in a.text
    assert "message privé" in a.text and "4321" not in a.text and "codes.pdf" not in a.text
    # réponse possible avec les documents communs, mais d'autres sont réservés : les membres sont nommés
    room = Audience(["kb-tous", "kb-securite"], [["kb-tous"], ["kb-tous"], ["kb-tous", "kb-securite"]],
                    ["Marie Martin", "Luc", "Paul"])
    a = answer("Croisette hauteur code local technique", room, store, FakeEmbedder(), FakeLLM())
    assert {h.name for h in a.sources} <= {"salon.pdf"} and a.sources
    assert "Luc et Marie Martin n’y ont pas accès" in a.text and "Paul" not in a.text.split("_D'autres")[-1]
    # tout le monde a les droits : aucune mention
    a = answer("Croisette hauteur", Audience(["kb-tous"], [["kb-tous"]], ["Marie Martin"]), store, FakeEmbedder(), FakeLLM())
    assert "accès" not in a.text
    a = answer("code du local technique Croisette", ["kb-securite"], store, FakeEmbedder(), FakeLLM())
    assert {h.name for h in a.sources} == {"codes.pdf"}


def test_contradiction_cachee_si_un_membre_ne_voit_pas_la_source(tmp_path):
    facts = FactStore(tmp_path / "f.db")
    facts.replace_file("1", "/KB/a.pdf", "a.pdf", ["kb-tous"], [("p. 1", Voted("SW-B2", "IP", "10.0.12.5", "relevée"))])
    facts.replace_file("2", "/KB/Sécurité/b.pdf", "b.pdf", ["kb-securite"],
                       [("p. 1", Voted("SW-B2", "IP", "10.0.12.9", "relevée"))])
    facts.refresh_contradictions()
    c = facts.contradictions()[0]
    assert facts.visible_contradiction(c, ["kb-tous", "kb-securite"]) is not None
    assert facts.visible_contradiction(c, Audience(["kb-tous", "kb-securite"], [["kb-tous"]])) is None


def _brain(asked, groups=None, ignored=()):
    groups = groups or {"G-J": ["kb-tous", "kb-securite"], "G-M": ["kb-tous"], "G-P": ["kb-tous", "kb-securite"]}
    calls = []

    def groups_for_user(uid):
        calls.append(uid)
        if uid == "G-ERR":
            raise RuntimeError("Nextcloud injoignable")
        return groups[uid]

    def ask(q, g, uid, notify, user_context=""):
        asked.append(g)
        return "réponse"

    resolver = UserResolver(SERVER)
    resolver.uid = lambda mxid: {JEAN: "G-J", MARIE: "G-M", PAUL: "G-P", HERMES: "G-ERR"}.get(mxid)
    return Brain(BOT, ["Atlas"], resolver, groups_for_user, ask, ignored_members=list(ignored)), calls


def test_brain_droits_communs_du_salon():
    asked = []
    brain, calls = _brain(asked)
    room = lambda members: Incoming("!r:pbcannes.org", "$e", JEAN, "Atlas code du local ?", False, [BOT],  # noqa: E731
                                    room_name="Technique", members=members)
    # Jean (Sécurité) avec Paul (Sécurité) : droits communs = ceux de Jean
    brain.reply(room([BOT, JEAN, PAUL]))
    assert getattr(asked[-1], "members", None) == [["kb-securite", "kb-tous"]]
    # Marie rejoint (ou est invitée) : seuls les documents « kb-tous » restent utilisables
    brain.reply(room([BOT, JEAN, PAUL, MARIE]))
    assert asked[-1].members == [["kb-securite", "kb-tous"], ["kb-tous"]] and list(asked[-1]) == ["kb-tous", "kb-securite"]
    # groupes gardés en cache : pas de nouvel appel pour Paul
    assert calls.count("G-P") == 1
    # compte inconnu (autre serveur) ou en erreur → sans droits
    brain.reply(room([JEAN, EXTERNE]))
    assert asked[-1].members == [[]]
    brain.reply(room([JEAN, HERMES]))
    assert asked[-1].members == [[]]
    # message privé : droits du seul demandeur
    brain.reply(Incoming("!dm:pbcannes.org", "$e", JEAN, "code du local ?", True, [], members=[JEAN, BOT]))
    assert not hasattr(asked[-1], "members")


def test_brain_comptes_ignores():
    asked = []
    brain, _ = _brain(asked, ignored=[HERMES])
    brain.reply(Incoming("!r:pbcannes.org", "$e", JEAN, "Atlas code ?", False, [BOT], members=[JEAN, HERMES, BOT]))
    assert asked[-1].members == []


def test_brain_noms_des_membres():
    asked = []
    brain, _ = _brain(asked)
    brain.reply(Incoming("!r:pbcannes.org", "$e", JEAN, "Atlas code ?", False, [BOT], members=[JEAN, MARIE, PAUL, BOT],
                         member_names={MARIE: "Marie Martin", PAUL: ""}))
    assert asked[-1].labels == ["Marie Martin", "paul"]
    assert asked[-1].blocking(["kb-securite"]) == ["Marie Martin"]
