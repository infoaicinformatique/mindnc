import json

import httpx
import respx

from pbkb.models import OpenAICompat, strip_thinking
from pbkb.overview import catalog, is_overview, overview_answer


def write_state(tmp_path, files):
    (tmp_path / "state.json").write_text(json.dumps(
        {str(i): {"path": p, "groups": g, "kind": k, "etag": "e"} for i, (p, g, k) in enumerate(files)}))


FILES = [
    ("/Infos technique/ASCENSEURS/DOE PMR MEDUSA.pdf", ["Technique"], "pdf"),
    ("/Infos technique/ASCENSEURS/Contrat maintenance Otis.docx", ["Technique"], "office"),
    ("/Infos technique/CUISINE/EXTINCTIONS AUTO HOTTES HALTON.pdf", ["Technique"], "pdf"),
    ("/Infos technique/CUISINE/Plan hotte.dwg", ["Technique"], "cad"),
    ("/Infos technique/SECURITE/Code alarme.pdf", ["Securite"], "pdf"),
]


def test_is_overview():
    assert is_overview("peux tu me faire un résumé de la base de connaissance du repertoire infos technique")
    assert is_overview("Que contient le dossier Cuisine ?")
    assert is_overview("quels documents as-tu sur les ascenseurs ?")
    assert not is_overview("Quelle est l'adresse IP du switch B2 ?")
    assert not is_overview("Résume la procédure d'extinction des hottes")  # question sur un contenu précis


def test_catalog_respects_rights_and_scope(tmp_path):
    write_state(tmp_path, FILES)
    text, n, scope = catalog(["Technique"], tmp_path, ["/Infos technique"])
    assert n == 4 and scope == "" and "Code alarme" not in text and "SECURITE" not in text
    assert "ASCENSEURS (2 documents)" in text and "DOE PMR MEDUSA.pdf" in text and "2 PDF" in text
    text, n, scope = catalog(["Technique"], tmp_path, ["/Infos technique"], "que contient le dossier cuisine")
    assert (n, scope) == (2, "/Infos technique/CUISINE") and "ASCENSEURS" not in text
    assert catalog(["Autre"], tmp_path, ["/Infos technique"]) == ("", 0, "")


def test_overview_answer(tmp_path):
    write_state(tmp_path, FILES)
    seen = []

    def chat(msgs):
        seen.append(msgs)
        return "La base couvre les ascenseurs et la cuisine."
    out = overview_answer("résume la base", ["Technique"], tmp_path, ["/Infos technique"], chat, "Indexation en cours")
    assert out.startswith("La base couvre") and "4 document(s) indexé(s)" in out and "Indexation en cours" in out
    assert "Code alarme" not in seen[0][1]["content"]
    assert "catalogue" in overview_answer("résume la base", ["Technique"], tmp_path, ["/Infos technique"],
                                          lambda m: "").lower()
    assert "aucun document" in overview_answer("résume la base", ["X"], tmp_path, ["/"], lambda m: "x")


def test_strip_thinking():
    assert strip_thinking("<think>long raisonnement</think>\nRéponse") == "Réponse"
    assert strip_thinking("<think>tronqué sans fin") == ""


@respx.mock
def test_chat_retries_without_thinking_when_budget_exhausted():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "<think>je réfléchis…"},
                                                          "finish_reason": "length"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Réponse [1]"}, "finish_reason": "stop"}]})

    respx.post("http://llm.test/v1/chat/completions").mock(side_effect=handler)
    llm = OpenAICompat("http://llm.test/v1", "k", "qwen", max_tokens=1000)
    assert llm.chat([{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]) == "Réponse [1]"
    assert calls[0]["max_tokens"] == 1000 and calls[1]["max_tokens"] == 2000
    assert calls[0]["messages"][1]["content"] == "q" and calls[1]["messages"][1]["content"].endswith("/no_think")
    assert calls[1]["messages"][0]["content"] == "s"  # message système inchangé

    calls.clear()
    llm2 = OpenAICompat("http://llm.test/v1", "k", "qwen", no_think=True)
    respx.post("http://llm.test/v1/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}))
    assert llm2.chat([{"role": "user", "content": "q"}]) == "OK"


@respx.mock
def test_chat_extra_params():
    route = respx.post("http://llm.test/v1/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}))
    llm = OpenAICompat("http://llm.test/v1", "k", "qwen", extra={"reasoning_effort": "low", "model": "ignoré"})
    assert llm.chat([{"role": "user", "content": "q"}]) == "OK"
    body = json.loads(route.calls[0].request.content)
    assert body["reasoning_effort"] == "low" and body["model"] == "qwen"  # extra ne remplace pas l'essentiel
