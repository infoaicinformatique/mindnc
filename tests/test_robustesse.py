import asyncio
import json

import httpx
import pytest
import respx

from pbkb.answer import SECRETS_NOTE, answer
from pbkb.ingest import Processors, State, run_ingest
from pbkb.matrixbot import (ERROR, ERROR_ALERTED, MODEL_TOO_LONG, MODEL_UNAVAILABLE, Brain, Incoming, MatrixBot,
                            UserResolver)
from pbkb.models import ModelError, OpenAICompat

from conftest import FakeEmbedder, FakeNextcloud, make_pdf

URL = "http://llm.test/v1/chat/completions"
OK = httpx.Response(200, json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]})


def llm():
    return OpenAICompat("http://llm.test/v1", "k", "qwen", retry_wait=0)


# ------------------------------------------------------------------ client de modèles

@respx.mock
def test_retry_once_on_transient_error():
    route = respx.post(URL).mock(side_effect=[httpx.Response(503, text="model loading"), OK])
    assert llm().chat([{"role": "user", "content": "q"}]) == "OK" and route.call_count == 2


@respx.mock
def test_context_too_long_not_retried():
    route = respx.post(URL).mock(return_value=httpx.Response(
        400, json={"error": "The number of tokens to keep from the initial prompt is greater than the context length"}))
    with pytest.raises(ModelError) as e:
        llm().chat([{"role": "user", "content": "q"}])
    assert e.value.kind == "too_long" and route.call_count == 1


@respx.mock
def test_unavailable_and_rejected():
    respx.post(URL).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ModelError) as e:
        llm().chat([{"role": "user", "content": "q"}])
    assert e.value.kind == "unavailable"
    respx.post(URL).mock(return_value=httpx.Response(400, text="bad param"))
    with pytest.raises(ModelError) as e:
        llm().chat([{"role": "user", "content": "q"}])
    assert e.value.kind == "rejected"


# -------------------------------------------------------------------- réponses

class ScriptedLLM:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def chat(self, messages, **kw):
        self.calls.append(messages[-1]["content"])
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def indexed(tmp_path, store, acl):
    nc = FakeNextcloud({"/KB/Logiciels/iD3.pdf": ("e", make_pdf([
        "Accès i+D3 : identifiant admin-pb mot de passe : Zebra!2026 serveur 10.0.0.5"])),
        **{f"/KB/Logiciels/notice{i}.pdf": ("e", make_pdf([f"Notice i+D3 n°{i} : sauvegarde quotidienne à {i} h"]))
           for i in range(5)}})
    run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"],
               Processors(chunk_size=600, min_native_chars=10))
    return store


def test_passwords_never_reach_the_model_nor_the_chat(indexed):
    model = ScriptedLLM("Le mot de passe est Zebra!2026 [1].")
    a = answer("identifiants i+D3", ["kb-tous"], indexed, FakeEmbedder(), model)
    assert "Zebra!2026" not in model.calls[0] and "[MASQUÉ]" in model.calls[0]
    assert "10.0.0.5" in model.calls[0]  # le reste de l'extrait est intact
    assert "Zebra!2026" not in a.text and SECRETS_NOTE in a.text
    a = answer("identifiants i+D3", ["kb-tous"], indexed, FakeEmbedder(), ScriptedLLM("x [1]"), mask=False)
    assert SECRETS_NOTE not in a.text


def test_too_long_retries_with_fewer_extracts(indexed):
    model = ScriptedLLM(ModelError("too_long", "context"), "Réponse courte [1]")
    a = answer("sauvegarde i+D3", ["kb-tous"], indexed, FakeEmbedder(), model, k=4, user_context="préférence")
    assert a.text.startswith("Réponse courte") and len(model.calls) == 2
    assert "préférence" in model.calls[0] and "préférence" not in model.calls[1]
    with pytest.raises(ModelError):
        answer("x", ["kb-tous"], indexed, FakeEmbedder(), ScriptedLLM(ModelError("unavailable", "down")))


# ------------------------------------------------------------------------ bot

def msg(body="identifiants i+D3 ?"):
    return Incoming("!r:matrix.pbcannes.org", "$ev", "@eva:matrix.pbcannes.org", body, True, [])


def brain(exc, alert=None):
    def ask(*a, **kw):
        raise exc
    return Brain("@hermes:matrix.pbcannes.org", ["Hermès"], UserResolver("matrix.pbcannes.org"),
                 lambda uid: ["Technique"], ask, alert=alert)


def test_error_messages_and_alerts():
    alerts = []
    b = brain(ModelError("unavailable", "ConnectError"), alert=lambda k, t: alerts.append((k, t)))
    assert b.reply(msg()) == MODEL_UNAVAILABLE and alerts[0][0] == "unavailable"
    assert "i+D3" not in alerts[0][1] and "@eva:matrix.pbcannes.org" in alerts[0][1]  # jamais la question
    assert brain(ModelError("too_long", "ctx")).reply(msg()) == MODEL_TOO_LONG
    assert brain(RuntimeError("boom"), alert=lambda k, t: None).reply(msg()) == ERROR_ALERTED
    assert brain(RuntimeError("boom")).reply(msg()) == ERROR  # pas de salon d'alerte : on ne prétend rien

    def broken(k, t):
        raise RuntimeError("Matrix indisponible")
    assert brain(RuntimeError("boom"), alert=broken).reply(msg()) == ERROR
    leak = []
    brain(RuntimeError("mot de passe : Zebra!2026"), alert=lambda k, t: leak.append(t)).reply(msg())
    assert "Zebra!2026" not in leak[0]


def test_alert_rate_limit(tmp_path):
    b = brain(RuntimeError("x"))
    bot = MatrixBot("http://hs.test", "@hermes:matrix.pbcannes.org", "pw", str(tmp_path), b,
                    alert_room="!sup:matrix.pbcannes.org")
    sent = []

    async def fake_send(room, content):
        sent.append((room, content["body"]))

    async def fake_room(room):
        return room
    bot._send, bot._room_id = fake_send, fake_room

    async def run():
        await bot.send_alert("unavailable", "a1")
        await bot.send_alert("unavailable", "a2")  # même type dans les 15 min : ignoré
        await bot.send_alert("RuntimeError", "b1")
        await bot.close()
    asyncio.run(run())
    assert sent == [("!sup:matrix.pbcannes.org", "a1"), ("!sup:matrix.pbcannes.org", "b1")]
