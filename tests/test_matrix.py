from pbkb.matrixbot import ERROR, HELP, REFUSED, Brain, Incoming, UserResolver, addressed_text, render

BOT = "@atlas:pbcannes.org"


def msg(body, sender="@jdupont:pbcannes.org", direct=False, mentions=(), thread=None):
    return Incoming("!r:pbcannes.org", "$ev", sender, body, direct, list(mentions), thread)


def test_resolver(tmp_path):
    f = tmp_path / "map.yaml"
    f.write_text('"@j.dupont:pbcannes.org": JDupont\n"@ext:autre.org": prestataire1\n')
    r = UserResolver("pbcannes.org", str(f))
    assert r.uid("@jdupont:pbcannes.org") == "jdupont"
    assert r.uid("@j.dupont:pbcannes.org") == "JDupont"
    assert r.uid("@jdupont:evil.org") is None  # fédéré : refusé
    assert r.uid("@ext:autre.org") == "prestataire1"  # sauf exception explicite
    assert UserResolver("pbcannes.org").uid("@a:pbcannes.org") == "a"


def test_addressed_text():
    names = ["Atlas"]
    assert addressed_text(msg("Hauteur salle ?", direct=True), BOT, names) == "Hauteur salle ?"
    assert addressed_text(msg("Hauteur salle ?"), BOT, names) is None  # salon sans mention
    assert addressed_text(msg("Atlas: hauteur salle ?"), BOT, names) == "hauteur salle ?"
    assert addressed_text(msg("@atlas hauteur ?"), BOT, names) == "hauteur ?"
    assert addressed_text(msg("atlas, hauteur ?"), BOT, names) == "hauteur ?"
    assert addressed_text(msg("Atlas hauteur ?", mentions=[BOT]), BOT, names) == "hauteur ?"
    assert addressed_text(msg("Hermétique ce plan"), BOT, names) is None
    # réponse citant un message : on retire la citation
    assert addressed_text(msg("> <@atlas:pbcannes.org> ancienne réponse\n\net la cuisine ?", direct=True),
                          BOT, names) == "et la cuisine ?"


def test_render_reply_thread_and_escape():
    c = render("**4,20 m** [1] <script>", msg("x"))
    assert c["m.relates_to"] == {"m.in_reply_to": {"event_id": "$ev"}}
    assert "<strong>4,20 m</strong>" in c["formatted_body"] and "<script>" not in c["formatted_body"]
    assert c["m.mentions"] == {"user_ids": ["@jdupont:pbcannes.org"]}
    t = render("ok", msg("x", thread="$root"))
    assert t["m.relates_to"]["rel_type"] == "m.thread" and t["m.relates_to"]["event_id"] == "$root"


def test_brain():
    asked = []

    def ask(q, g, uid=None, notify=None):
        asked.append((q, g))
        return "réponse"

    groups = {"jdupont": ["kb-tous"]}
    b = Brain(BOT, ["Atlas"], UserResolver("pbcannes.org"), lambda uid: groups[uid], ask)
    assert b.reply(msg("hauteur ?", direct=True)) == "réponse" and asked[-1] == ("hauteur ?", ["kb-tous"])
    assert b.reply(msg("discussion entre collègues")) is None
    assert b.reply(msg("aide", direct=True)) == HELP
    assert b.reply(msg("hauteur ?", sender="@x:evil.org", direct=True)) == REFUSED
    assert b.reply(msg("x", sender=BOT, direct=True)) is None
    assert b.reply(msg("hauteur ?", sender="@inconnu:pbcannes.org", direct=True)) == ERROR  # groupes KO


def test_resolver_synapse_mapping(tmp_path):
    """Correspondance relevée dans Synapse (sub OIDC = GUID Nextcloud), exceptions manuelles prioritaires."""
    manual = tmp_path / "matrix_users.yaml"
    manual.write_text('"@a.b:pbcannes.org": manuel\n')
    synced = tmp_path / "matrix_users.synapse.yaml"
    synced.write_text('{"@jean.dupont:pbcannes.org": "3F2504E0-4F89-11D3-9A0C-0305E82C3301", '
                      '"@a.b:pbcannes.org": "GUID-AB"}\n')
    r = UserResolver("pbcannes.org", str(manual))
    assert r.uid("@jean.dupont:pbcannes.org") == "3F2504E0-4F89-11D3-9A0C-0305E82C3301"
    assert r.uid("@a.b:pbcannes.org") == "manuel"
    assert r.uid("@autre:pbcannes.org") == "autre"  # pas de correspondance : partie locale
    synced.write_text('{"@autre:pbcannes.org": "GUID-AUTRE"}\n')
    import os
    os.utime(synced, (1, 1))  # nouvelle date : rechargé sans redémarrage
    assert r.uid("@autre:pbcannes.org") == "GUID-AUTRE"


def test_nom_affiche_applique_seulement_s_il_differe():
    import asyncio

    from nio import ProfileGetDisplayNameResponse

    from pbkb.matrixbot import MatrixBot

    class FakeClient:
        user_id = BOT

        def __init__(self, current):
            self.current, self.set = current, []

        async def get_displayname(self, uid):
            return ProfileGetDisplayNameResponse(self.current)

        async def set_displayname(self, name):
            self.set.append(name)

    for current, expected in (("hermes", ["Atlas"]), ("Atlas", [])):
        bot = MatrixBot.__new__(MatrixBot)
        bot.client, bot.display_name = FakeClient(current), "Atlas"
        asyncio.run(bot.apply_display_name())
        assert bot.client.set == expected


def test_changement_de_compte_ignore_l_ancienne_session(tmp_path):
    import asyncio
    import json

    from pbkb.matrixbot import MatrixBot

    class Stop(Exception):
        pass

    bot = MatrixBot.__new__(MatrixBot)
    bot.creds_file = tmp_path / "credentials.json"
    bot.creds_file.write_text(json.dumps({"user_id": "@hermes:s", "device_id": "D", "access_token": "t"}))
    bot.access_token, bot.password = "", "pw"

    class C:
        user = "@atlas:s"

        def restore_login(self, *a):
            raise AssertionError("ne doit pas restaurer la session d'un autre compte")

        async def login(self, *a, **k):
            raise Stop

    bot.client = C()
    bot.device_name = "Atlas"
    try:
        asyncio.run(bot.login())
    except Stop:
        pass
    assert not bot.creds_file.exists() and (tmp_path / "credentials-@hermes:s.json").exists()


def _bot_for_login(tmp_path, client):
    from pbkb.matrixbot import MatrixBot

    bot = MatrixBot.__new__(MatrixBot)
    bot.creds_file = tmp_path / "credentials.json"
    bot.access_token, bot.password, bot.device_name = "", "pw", "Atlas"
    bot.client = client
    return bot


class _LoginClient:
    def __init__(self, answers, whoami=None):
        self.user, self.answers, self.calls, self._whoami = "@atlas:s", answers, 0, whoami
        self.access_token = ""

    async def login(self, password, device_name=None):
        self.calls += 1
        return self.answers.pop(0)

    async def whoami(self):
        return self._whoami

    def restore_login(self, user_id, device_id, token):
        self.restored = (user_id, device_id, token)


def test_connexion_limitee_attend_le_delai_puis_reessaie(tmp_path, monkeypatch):
    import asyncio

    from nio import LoginError, LoginResponse

    waits = []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    c = _LoginClient([LoginError("Too Many Requests", "M_LIMIT_EXCEEDED", retry_after_ms=300_000),
                      LoginResponse("@atlas:s", "DEV", "tok")])
    bot = _bot_for_login(tmp_path, c)
    asyncio.run(bot.login())
    assert c.calls == 2 and waits == [305.0] and c.restored == ("@atlas:s", "DEV", "tok")


def test_mot_de_passe_refuse_pause_avant_arret(tmp_path, monkeypatch):
    import asyncio

    import pytest
    from nio import LoginError

    waits = []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    bot = _bot_for_login(tmp_path, _LoginClient([LoginError("Invalid username or password", "M_FORBIDDEN")]))
    with pytest.raises(RuntimeError, match="refusée"):
        asyncio.run(bot.login())
    assert waits == [900]


def test_session_revoquee_nouvelle_connexion(tmp_path):
    import asyncio
    import json

    from nio import LoginResponse, WhoamiError

    c = _LoginClient([LoginResponse("@atlas:s", "NEW", "tok2")],
                     whoami=WhoamiError("Invalid access token passed.", "M_UNKNOWN_TOKEN"))
    bot = _bot_for_login(tmp_path, c)
    bot.creds_file.write_text(json.dumps({"user_id": "@atlas:s", "device_id": "OLD", "access_token": "tok1"}))
    asyncio.run(bot.login())
    assert c.calls == 1 and c.restored[1] == "NEW" and (tmp_path / "credentials-revoque.json").exists()
