"""Mémoire à long terme apprise automatiquement : extraction, rappel, isolation, RGPD."""

import asyncio
import datetime as dt
import json

from qdrant_client import QdrantClient

from conftest import FakeEmbedder
from pbkb.matrixbot import Brain, Incoming, UserResolver
from pbkb.mcp_server import YamlTokenVerifier
from pbkb.memory import MemoryService, Note, Souvenir, parse, render
from pbkb.memory_index import RecallIndex, point_id
from test_memory import BOT, GUID_J, GUID_M, JEAN, MARIE, SERVER, Clock, FakeBackend

PATH_J = "/Mémoires Atlas/jean.dupont.md"


class Extractor:
    """Faux modèle : renvoie les souvenirs prévus pour chaque message."""

    def __init__(self, plan: dict[str, list[str]]):
        self.plan, self.prompts = plan, []

    def __call__(self, messages):
        user = messages[-1]["content"]
        self.prompts.append(user)
        for key, facts in self.plan.items():
            if key in user.split("Dernier message de l'utilisateur :")[-1]:
                return "<think>…</think>" + json.dumps({"souvenirs": facts})
        return '{"souvenirs": []}'


def service(chat, with_index=True):
    b, clock = FakeBackend(), Clock()
    emb = FakeEmbedder()
    index = RecallIndex(QdrantClient(location=":memory:"), "souvenirs", emb.embed) if with_index else None
    mem = MemoryService(b, "/Mémoires Atlas", chat=chat, now=clock, index=index, recall_k=3,
                        background=lambda fn: fn())
    return mem, b, clock, index


def test_note_souvenirs_aller_retour():
    n = Note(uid=GUID_J, user="jean.dupont", souvenirs=[Souvenir("Gère le site Croisette.", "2026-12-01"),
                                                        Souvenir("Sans date.")], learning=False, exists=True)
    text = render(n, dt.datetime(2026, 12, 11, 9))
    assert "- 2026-12-01 · Gère le site Croisette." in text and "apprentissage: non" in text
    back = parse(text, GUID_J, "jean.dupont")
    assert back.souvenirs == n.souvenirs and back.learning is False
    assert parse(render(Note(uid=GUID_J, user="j"), dt.datetime.now()), GUID_J, "j").learning is True


def test_apprend_des_messages_sans_secret_ni_doublon():
    chat = Extractor({"je m'occupe": ["Gère la maintenance du site Croisette.", "Mot de passe : Azerty123"],
                      "encore": ["gère la maintenance du site Croisette"]})
    mem, b, clock, _ = service(chat)
    added = mem.learn_now(JEAN, GUID_J, "je m'occupe de la maintenance à Croisette, où est la CTA ?")
    assert added == ["Gère la maintenance du site Croisette."]  # le secret n'est jamais gardé
    assert "- 2026-11-30 · Gère la maintenance du site Croisette." in b.files[PATH_J]
    assert "Azerty" not in b.files[PATH_J]
    assert mem.learn_now(JEAN, GUID_J, "encore une question sur Croisette") == []  # même fait : pas de doublon
    assert b.files[PATH_J].count("maintenance du site Croisette") == 1
    # le modèle ne voit que le message de la personne et ses propres souvenirs
    assert "Gère la maintenance" in chat.prompts[-1] and "Extraits" not in chat.prompts[-1]


def test_quasi_doublon_remplace_par_le_plus_recent():
    chat = Extractor({"Riviera": ["Gère la maintenance du site Riviera."]})
    mem, b, clock, index = service(chat)
    mem.learn_now(JEAN, GUID_J, "Désormais je m'occupe du Riviera")
    index.similar = lambda uid, text: ("Gère la maintenance du site Riviera.", 0.95)
    chat.plan = {"Riviera": ["Gère désormais la maintenance du site Riviera."]}
    clock.t += dt.timedelta(days=3)
    mem.learn_now(JEAN, GUID_J, "Pour info je suis toujours au Riviera")
    note = mem.load(JEAN, GUID_J)
    assert [s.text for s in note.souvenirs] == ["Gère désormais la maintenance du site Riviera."]
    assert note.souvenirs[0].date == "2026-12-03"


def test_rappel_pertinent_et_isole_par_personne():
    mem, b, clock, index = service(Extractor({}))
    note = mem.load(JEAN, GUID_J)
    note.souvenirs = [Souvenir(t, "2026-11-20") for t in [
        "Gère la maintenance du site Croisette.", "Préfère des réponses courtes en liste.",
        "Suit le chantier de la cuisine centrale.", "Travaille de nuit le week-end.",
        "Responsable des groupes froids du Riviera."]]
    mem.save(JEAN, note)
    marie = mem.load(MARIE, GUID_M)
    marie.souvenirs = [Souvenir("Responsable de la piscine et des groupes froids.", "2026-11-20")]
    mem.save(MARIE, marie)

    got = [s.text for s in mem.recall(mem.load(JEAN, GUID_J), "panne des groupes froids du Riviera")]
    assert got[0] == "Responsable des groupes froids du Riviera." and len(got) <= 3
    assert all("piscine" not in t for t in got)
    # Marie, même question : uniquement ses souvenirs
    assert [s.text for s in mem.recall(mem.load(MARIE, GUID_M), "groupes froids du Riviera")] == \
        ["Responsable de la piscine et des groupes froids."]
    mem._sync(mem.load(MARIE, GUID_M))
    assert set(index.search(GUID_M, "groupes froids Riviera croisette cuisine", 50)) == \
        {"Responsable de la piscine et des groupes froids."}
    # seconde barrière : un point mal étiqueté n'est jamais rendu à une autre personne
    from qdrant_client import models as qm
    index.c.upsert(index.col, points=[qm.PointStruct(id=point_id(GUID_J, "x"), vector=FakeEmbedder().embed(
        ["piscine"])[0], payload={"uid": GUID_J, "text": "Secret de Jean sur la piscine."})])
    assert "Secret de Jean sur la piscine." not in index.search(GUID_M, "piscine", 50)


def test_note_corrigee_a_la_main_resynchronise_l_index():
    mem, b, clock, index = service(Extractor({}))
    note = mem.load(JEAN, GUID_J)
    note.souvenirs = [Souvenir(f"Suit l'équipement numéro {i} du bâtiment {i}.", "2026-11-20") for i in range(6)]
    note.souvenirs.append(Souvenir("Gère la chaufferie du Croisette.", "2026-11-20"))
    mem.save(JEAN, note)
    assert mem.recall(mem.load(JEAN, GUID_J), "chaufferie")[0].text == "Gère la chaufferie du Croisette."
    b.files[PATH_J] = b.files[PATH_J].replace("- 2026-11-20 · Gère la chaufferie du Croisette.\n", "")
    assert all("chaufferie" not in s.text for s in mem.recall(mem.load(JEAN, GUID_J), "chaufferie"))
    assert "Gère la chaufferie du Croisette." not in index.search(GUID_J, "chaufferie", 50)


def test_commandes_rgpd():
    chat = Extractor({"je gère": ["Gère la chaufferie du Croisette."]})
    mem, b, clock, index = service(chat)
    mem.learn_now(JEAN, GUID_J, "je gère la chaufferie, quelle pression ?")
    assert "Gère la chaufferie du Croisette." in mem.command(JEAN, GUID_J, "ma mémoire")
    assert "n'apprends plus rien" in mem.command(JEAN, GUID_J, "n'apprends plus")
    chat.plan = {"je gère": ["Gère aussi la piscine."]}
    assert mem.learn_now(JEAN, GUID_J, "je gère aussi la piscine maintenant") == []
    assert "en pause" in mem.command(JEAN, GUID_J, "ma mémoire")
    assert "reparti" in mem.command(JEAN, GUID_J, "apprends à nouveau")
    assert mem.learn_now(JEAN, GUID_J, "je gère aussi la piscine maintenant") == ["Gère aussi la piscine."]
    assert "1 élément" in mem.command(JEAN, GUID_J, "oublie piscine")
    assert "piscine" not in b.files[PATH_J] and "Gère aussi la piscine." not in index.search(GUID_J, "piscine", 9)
    mem.command(JEAN, GUID_J, "oublie tout")
    assert "chaufferie" not in b.files[PATH_J] and index.search(GUID_J, "chaufferie", 9) == {}


def test_brain_apprend_en_arriere_plan_du_seul_message():
    chat = Extractor({"je gère": ["Gère le site Croisette."]})
    mem, b, clock, _ = service(chat)
    queued = []
    mem.background = queued.append  # la réponse part avant l'apprentissage
    asked = []
    resolver = UserResolver(SERVER)
    resolver.uid = lambda mxid: {JEAN: GUID_J, MARIE: GUID_M}.get(mxid)
    brain = Brain(BOT, ["Atlas"], resolver, lambda uid: ["Technique"],
                  lambda q, g, uid, notify, user_context="": asked.append(user_context) or "Réponse : 4,20 m [1]",
                  memory=mem)
    msg = lambda body, sender=JEAN: Incoming("!r:pbcannes.org", "$e", sender, body, True, [])  # noqa: E731
    assert brain.reply(msg("je gère le site Croisette : hauteur du salon ?")) == "Réponse : 4,20 m [1]"
    assert len(queued) == 1 and "Croisette" not in b.files[PATH_J].split("## Souvenirs")[1].split("##")[0]
    queued.pop()()
    assert "Gère le site Croisette." in b.files[PATH_J] and "4,20" not in b.files[PATH_J]
    brain.reply(msg("hauteur du salon Riviera ?"))
    assert "Gère le site Croisette." in asked[-1]  # rappelé pour la question suivante
    brain.reply(msg("hauteur du salon Riviera ?", MARIE))
    assert asked[-1] == ""  # rien de Jean chez Marie


def test_sans_index_rappel_par_mots():
    mem, b, clock, _ = service(Extractor({}), with_index=False)
    note = mem.load(JEAN, GUID_J)
    note.souvenirs = [Souvenir(t, "2026-11-20") for t in ["Gère la piscine.", "Gère le spa.", "Aime le café.",
                                                         "Suit la toiture du Riviera."]]
    mem.save(JEAN, note)
    assert [s.text for s in mem.recall(mem.load(JEAN, GUID_J), "fuite toiture Riviera")] == \
        ["Suit la toiture du Riviera."]


def test_jeton_mcp_porte_la_personne(tmp_path):
    f = tmp_path / "t.yaml"
    import hashlib
    f.write_text("clients:\n  - name: h\n    sha256: \"%s\"\n    groups: [a]\n    memoire: \"%s\"\n"
                 "  - name: sans\n    sha256: \"%s\"\n    groups: [a]\n"
                 % (hashlib.sha256(b"t1").hexdigest(), JEAN, hashlib.sha256(b"t2").hexdigest()))
    v = YamlTokenVerifier(f)
    assert asyncio.run(v.verify_token("t1")).claims["memoire"] == JEAN
    assert asyncio.run(v.verify_token("t2")).claims["memoire"] == ""


def test_mcp_memoire_de_la_seule_personne_du_jeton():
    from types import SimpleNamespace

    from pbkb.mcp_server import memory_for

    mem, b, clock, _ = service(Extractor({}))
    s = SimpleNamespace(matrix_server_name=SERVER, matrix_user_map_file=None)
    svc = SimpleNamespace(s=s, memory=mem, groups_for_user=lambda uid: ["Technique"])
    assert memory_for(svc, "") is None and memory_for(svc, "@x:autre.org") is None  # aucun compte, compte fédéré
    found = memory_for(svc, JEAN)
    assert found == (mem, "jean.dupont")
    svc.memory = None
    assert memory_for(svc, JEAN) is None  # mémoire désactivée


def test_mcp_extraits_tenus_dans_le_budget():
    from pbkb.mcp_server import budget

    res = [{"document": f"d{i}", "text": "mot " * 500} for i in range(30)]  # 30 × 2 000 caractères
    out = budget(res, 5000)
    assert sum(len(r["text"]) for r in out) <= 5000 + 10 and [r["document"] for r in out] == ["d0", "d1", "d2"]
    assert out[-1]["text"].endswith("[…]") and budget(res[:1], 5000) == res[:1]
