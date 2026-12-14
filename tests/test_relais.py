"""Questions posées à Atlas par un autre bot (l'Assistant IA) pour une personne du salon."""

from pbkb.matrixbot import RELAY_UNKNOWN, Brain, Folded, Incoming, UserResolver, fold, render

BOT = "@atlas:pbcannes.org"
IA = "@assistant:pbcannes.org"
JEAN, MARIE = "@jean:pbcannes.org", "@marie:pbcannes.org"
PISTES: list[bool] = []
GROUPS = {"jean": ["kb-tous", "kb-securite"], "marie": ["kb-tous"]}


def brain(asked, max_per_hour=3):
    def ask(q, g, uid=None, notify=None, pistes=False):
        asked.append((q, list(g), uid, getattr(g, "members", None)))
        PISTES.append(pistes)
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
    assert "réponse [1]" in brain(asked).reply(relay())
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


def human(thread="$racine", event="$h"):
    return Incoming("!r:pbcannes.org", event, JEAN, "!ia autre chose", False, [], thread, members=[JEAN, IA, BOT])


def test_une_seule_question_par_message_de_la_personne():
    asked = []
    b = brain(asked)
    assert b.reply(relay(event="$1"))
    assert b.reply(relay(event="$2")) is None  # relance sans nouveau message de la personne
    b.note_message(human(event="$h1"))
    assert b.reply(relay(event="$3"))  # la personne a réécrit dans le fil
    assert b.reply(relay(thread="$autre", event="$4"))  # autre fil : compteur séparé
    assert len(asked) == 3


def test_relais_anti_boucle_par_heure():
    asked = []
    b = brain(asked, max_per_hour=2)
    for i in range(3):
        b.note_message(human(event=f"$h{i}"))
        b.reply(relay(event=f"$r{i}"))
    assert len(asked) == 2


def test_relais_hors_fil_en_reponse():
    asked = []
    b = brain(asked)
    m = relay(thread=None, event="$r")
    m.reply_to = "$question"
    assert b.reply(m)
    m2 = relay(thread=None, event="$r3")
    m2.reply_to = "$question"
    assert b.reply(m2) is None  # même message d'origine
    b.note_message(Incoming("!r:pbcannes.org", "$question2", JEAN, "x", False, [], None, members=[JEAN]))
    m3 = relay(thread=None, event="$r4")
    m3.reply_to = "$question2"
    assert b.reply(m3)


def test_phrase_commencant_par_atlas_ignoree():
    asked = []
    b = brain(asked)
    assert b.reply(relay(body="Atlas confirme ne pas trouver le fournisseur.")) is None
    assert b.reply(relay(body="Atlas : quelle est la référence de la baie ?", event="$x"))
    assert asked[-1][0] == "quelle est la référence de la baie ?"


def test_bots_ne_comptent_pas_comme_personne():
    asked = []
    b = brain(asked)
    assert b.reply(relay(event="$1"))
    b.note_message(Incoming("!r:pbcannes.org", "$a", BOT, "réponse", False, [], "$racine", members=[]))
    b.note_message(Incoming("!r:pbcannes.org", "$i", IA, "Atlas, encore ?", False, [], "$racine", members=[]))
    assert b.reply(relay(event="$2")) is None


def test_reponse_dans_le_fil_et_mention_du_bot():
    c = render("réponse", relay())
    assert c["m.relates_to"]["event_id"] == "$racine" and c["m.mentions"] == {"user_ids": [IA]}


def test_personne_normale_inchangee():
    asked = []
    m = Incoming("!r:pbcannes.org", "$e", JEAN, "Atlas, hauteur ?", False, [], None, members=[JEAN, BOT])
    assert brain(asked).reply(m) == "réponse [1]" and asked[-1][2] == "jean"


def test_relais_en_mode_pistes():
    asked = []
    brain(asked).reply(relay(event="$p"))
    assert PISTES[-1] is True


def test_reponse_relayee_repliee():
    text = ("En bref : pas de référence pour la baie scéno ; 2 pistes.\n\n**Réponse exacte**\nIntrouvable.\n\n"
            "**Pistes approchantes (à vérifier)**\n– PV de recette [1]\n\n**Sources**\n[1] PV — https://nc/f/1")
    f = fold(text)
    assert f.brief == "pas de référence pour la baie scéno ; 2 pistes." and "En bref" not in f.rest
    c = render(f, relay())
    assert c["body"].startswith("Atlas — en bref : pas de référence") and "https://nc/f/1" in c["body"]
    assert "<details><summary>Détail et sources</summary>" in c["formatted_body"]
    assert c["formatted_body"].index("en bref") < c["formatted_body"].index("<details>")


def test_repli_sans_ligne_en_bref():
    f = fold("Je ne trouve pas cette information. Détails : rien [1].")
    assert f.brief == "Je ne trouve pas cette information." and f.rest.startswith("Je ne trouve")
    assert isinstance(brain([]).reply(relay(event="$z")), Folded)


def test_reponse_directe_non_repliee():
    c = render("réponse simple", relay())
    assert "<details>" not in c["formatted_body"]
