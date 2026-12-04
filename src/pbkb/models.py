"""Clients minimalistes pour les endpoints compatibles OpenAI (vLLM, llama.cpp, Ollama…)."""

from __future__ import annotations

import base64
import io
import logging
import math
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


def image_tiles(png: bytes, max_pixels: int, max_tiles: int = 4, overlap: int = 48) -> list[bytes]:
    """Découpe une grande page (plan A0, A1…) en tuiles d'au plus `max_pixels` chacune, après
    l'avoir réduite si elle dépasse `max_tiles` tuiles. Sans limite (0) ou si la page est petite,
    l'image est rendue telle quelle. Évite les refus « 413 » (requête trop lourde) et « 400 »
    (trop de jetons d'image) des serveurs de vision."""
    if max_pixels <= 0:
        return [png]
    from PIL import Image

    max_pixels = max(max_pixels, 250_000)
    Image.MAX_IMAGE_PIXELS = None  # plans scannés très grands : pas d'alerte « bombe de décompression »
    im = Image.open(io.BytesIO(png))
    w, h = im.size
    if w * h <= max_pixels:
        return [png]
    max_tiles = max(1, max_tiles)
    while True:
        n = math.ceil(w * h / max_pixels)
        cols = max(1, round(math.sqrt(n * w / h)))
        rows = max(1, math.ceil(n / cols))
        while math.ceil(w / cols + overlap) * math.ceil(h / rows + overlap) > max_pixels:
            if w / cols >= h / rows:
                cols += 1
            else:
                rows += 1
        if rows * cols <= max_tiles:
            break
        f = math.sqrt(max_tiles / (rows * cols)) * 0.97
        w, h = max(1, int(w * f)), max(1, int(h * f))
        im = im.resize((w, h), Image.LANCZOS)
    if (w, h) != im.size:
        im = im.resize((w, h), Image.LANCZOS)
    if rows * cols == 1:
        boxes = [(0, 0, w, h)]
    else:
        tw, th = math.ceil(w / cols), math.ceil(h / rows)
        boxes = [(max(0, c * tw - overlap), max(0, r * th - overlap), min(w, (c + 1) * tw + overlap),
                  min(h, (r + 1) * th + overlap)) for r in range(rows) for c in range(cols)]
    out = []
    for box in boxes:
        buf = io.BytesIO()
        im.crop(box).save(buf, format="PNG", optimize=True)
        out.append(buf.getvalue())
    return out


class OpenAICompat:
    """Client compatible OpenAI. Gère les modèles « qui réfléchissent » (Qwen3, DeepSeek-R1…) :
    la réflexion est retirée de la réponse, et si elle a épuisé le budget de jetons sans
    laisser de réponse, l'appel est refait une fois avec un budget doublé (et « /no_think »,
    que certains modèles Qwen3 comprennent). `extra` ajoute des paramètres propres au serveur,
    par exemple {"reasoning_effort": "low"} pour limiter la réflexion."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120,
                 client: httpx.Client | None = None, max_tokens: int = 1500, no_think: bool = False,
                 extra: dict | None = None, retry_wait: float = 3.0, query_prefix: str = "",
                 verify: bool | ssl.SSLContext = True, max_image_pixels: int = 0, max_image_tiles: int = 4,
                 embed_batch: int = 32):
        self.base = base_url.rstrip("/")
        self.model = model
        self.http = client or httpx.Client(timeout=timeout, verify=verify)
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.max_tokens = max_tokens
        self.no_think = no_think
        self.extra = dict(extra or {})  # paramètres propres au serveur (ex. {"reasoning_effort": "low"})
        self.retry_wait = retry_wait
        self.query_prefix = query_prefix  # consigne ajoutée aux seules questions (ex. Qwen3-Embedding)
        self.max_image_pixels = max_image_pixels  # 0 = images envoyées telles quelles
        self.max_image_tiles = max_image_tiles
        self.embed_batch = embed_batch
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

    def embed(self, texts: list[str], batch: int | None = None) -> list[list[float]]:
        batch = batch or self.embed_batch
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
        png = image_tiles(png, self.max_image_pixels, max_tiles=1)[0]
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
        """Texte d'une page ; une grande page est lue en plusieurs tuiles, textes mis bout à bout."""
        tiles = image_tiles(png, self.max_image_pixels, self.max_image_tiles)
        return "\n\n".join(t for t in (self._ocr_one(tile).strip() for tile in tiles) if t)

    def _ocr_one(self, png: bytes) -> str:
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
