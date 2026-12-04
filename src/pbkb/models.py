"""Clients minimalistes pour les endpoints compatibles OpenAI (vLLM, llama.cpp, Ollama…)."""

from __future__ import annotations

import base64
import logging
import re
import ssl
import time

import httpx

log = logging.getLogger("pbkb.models")

THINK = re.compile(r"<think>.*?(</think>|$)", re.S)  # bloc de réflexion, fermé ou tronqué


CONTEXT_HINTS = ("context", "too long", "too many tokens", "n_ctx", "exceeds", "longueur")
RETRY_STATUS = {400, 408, 409, 425, 429, 500, 502, 503, 504}


class ModelError(RuntimeError):
    """Échec d'appel au modèle. kind : « unavailable » (serveur injoignable ou en erreur),
    « too_long » (requête trop longue pour le contexte chargé), « rejected » (requête refusée)."""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}"[:400])
        self.kind, self.detail = kind, detail


def strip_thinking(text: str) -> str:
    return THINK.sub("", text or "").strip()


def tls_verify(ca_file: str = "") -> bool | ssl.SSLContext:
    """Vérification HTTPS des serveurs de modèles : autorités habituelles, plus le certificat
    `ca_file` s'il est donné (ex. ia-station.crt, certificat auto-signé de la station IA)."""
    if not ca_file:
        return True
    import certifi

    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.load_verify_locations(cafile=ca_file)
    return ctx


class OpenAICompat:
    """Client compatible OpenAI. Gère les modèles « qui réfléchissent » (Qwen3, DeepSeek-R1…) :
    la réflexion est retirée de la réponse, et si elle a épuisé le budget de jetons sans
    laisser de réponse, l'appel est refait une fois avec un budget doublé (et « /no_think »,
    que certains modèles Qwen3 comprennent). `extra` ajoute des paramètres propres au serveur,
    par exemple {"reasoning_effort": "low"} pour limiter la réflexion."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120,
                 client: httpx.Client | None = None, max_tokens: int = 1500, no_think: bool = False,
                 extra: dict | None = None, retry_wait: float = 3.0, query_prefix: str = "",
                 verify: bool | ssl.SSLContext = True):
        self.base = base_url.rstrip("/")
        self.model = model
        self.http = client or httpx.Client(timeout=timeout, verify=verify)
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.max_tokens = max_tokens
        self.no_think = no_think
        self.extra = dict(extra or {})  # paramètres propres au serveur (ex. {"reasoning_effort": "low"})
        self.retry_wait = retry_wait
        self.query_prefix = query_prefix  # consigne ajoutée aux seules questions (ex. Qwen3-Embedding)
        self.usage = {"input": 0, "output": 0, "calls": 0}  # jetons cumulés (si le serveur les renvoie)

    @staticmethod
    def _without_thinking(messages: list[dict]) -> list[dict]:
        out = [dict(m) for m in messages]
        for m in reversed(out):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                if "/no_think" not in m["content"]:
                    m["content"] = m["content"].rstrip() + "\n/no_think"
                break
        return out

    def _complete(self, messages: list[dict], temperature: float, max_tokens: int) -> tuple[str, str]:
        """Un appel, avec un seul nouvel essai après une erreur passagère (serveur injoignable,
        modèle en cours de chargement, surcharge). Une requête trop longue n'est pas réessayée."""
        body = {**self.extra, "model": self.model, "messages": messages,
                "temperature": temperature, "max_tokens": max_tokens}
        for attempt in (1, 2):
            try:
                r = self.http.post(f"{self.base}/chat/completions", headers=self.headers, json=body)
            except httpx.TransportError as e:
                err = ModelError("unavailable", f"{type(e).__name__} {e}")
            else:
                if r.status_code < 400:
                    break
                detail = r.text[:300]
                if r.status_code in (400, 413, 422) and any(h in detail.lower() for h in CONTEXT_HINTS):
                    raise ModelError("too_long", detail)
                kind = "rejected" if r.status_code < 500 and r.status_code != 429 else "unavailable"
                err = ModelError(kind, f"HTTP {r.status_code} {detail}")
                if r.status_code not in RETRY_STATUS:
                    raise err
            if attempt == 1:
                log.warning("%s : %s ; nouvel essai dans %.0f s", self.model, err, self.retry_wait)
                time.sleep(self.retry_wait)
        else:
            raise err
        data = r.json()
        u = data.get("usage") or {}
        self.usage["input"] += int(u.get("prompt_tokens") or 0)
        self.usage["output"] += int(u.get("completion_tokens") or 0)
        self.usage["calls"] += 1
        choice = data["choices"][0]
        return strip_thinking((choice.get("message") or {}).get("content") or ""), choice.get("finish_reason") or ""

    def chat(self, messages: list[dict], temperature: float = 0.1, max_tokens: int | None = None) -> str:
        budget = max_tokens or self.max_tokens
        msgs = self._without_thinking(messages) if self.no_think else messages
        text, reason = self._complete(msgs, temperature, budget)
        if not text and reason == "length":
            log.warning("%s : réflexion trop longue, aucune réponse avec %d jetons ; nouvel essai sans réflexion",
                        self.model, budget)
            text, reason = self._complete(self._without_thinking(messages), temperature, budget * 2)
        if not text:
            log.warning("%s : réponse vide (finish_reason=%s)", self.model, reason or "?")
        return text

    def embed_query(self, text: str) -> list[float]:
        """Vecteur d'une question. Certains modèles (Qwen3-Embedding, E5…) attendent une consigne
        devant les questions, mais pas devant les documents."""
        return self.embed([self.query_prefix + text])[0]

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
            max_tokens=min(2000, self.max_tokens) if self.max_tokens else 2000,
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
