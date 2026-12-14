"""Questions posées à Atlas par un autre bot (l'Assistant IA) pour une personne du salon."""

from pbkb.matrixbot import RELAY_UNKNOWN, Brain, Incoming, UserResolver, render

BOT = "@atlas:pbcannes.org"
IA = "@assistant:pbcannes.org"
JEAN, MARIE = "@jean:pbcannes.org", "@marie:pbcannes.org"
GROUPS = {"jean": ["kb-tous", "kb-securite"], "marie": ["kb-tous"]}


def brain(asked, max_per_hour=3):
    def ask(q, g, uid=None, notify=None):
        asked.append((q, list(g), uid, getattr(g, "members", None)))
        return "réponse [1]"

    return Brain(BOT, ["Atlas"], UserResolver("pbcannes.org"), lambda uid: GROUPS[uid], ask,
                 ignored_members=[IA], relay_bots=[IA], relay_max_per_hour=max_per_hour)


def relay(body="Atlas, référence de la baie B2 ?", requester=JEAN, members=(JEAN, IA, BOT), direct=False,
          thread="$racine", event="$ev"):
    m = Incoming("!r:pbcannes.org", event, IA, body, direct, [], thread, members=list(members))
    m.requester = requester
    return m


def test_relais_avec_les_droits_du_demandeur():
    asked = []
    assert brain(asked).reply(relay()) == "réponse [1]"
    q, groups, uid, members = asked[-1]
    assert q == "référence de la baie B2 ?" and uid == "jean" and groups == ["kb-tous", "kb-securite"]


def test_relais_limite_aux_droits_communs_du_salon():
    asked = []
    brain(asked).reply(relay(members=(JEAN, MARIE, IA, BOT)))
    _, groups, uid, _ = asked[-1]
    assert uid == "jean"
    from pbkb.acl import can_see
    assert not can_see(["kb-securite"], groups_obj := brain([])._audience(
        relay(members=(JEAN, MARIE, IA, BOT)), GROUPS["jean"]))
    assert can_see(["kb-tous"], groups_obj)


def test_relais_refuse_sans_demandeur_connu():
    asked = []
    b = brain(asked)
    assert b.reply(relay(requester=None)) == RELAY_UNKNOWN
    assert b.reply(relay(requester=IA, thread="$a")) == RELAY_UNKNOWN  # le bot lui-même
    assert b.reply(relay(requester="@x:evil.org", members=("@x:evil.org", IA, BOT), thread="$b")) == RELAY_UNKNOWN
    assert b.reply(relay(requester=MARIE, thread="$c")) == RELAY_UNKNOWN  # pas membre du salon
    assert asked == []


def test_relais_jamais_en_prive():
    asked = []
    assert brain(asked).reply(relay(direct=True, members=(IA, BOT))) is None
    assert asked == []


def test_relais_anti_boucle_par_fil():
    asked = []
    b = brain(asked, max_per_hour=2)
    assert b.reply(relay(event="$1")) and b.reply(relay(event="$2"))
    assert b.reply(relay(event="$3")) is None  # 3e relais dans le même fil
    assert b.reply(relay(thread="$autre", event="$4"))  # autre fil : compteur séparé
    assert len(asked) == 3


def test_reponse_dans_le_fil_et_mention_du_bot():
    c = render("réponse", relay())
    assert c["m.relates_to"]["event_id"] == "$racine" and c["m.mentions"] == {"user_ids": [IA]}


def test_personne_normale_inchangee():
    asked = []
    m = Incoming("!r:pbcannes.org", "$e", JEAN, "Atlas, hauteur ?", False, [], None, members=[JEAN, BOT])
    assert brain(asked).reply(m) == "réponse [1]" and asked[-1][2] == "jean"
