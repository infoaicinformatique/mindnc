"""Clients minimalistes pour les endpoints compatibles OpenAI (vLLM, llama.cpp, Ollama…)."""

from __future__ import annotations

import base64
import logging

import httpx

log = logging.getLogger(__name__)


class OpenAICompat:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120,
                 client: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.model = model
        self.http = client or httpx.Client(timeout=timeout)
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def chat(self, messages: list[dict], temperature: float = 0.1, max_tokens: int = 1500) -> str:
        r = self.http.post(
            f"{self.base}/chat/completions",
            headers=self.headers,
            json={"model": self.model, "messages": messages,
                  "temperature": temperature, "max_tokens": max_tokens},
        )
        if r.is_error:  # le message du serveur (contexte dépassé, modèle absent…) dans le journal
            log.error("LLM %s : HTTP %s — %s", self.model, r.status_code, r.text[:500])
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"] or ""

    def embed(self, texts: list[str], batch: int = 32) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), batch):
            r = self.http.post(
                f"{self.base}/embeddings",
                headers=self.headers,
                json={"model": self.model, "input": texts[i:i + batch]},
            )
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            out.extend(d["embedding"] for d in data)
        return out

    def transcribe(self, audio: bytes, filename: str, language: str = "fr") -> dict:
        """Transcription (Whisper / Voxtral servis par vLLM). Renvoie {"text", "segments"?}."""
        r = self.http.post(
            f"{self.base}/audio/transcriptions",
            headers=self.headers,
            data={"model": self.model, "language": language, "response_format": "verbose_json",
                  "temperature": "0"},
            files={"file": (filename, audio, "audio/wav")},
        )
        if r.status_code == 400 and "verbose_json" in r.text:  # endpoint sans horodatage
            r = self.http.post(f"{self.base}/audio/transcriptions", headers=self.headers,
                               data={"model": self.model, "language": language, "response_format": "json"},
                               files={"file": (filename, audio, "audio/wav")})
        r.raise_for_status()
        return r.json()

    def describe_image(self, png: bytes, prompt: str) -> str:
        b64 = base64.b64encode(png).decode()
        return self.chat(
            [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": prompt},
            ]}],
            temperature=0.0,
            max_tokens=2000,
        )

    def ocr_image(self, png: bytes) -> str:
        b64 = base64.b64encode(png).decode()
        return self.chat(
            [
                {"role": "system", "content": (
                    "Tu es un moteur OCR. Recopie fidèlement tout le texte visible de l'image, "
                    "y compris cotes, références, adresses IP et légendes. Conserve les tableaux "
                    "en Markdown. N'ajoute rien, n'interprète rien. Si un élément est illisible, "
                    "écris [illisible].")},
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    {"type": "text", "text": "Transcris cette page."},
                ]},
            ],
            temperature=0.0,
            max_tokens=4000,
        )
