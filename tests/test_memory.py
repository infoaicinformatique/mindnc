import datetime as dt

from pbkb.matrixbot import Brain, Incoming, UserResolver
from pbkb.memory import MemoryService, file_name, parse, render, Note

SERVER = "pbcannes.org"
BOT = "@hermes:pbcannes.org"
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
    return MemoryService(b, "/Mémoires Hermès", chat=chat, ttl_minutes=30, groups=groups, now=clock), b, clock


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
    path = "/Mémoires Hermès/jean.dupont.md"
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
    assert "4,20" not in b.files["/Mémoires Hermès/jean.dupont.md"]


def test_brain_avec_memoire():
    mem, b, _ = service(lambda m: "Quelle est la hauteur sous plafond du salon Riviera ?", groups=["Technique"])
    asked = []

    def ask(q, groups, uid, notify, user_context=""):
        asked.append((q, uid, user_context))
        return "réponse [1]"

    resolver = UserResolver(SERVER)
    resolver.uid = lambda mxid: {JEAN: GUID_J, MARIE: GUID_M}.get(mxid)
    groups = {GUID_J: ["Technique"], GUID_M: ["Salle"]}
    brain = Brain(BOT, ["Hermès"], resolver, lambda uid: groups[uid], ask, memory=mem)
    msg = lambda body, sender=JEAN: Incoming("!r:pbcannes.org", "$e", sender, body, True, [])  # noqa: E731

    assert "C'est noté" in brain.reply(msg("retiens que je gère le site Croisette"))
    assert brain.reply(msg("Hauteur salon Croisette ?")) == "réponse [1]"
    assert asked[-1][2] == "- je gère le site Croisette."  # préférences passées au modèle, pas comme source
    r = brain.reply(msg("Et pour le Riviera ?"))
    assert r.startswith("_Compris : « Quelle est la hauteur sous plafond du salon Riviera ? »_")
    # Marie n'est pas dans le groupe Technique : pas de mémoire, question transmise telle quelle
    assert brain.reply(msg("retiens que x", MARIE)) == "réponse [1]" and asked[-1] == ("retiens que x", GUID_M, "")
    assert "/Mémoires Hermès/marie.martin.md" not in b.files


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
    brain = Brain(BOT, ["Hermès"], resolver, lambda uid: ["Technique"],
                  lambda q, g, uid, notify, user_context="": f"R:{q}", memory=Broken())
    assert brain.reply(Incoming("!r:pbcannes.org", "$e", JEAN, "Hauteur ?", True, [])) == "R:Hauteur ?"
