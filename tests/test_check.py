"""Contrôles de `pbkb check` : modèle de réponse, Qdrant, transcription."""

import httpx
import pytest

from pbkb import cli
from pbkb.models import OpenAICompat


def _llm(answers):
    calls = []

    def handler(req):
        import json

        calls.append(json.loads(req.content)["max_tokens"])
        content, reason = answers.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": reason}]})

    return OpenAICompat("http://x/v1", "k", "qwen", client=httpx.Client(transport=httpx.MockTransport(handler)),
                        max_tokens=4096), calls


def test_llm_probe_utilise_le_budget_reel():
    llm, calls = _llm([("<think>bref</think>OK", "stop")])
    assert "« OK »" in cli.llm_probe(llm) and calls == [4096]


def test_llm_probe_signale_une_reponse_vide():
    llm, _ = _llm([("", "length"), ("", "length")])
    with pytest.raises(RuntimeError, match="réponse vide"):
        cli.llm_probe(llm)


def test_qdrant_probe_compatibilite(monkeypatch):
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: httpx.Response(200, json={"version": "1.15.4"}))
    assert "serveur 1.15.4" in cli.qdrant_probe("http://qdrant:6333", "1.15.1", True)
    assert "1.16.0" in cli.qdrant_probe("http://qdrant:6333", "1.16.0", True)
    with pytest.raises(RuntimeError, match="incompatibles"):
        cli.qdrant_probe("http://qdrant:6333", "1.20.0", True)
    assert cli.qdrant_probe(":memory:", "1.20.0", False).startswith("en mémoire")


def _asr(status, body):
    return OpenAICompat("http://asr:8000/v1", "none", "deepdml/faster-whisper-large-v3-turbo-ct2",
                        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body))))


def test_asr_probe():
    ok = {"data": [{"id": "deepdml/faster-whisper-large-v3-turbo-ct2"}]}
    assert cli.asr_probe(_asr(200, ok)) == "deepdml/faster-whisper-large-v3-turbo-ct2"
    with pytest.raises(RuntimeError, match="absent"):
        cli.asr_probe(_asr(200, {"data": [{"id": "autre"}]}))
    assert "non vérifié" in cli.asr_probe(_asr(404, {}))
