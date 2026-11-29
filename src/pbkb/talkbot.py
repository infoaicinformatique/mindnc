"""Bot Nextcloud Talk « Hermès » (API bots-v1).

Nextcloud envoie chaque message du salon en webhook signé ; on vérifie la signature,
on identifie l'auteur (actor.id = users/<uid>), on récupère ses groupes LDAP via Nextcloud,
et on répond avec les seuls documents qu'il a le droit de voir.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass

import httpx

log = logging.getLogger("pbkb.talk")

MAX_TALK_CHARS = 32000


def sign(secret: str, random: str, payload: str | bytes) -> str:
    body = payload.encode() if isinstance(payload, str) else payload
    return hmac.new(secret.encode(), random.encode() + body, hashlib.sha256).hexdigest()


def verify(secret: str, random: str | None, signature: str | None, body: bytes) -> bool:
    if not secret or not random or not signature:
        return False
    return hmac.compare_digest(sign(secret, random, body), signature.lower())


@dataclass
class TalkMessage:
    uid: str | None  # None si invité, bot ou fédéré
    actor_id: str
    actor_name: str
    message_id: int
    token: str
    text: str


def parse(payload: dict) -> TalkMessage | None:
    """Renvoie le message s'il s'agit d'un nouveau message texte, sinon None."""
    if payload.get("type") != "Create":
        return None
    obj, actor, target = payload.get("object", {}), payload.get("actor", {}), payload.get("target", {})
    if obj.get("name") != "message" or actor.get("type") == "Application":
        return None
    try:
        content = json.loads(obj.get("content") or "{}")
    except json.JSONDecodeError:
        return None
    text = content.get("message", "")
    # retire les mentions {mention-xxx} (ex. @Hermès)
    for key, param in (content.get("parameters") or {}).items():
        if key.startswith("mention"):
            text = text.replace("{" + key + "}", "" if param.get("type") == "app" else param.get("name", ""))
    actor_id = actor.get("id", "")
    uid = actor_id[len("users/"):] if actor_id.startswith("users/") else None
    try:
        mid = int(obj.get("id"))
    except (TypeError, ValueError):
        mid = 0
    return TalkMessage(uid=uid, actor_id=actor_id, actor_name=actor.get("name", ""),
                       message_id=mid, token=target.get("id", ""), text=text.strip())


class TalkClient:
    def __init__(self, base_url: str, secret: str, verify_tls: bool = True,
                 client: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.secret = secret
        self.http = client or httpx.Client(verify=verify_tls, timeout=30)

    def _headers(self, signed: str) -> dict:
        rnd = secrets.token_hex(32)
        return {
            "X-Nextcloud-Talk-Bot-Random": rnd,
            "X-Nextcloud-Talk-Bot-Signature": sign(self.secret, rnd, signed),
            "OCS-APIRequest": "true",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def send(self, token: str, message: str, reply_to: int | None = None) -> None:
        if len(message) > MAX_TALK_CHARS:
            message = message[: MAX_TALK_CHARS - 20] + "\n…(tronqué)"
        body = {"message": message}
        if reply_to:
            body["replyTo"] = reply_to
        r = self.http.post(f"{self.base}/ocs/v2.php/apps/spreed/api/v1/bot/{token}/message",
                           headers=self._headers(message), json=body)
        if r.status_code >= 300:
            log.error("Talk send %s: %s", r.status_code, r.text[:300])
        r.raise_for_status()

    def react(self, token: str, message_id: int, emoji: str) -> None:
        r = self.http.post(f"{self.base}/ocs/v2.php/apps/spreed/api/v1/bot/{token}/reaction/{message_id}",
                           headers=self._headers(emoji), json={"reaction": emoji})
        if r.status_code >= 300:
            log.warning("Talk reaction %s: %s", r.status_code, r.text[:200])
