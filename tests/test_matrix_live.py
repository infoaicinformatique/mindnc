"""Test de bout en bout contre un vrai serveur Synapse (désactivé par défaut).

    PBKB_TEST_HS=http://127.0.0.1:8008 PBKB_TEST_SERVER=pbcannes.test pytest tests/test_matrix_live.py

Comptes attendus : hermes / pw-hermes, jdupont / pw-jdupont, intrus / pw-intrus.
"""

import asyncio
import os
import time

import pytest

HS = os.environ.get("PBKB_TEST_HS")
SERVER = os.environ.get("PBKB_TEST_SERVER", "pbcannes.test")
pytestmark = pytest.mark.skipif(not HS, reason="PBKB_TEST_HS non défini")


async def _user(name, store):
    store.mkdir(parents=True, exist_ok=True)
    from nio import AsyncClient, AsyncClientConfig
    c = AsyncClient(HS, f"@{name}:{SERVER}", store_path=str(store),
                    config=AsyncClientConfig(encryption_enabled=True, store_sync_tokens=False))
    await c.login(f"pw-{name}", device_name="test")
    await c.sync(timeout=1000, full_state=True)
    if c.should_upload_keys:
        await c.keys_upload()
    return c


async def _wait_reply(c, room_id, after_ts, timeout=40):
    """Synchronise jusqu'à recevoir (et déchiffrer) une réponse du bot dans le salon."""
    from nio import RoomMessageText
    got = []

    async def cb(room, ev):
        if room.room_id == room_id and ev.sender == f"@hermes:{SERVER}" and ev.server_timestamp >= after_ts:
            got.append(ev)

    c.add_event_callback(cb, RoomMessageText)
    try:
        deadline = time.time() + timeout
        while time.time() < deadline and not got:
            await c.sync(timeout=1000)
            if c.should_query_keys:
                await c.keys_query()
            if c.should_claim_keys:
                await c.keys_claim(c.get_users_for_key_claiming())
        return got[0] if got else None
    finally:
        c.event_callbacks = [e for e in c.event_callbacks if e.func is not cb]


def test_live_dm_encrypted_and_group_mention(tmp_path):
    from pbkb.matrixbot import Brain, MatrixBot, UserResolver

    async def scenario():
        bot_id = f"@hermes:{SERVER}"
        brain = Brain(bot_id, ["Hermès", "Hermes"], UserResolver(SERVER),
                      lambda uid: {"jdupont": ["kb-tous"], "intrus": []}[uid],
                      lambda q, g, uid, notify: f"**Réponse** à « {q} » avec {g} [1]")
        bot = MatrixBot(HS, bot_id, "pw-hermes", str(tmp_path / "bot"), brain, allowed_inviter_server=SERVER)
        task = asyncio.create_task(bot.run())
        await asyncio.sleep(3)

        user = await _user("jdupont", tmp_path / "u")
        # 1) message privé chiffré
        r = await user.room_create(is_direct=True, invite=[bot_id], initial_state=[
            {"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}])
        dm = r.room_id
        for _ in range(40):
            await user.sync(timeout=1000)
            if bot_id in user.rooms[dm].users:
                break
        assert bot_id in user.rooms[dm].users, "le bot n'a pas rejoint le salon privé"
        if user.should_query_keys:
            await user.keys_query()
        t0 = int(time.time() * 1000)
        await user.room_send(dm, "m.room.message", {"msgtype": "m.text", "body": "Quelle hauteur sous plafond ?"},
                             ignore_unverified_devices=True)
        ev = await _wait_reply(user, dm, t0)
        assert ev is not None, "pas de réponse (chiffrée) du bot"
        assert "Quelle hauteur sous plafond ?" in ev.body and "kb-tous" in ev.body
        assert ev.source["content"]["m.relates_to"]["m.in_reply_to"]["event_id"]
        assert "<strong>Réponse</strong>" in ev.source["content"]["formatted_body"]
        assert ev.decrypted, "la réponse aurait dû être chiffrée"

        # 2) salon à plusieurs : silence sans mention, réponse avec mention
        intrus = await _user("intrus", tmp_path / "i")
        r = await user.room_create(invite=[bot_id, f"@intrus:{SERVER}"])
        grp = r.room_id
        await intrus.join(grp)
        for _ in range(40):
            await user.sync(timeout=1000)
            if bot_id in user.rooms[grp].users:
                break
        t1 = int(time.time() * 1000)
        await user.room_send(grp, "m.room.message", {"msgtype": "m.text", "body": "on déjeune à midi ?"})
        assert await _wait_reply(user, grp, t1, timeout=6) is None
        t2 = int(time.time() * 1000)
        await user.room_send(grp, "m.room.message", {"msgtype": "m.text", "body": "Hermès : où est le TGBT ?"})
        ev = await _wait_reply(user, grp, t2)
        assert ev is not None and "où est le TGBT ?" in ev.body

        task.cancel()
        for c in (user, intrus):
            await c.close()
        await bot.close()

    asyncio.run(scenario())


def test_live_token_login_and_restart_keeps_e2ee(tmp_path):
    """Connexion par jeton (cas OIDC), puis redémarrage : le bot doit encore lire les messages chiffrés."""
    import httpx

    from pbkb.matrixbot import Brain, MatrixBot, UserResolver

    bot_id = f"@hermes:{SERVER}"
    token = httpx.post(f"{HS}/_matrix/client/v3/login", json={
        "type": "m.login.password", "identifier": {"type": "m.id.user", "user": "hermes"},
        "password": "pw-hermes", "initial_device_display_name": "jeton admin"}).json()["access_token"]

    def make_bot():
        brain = Brain(bot_id, ["Hermès"], UserResolver(SERVER), lambda uid: ["kb-tous"], lambda q, g, uid, notify: f"R:{q}")
        return MatrixBot(HS, bot_id, "", str(tmp_path / "bot"), brain, allowed_inviter_server=SERVER,
                         access_token=token)

    async def scenario():
        user = await _user("jdupont", tmp_path / "u")
        dm = None
        for round_ in (1, 2):
            bot = make_bot()
            task = asyncio.create_task(bot.run())
            await asyncio.sleep(3)
            if dm is None:
                r = await user.room_create(is_direct=True, invite=[bot_id], initial_state=[
                    {"type": "m.room.encryption", "state_key": "", "content": {"algorithm": "m.megolm.v1.aes-sha2"}}])
                dm = r.room_id
                for _ in range(40):
                    await user.sync(timeout=1000)
                    if bot_id in user.rooms[dm].users:
                        break
            if user.should_query_keys:
                await user.keys_query()
            t0 = int(time.time() * 1000)
            await user.room_send(dm, "m.room.message", {"msgtype": "m.text", "body": f"question {round_}"},
                                 ignore_unverified_devices=True)
            ev = await _wait_reply(user, dm, t0)
            assert ev is not None and ev.body == f"R:question {round_}", f"tour {round_}"
            task.cancel()
            await bot.close()
        await user.close()

    asyncio.run(scenario())


def test_live_notify_and_morning_summary(tmp_path):
    """Message d'attente (escalade) envoyé depuis le fil de calcul, puis publication du résumé du matin."""
    from pbkb.matrixbot import Brain, MatrixBot, UserResolver

    bot_id = f"@hermes:{SERVER}"

    def ask(q, g, uid, notify):
        notify("Question complexe : je consulte Claude…")
        return "Réponse finale [1]"

    async def scenario():
        user = await _user("jdupont", tmp_path / "u")
        r = await user.room_create(name="Base de connaissances", invite=[bot_id])
        room = r.room_id
        brain = Brain(bot_id, ["Hermès"], UserResolver(SERVER), lambda uid: ["kb-tous"], ask)
        bot = MatrixBot(HS, bot_id, "pw-hermes", str(tmp_path / "bot"), brain, allowed_inviter_server=SERVER,
                        summary_room=room, summary_dir=str(tmp_path / "resumes"))
        task = asyncio.create_task(bot.run())
        await asyncio.sleep(3)
        for _ in range(40):
            await user.sync(timeout=1000)
            if room in user.rooms and bot_id in user.rooms[room].users:
                break
        got = []
        from nio import RoomMessageText

        async def cb(rm, ev):
            if rm.room_id == room and ev.sender == bot_id:
                got.append(ev.body)
        user.add_event_callback(cb, RoomMessageText)
        await user.room_send(room, "m.room.message", {"msgtype": "m.text", "body": "Hermès : compare les plans"})
        (tmp_path / "resumes").mkdir()
        (tmp_path / "resumes" / "a_publier.md").write_text("# Résumé du matin\n\nAucune nouvelle contradiction.\n")
        deadline = time.time() + 90
        while time.time() < deadline and len(got) < 3:
            await user.sync(timeout=1000)
        task.cancel()
        await bot.close()
        await user.close()
        return got

    got = asyncio.run(scenario())
    assert any("je consulte Claude" in b for b in got), got
    assert any(b.startswith("Réponse finale") for b in got), got
    assert any("Résumé du matin" in b for b in got), got
    assert not (tmp_path / "resumes" / "a_publier.md").exists()
