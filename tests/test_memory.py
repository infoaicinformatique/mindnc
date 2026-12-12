import datetime as dt

from pbkb.matrixbot import Brain, Incoming, UserResolver
from pbkb.memory import MemoryService, file_name, parse, render, Note

SERVER = "pbcannes.org"
BOT = "@atlas:pbcannes.org"
JEAN, MARIE = "@jean.dupont:pbcannes.org", "@marie.martin:pbcannes.org"
GUID_J, GUID_M = "GUID-JEAN", "GUID-MARIE"


class FakeBackend:
    def __init__(self):
        self.files, self.shares, self.dirs = {}, [], set()

    def read_text(self, path):
        return self.files.get(path)

    def upload(self, path, data):
        self.files[path] = data.decode()

    def mkdir(self, path):
        self.dirs.add(path)

    def share_with_user(self, path, uid, permissions=1):
        self.shares.append((path, uid, permissions))


class Clock:
    def __init__(self):
        self.t = dt.datetime(2026, 11, 30, 10, 0)

    def __call__(self):
        return self.t


def service(chat=None, groups=None):
    b, clock = FakeBackend(), Clock()
    return MemoryService(b, "/Mémoires Atlas", chat=chat, ttl_minutes=30, groups=groups, now=clock), b, clock


def test_file_name_and_roundtrip():
    assert file_name(JEAN) == "jean.dupont.md" and file_name("@../x:s") == "x.md"
    n = Note(uid=GUID_J, user="jean.dupont", retenir=["Site Croisette."], conversation=["Hauteur salon Croisette ?"],
             room="!r", conversation_at=dt.datetime(2026, 11, 30, 10), groups_hash="abc", exists=True)
    back = parse(render(n, dt.datetime(2026, 11, 30, 10, 5)), GUID_J, "jean.dupont")
    assert back.retenir == n.retenir and back.conversation == n.conversation and back.room == "!r"
    assert parse(render(n, dt.datetime.now()), GUID_M, "x") is None  # note d'un autre identifiant : ignorée


def test_retiens_oublie_et_partage_unique():
    mem, b, _ = service()
    assert "C'est noté" in mem.command(JEAN, GUID_J, "retiens que je m'occupe du site Croisette")
    path = "/Mémoires Atlas/jean.dupont.md"
    assert "site Croisette" in b.files[path]
    assert b.shares == [(path, GUID_J, 3)]  # partagée avec Jean seul, modifiable
    mem.command(JEAN, GUID_J, "retiens : réponses courtes")
    assert len(b.shares) == 1  # partagée une seule fois
    assert "site Croisette" in mem.command(JEAN, GUID_J, "ma mémoire")
    assert "oublié" in mem.command(JEAN, GUID_J, "oublie Croisette")
    assert "site Croisette" not in b.files[path] and "réponses courtes" in b.files[path]
    assert "Je n'ai rien retenu" in mem.command(MARIE, GUID_M, "ma mémoire")  # Marie ne voit rien de Jean
    assert mem.command(JEAN, GUID_J, "Hauteur du salon Croisette ?") is None  # pas une commande
    mem.command(JEAN, GUID_J, "oublie tout")
    assert "réponses courtes" not in b.files[path]


def test_conversation_reformulee_puis_oubliee():
    calls = []

    def chat(messages):
        calls.append(messages[-1]["content"])
        return "<think>…</think>Quelle est la hauteur sous plafond du salon Riviera ?"

    mem, b, clock = service(chat)
    g = ["Technique"]
    q, ctx = mem.prepare(JEAN, GUID_J, "!r", g, "Hauteur sous plafond du salon Croisette ?")
    assert q == "Hauteur sous plafond du salon Croisette ?" and not calls  # pas d'historique : pas de LLM
    mem.record(JEAN, GUID_J, "!r", g, q)
    q2, _ = mem.prepare(JEAN, GUID_J, "!r", g, "Et pour le Riviera ?")
    assert q2 == "Quelle est la hauteur sous plafond du salon Riviera ?" and "Croisette" in calls[-1]
    # autre salon, groupes changés ou 31 minutes plus tard : on repart de zéro
    assert mem.prepare(JEAN, GUID_J, "!autre", g, "Et pour le Riviera ?")[0] == "Et pour le Riviera ?"
    assert mem.prepare(JEAN, GUID_J, "!r", ["Autre"], "Et pour le Riviera ?")[0] == "Et pour le Riviera ?"
    clock.t += dt.timedelta(minutes=31)
    assert mem.prepare(JEAN, GUID_J, "!r", g, "Et pour le Riviera ?")[0] == "Et pour le Riviera ?"
    # Marie n'hérite jamais de la conversation de Jean
    assert mem.prepare(MARIE, GUID_M, "!r", g, "Et pour le Riviera ?")[0] == "Et pour le Riviera ?"
    # la note ne contient que des questions, aucune réponse ni extrait
    assert "4,20" not in b.files["/Mémoires Atlas/jean.dupont.md"]


def test_brain_avec_memoire():
    mem, b, _ = service(lambda m: "Quelle est la hauteur sous plafond du salon Riviera ?", groups=["Technique"])
    asked = []

    def ask(q, groups, uid, notify, user_context=""):
        asked.append((q, uid, user_context))
        return "réponse [1]"

    resolver = UserResolver(SERVER)
    resolver.uid = lambda mxid: {JEAN: GUID_J, MARIE: GUID_M}.get(mxid)
    groups = {GUID_J: ["Technique"], GUID_M: ["Salle"]}
    brain = Brain(BOT, ["Atlas"], resolver, lambda uid: groups[uid], ask, memory=mem)
    msg = lambda body, sender=JEAN: Incoming("!r:pbcannes.org", "$e", sender, body, True, [])  # noqa: E731

    assert "C'est noté" in brain.reply(msg("retiens que je gère le site Croisette"))
    assert brain.reply(msg("Hauteur salon Croisette ?")) == "réponse [1]"
    assert asked[-1][2] == "- je gère le site Croisette."  # préférences passées au modèle, pas comme source
    r = brain.reply(msg("Et pour le Riviera ?"))
    assert r.startswith("_Compris : « Quelle est la hauteur sous plafond du salon Riviera ? »_")
    # Marie n'est pas dans le groupe Technique : pas de mémoire, question transmise telle quelle
    assert brain.reply(msg("retiens que x", MARIE)) == "réponse [1]" and asked[-1] == ("retiens que x", GUID_M, "")
    assert "/Mémoires Atlas/marie.martin.md" not in b.files


def test_brain_memoire_en_panne_repond_quand_meme():
    class Broken:
        def enabled_for(self, g):
            return True

        def command(self, *a):
            raise RuntimeError("Nextcloud indisponible")

        def prepare(self, *a):
            raise RuntimeError("Nextcloud indisponible")

        def record(self, *a):
            raise RuntimeError("Nextcloud indisponible")

    resolver = UserResolver(SERVER)
    brain = Brain(BOT, ["Atlas"], resolver, lambda uid: ["Technique"],
                  lambda q, g, uid, notify, user_context="": f"R:{q}", memory=Broken())
    assert brain.reply(Incoming("!r:pbcannes.org", "$e", JEAN, "Hauteur ?", True, [])) == "R:Hauteur ?"


# ---------------------------------------------------------------- mémoire des salons, fils et espaces

ROOM_SSI, ROOM_CVC, SPACE = "!ssi:pbcannes.org", "!cvc:pbcannes.org", "!technique:pbcannes.org"


def room_brain(mem, asked):
    def ask(q, groups, uid, notify, user_context=""):
        asked.append((q, uid, user_context))
        return "réponse [1]"

    resolver = UserResolver(SERVER)
    resolver.uid = lambda mxid: {JEAN: GUID_J, MARIE: GUID_M}.get(mxid)
    groups = {GUID_J: ["Technique"], GUID_M: ["Salle"]}
    return Brain(BOT, ["Atlas"], resolver, lambda uid: groups[uid], ask, memory=mem)


def room_msg(body, sender=JEAN, room=ROOM_SSI, name="SSI", thread=None, spaces=None):
    m = Incoming(room, "$e", sender, "Atlas " + body, False, [BOT], thread_root=thread, room_name=name,
                 spaces=[(SPACE, "Technique")] if spaces is None else spaces)
    return m


def test_memoire_de_salon_distincte_et_partagee_par_ses_membres():
    mem, b, _ = service(groups=["Technique"])
    asked = []
    brain = room_brain(mem, asked)
    assert "C'est noté pour le salon « SSI »" in brain.reply(room_msg("retiens que le salon suit la centrale CMSI du RDP"))
    ssi = [p for p in b.files if "/Salons/ssi-" in p]
    assert len(ssi) == 1 and "centrale CMSI" in b.files[ssi[0]]
    assert b.shares == []  # note de salon : jamais partagée avec une personne
    assert not any(p.endswith("jean.dupont.md") for p in b.files)  # la mémoire personnelle n'est pas touchée
    # Marie (hors groupe Technique) est membre du salon : elle profite de sa mémoire
    brain.reply(room_msg("Où est la centrale ?", sender=MARIE))
    assert "centrale CMSI du RDP" in asked[-1][2] and asked[-1][1] == GUID_M
    # un autre salon a sa propre mémoire, distincte
    brain.reply(room_msg("Où est la centrale ?", room=ROOM_CVC, name="CVC"))
    assert "CMSI" not in asked[-1][2]


def test_memoire_personnelle_uniquement_en_prive():
    mem, b, _ = service(groups=["Technique"])
    asked = []
    brain = room_brain(mem, asked)
    brain.reply(Incoming("!dm:pbcannes.org", "$e", JEAN, "retiens que je suis chef SSI", True, []))
    brain.reply(room_msg("Qui gère la centrale ?"))
    assert "chef SSI" not in asked[-1][2]  # pas de mémoire personnelle dans un salon
    brain.reply(Incoming("!dm:pbcannes.org", "$e", JEAN, "Qui gère la centrale ?", True, []))
    assert "chef SSI" in asked[-1][2]
    assert "Je n'ai encore rien retenu pour ce salon" in brain.reply(room_msg("ma mémoire"))


def test_fil_herite_du_salon_qui_herite_de_l_espace():
    mem, b, _ = service()
    asked = []
    brain = room_brain(mem, asked)
    assert "pour l'espace « Technique »" in brain.reply(room_msg("retiens pour l'espace que les réponses sont en mètres"))
    brain.reply(room_msg("retiens que le salon suit la centrale CMSI"))
    brain.reply(room_msg("retiens que ce fil traite du test du 15 décembre", thread="$fil"))
    brain.reply(room_msg("Quand a lieu le test ?", thread="$fil"))
    ctx = asked[-1][2]
    assert "test du 15 décembre" in ctx and "centrale CMSI" in ctx and "en mètres" in ctx
    # le salon ne voit pas la mémoire du fil, mais voit celle de l'espace
    brain.reply(room_msg("Quand a lieu le test ?"))
    assert "15 décembre" not in asked[-1][2] and "en mètres" in asked[-1][2]
    # un sous-espace hérite aussi : salon CVC de l'espace Technique
    brain.reply(room_msg("Unités ?", room=ROOM_CVC, name="CVC"))
    assert "en mètres" in asked[-1][2] and "CMSI" not in asked[-1][2]
    shown = brain.reply(room_msg("mémoire du fil", thread="$fil"))
    assert "le fil" in shown and "(héritée)" in shown and "Technique" in shown
    assert "Ce message n'est pas dans le fil" in brain.reply(room_msg("retiens pour le fil que x"))


def test_apprentissage_de_salon_avec_consigne_dediee():
    prompts = []

    def chat(messages):
        prompts.append(messages[0]["content"])
        return '{"souvenirs": ["Le salon suit le remplacement des CTA du RDP."]}'

    mem, b, _ = service(chat)
    t = mem.scope("salon", ROOM_CVC, "CVC")
    assert mem.learn_now_for(t, "on remplace les CTA du RDP la semaine prochaine") == [
        "Le salon suit le remplacement des CTA du RDP."]
    assert "SUJET du salon" in prompts[-1]
    assert "CTA du RDP" in b.files[t.path]


def test_espaces_parents_lus_dans_l_etat_matrix():
    import asyncio

    from nio import RoomGetStateResponse

    from pbkb.matrixbot import MatrixBot

    states = {
        "!ssi": [{"type": "m.space.parent", "state_key": "!tech", "content": {"via": ["pbcannes.org"]}},
                 {"type": "m.space.parent", "state_key": "!vieux", "content": {}}],  # lien retiré
        "!tech": [{"type": "m.room.name", "content": {"name": "Technique"}},
                  {"type": "m.space.parent", "state_key": "!pb", "content": {"via": ["pbcannes.org"]}}],
        "!pb": [{"type": "m.room.name", "content": {"name": "Palm Beach"}},
                {"type": "m.space.parent", "state_key": "!ssi", "content": {"via": ["x"]}}],  # boucle ignorée
    }

    class Client:
        calls = 0

        async def room_get_state(self, room_id):
            Client.calls += 1
            return RoomGetStateResponse(states.get(room_id, []), room_id)

    bot = MatrixBot.__new__(MatrixBot)
    bot.client, bot._state_cache = Client(), {}
    assert asyncio.run(bot.spaces_of("!ssi")) == [("!tech", "Technique"), ("!pb", "Palm Beach")]
    n = Client.calls
    asyncio.run(bot.spaces_of("!ssi"))
    assert Client.calls == n  # état gardé en cache


def test_formules_naturelles_d_enregistrement():
    from pbkb.memory import natural_memory_command as n

    assert n("note que le code du local change lundi") == "retiens que le code du local change lundi"
    assert n("Note bien que la baie B2 est au niveau -1") == "retiens que la baie B2 est au niveau -1"
    assert n("N’oublie pas qu'il faut redémarrer le NVR") == "retiens que il faut redémarrer le NVR"
    assert n("peux-tu retenir que je suis responsable réseau ?") == "retiens que je suis responsable réseau"
    assert n("est-ce que tu peux te rappeler que SW-B2 a été remplacé ?") == "retiens que SW-B2 a été remplacé"
    assert n("Est-ce que tu peux te souvenir que je préfère les réponses courtes, s'il te plaît") \
        == "retiens que je préfère les réponses courtes"
    assert n("rappelle-toi : le TGBT est au sous-sol") == "retiens que le TGBT est au sous-sol"
    assert n("garde en mémoire que la fibre arrive en B2") == "retiens que la fibre arrive en B2"
    assert n("merci de noter que le prestataire clim est Dalkia") == "retiens que le prestataire clim est Dalkia"
    assert n("stp retiens que mon poste est le 214") == "retiens que mon poste est le 214"
    assert n("note pour le salon que la réunion est le mardi") == "retiens pour le salon que la réunion est le mardi"
    # Les vraies questions restent des recherches dans les documents
    for q in ("tu te rappelles l'IP du switch ?", "tu te rappelles que le switch est en B2 ?",
              "est-ce que tu peux te rappeler de l'IP du switch ?", "note l'adresse IP du switch SW-B2",
              "Quelle est la note de calcul du TGBT ?", "rappelle-moi l'IP du NVR", "peux-tu me donner la HSP ?"):
        assert n(q) is None, q


def test_formules_naturelles_en_prive_et_dans_un_salon():
    mem, b, _ = service(groups=["Technique"])
    assert "C'est noté" in mem.command(JEAN, GUID_J, "n'oublie pas que je m'occupe du site Croisette")
    assert "site Croisette" in mem.command(JEAN, GUID_J, "ma mémoire")
    assert mem.command(JEAN, GUID_J, "tu te rappelles le site dont je m'occupe ?") is None
    asked = []
    brain = room_brain(mem, asked)
    assert "C'est noté pour le salon « SSI »" in brain.reply(room_msg("note que la centrale CMSI est au RDP"))
    assert "C'est noté pour le salon « SSI »" in brain.reply(
        room_msg("est-ce que tu peux te rappeler pour le salon que l'essai a lieu le 15 ?"))
    ssi = [p for p in b.files if "/Salons/ssi-" in p]
    assert "centrale CMSI est au RDP" in b.files[ssi[0]] and "essai a lieu le 15" in b.files[ssi[0]]
    # sans mention d'Atlas dans un salon : rien n'est enregistré, le bot ne répond pas
    silent = Incoming(ROOM_SSI, "$e", JEAN, "note que le badge est perdu", False, [], room_name="SSI",
                      spaces=[(SPACE, "Technique")])
    assert brain.reply(silent) is None
    assert "badge" not in b.files[ssi[0]]
