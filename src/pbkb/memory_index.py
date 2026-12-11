"""Index de rappel des souvenirs : une collection Qdrant à part, filtrée par personne.

La note Markdown de la personne (Nextcloud) reste la seule source : cet index n'en est qu'une copie
vectorielle, resynchronisée à chaque lecture (ajouts, retraits, note modifiée à la main). Chaque point
porte l'identifiant Nextcloud de la personne (`uid`) ; la recherche est filtrée sur cet identifiant
côté Qdrant, puis vérifiée une seconde fois à la lecture. Une personne ne peut donc jamais recevoir le
souvenir d'une autre.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid

from qdrant_client import QdrantClient
from qdrant_client import models as qm

log = logging.getLogger("pbkb.memory")

NS = uuid.UUID("0c3b8f2e-6a41-4f0e-9a8e-6d656d6f6972")


def point_id(uid: str, text: str) -> str:
    return str(uuid.uuid5(NS, f"{uid}\n{text}"))


class RecallIndex:
    def __init__(self, client: QdrantClient, collection: str, embed, embed_query=None):
        """`embed(textes) -> vecteurs` (passages) ; `embed_query(texte) -> vecteur` (question)."""
        self.c, self.col = client, collection
        self.embed = embed
        self.embed_query = embed_query or (lambda t: embed([t])[0])
        self._synced: dict[str, str] = {}  # uid → empreinte de la liste déjà indexée
        self._lock = threading.Lock()

    def _ensure(self, dim: int) -> None:
        if self.c.collection_exists(self.col):
            return
        self.c.create_collection(self.col, vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE))
        self.c.create_payload_index(self.col, "uid", qm.PayloadSchemaType.KEYWORD)

    @staticmethod
    def _user(uid: str) -> qm.Filter:
        return qm.Filter(must=[qm.FieldCondition(key="uid", match=qm.MatchValue(value=uid))])

    def _ids(self, uid: str) -> set[str]:
        if not self.c.collection_exists(self.col):
            return set()
        ids, offset = set(), None
        while True:
            pts, offset = self.c.scroll(self.col, scroll_filter=self._user(uid), limit=512, offset=offset,
                                        with_payload=False, with_vectors=False)
            ids.update(str(p.id) for p in pts)
            if offset is None:
                return ids

    def sync(self, uid: str, texts: list[str]) -> None:
        """Aligne l'index de cette personne sur sa note (n'embarque que les nouveaux souvenirs)."""
        digest = hashlib.sha256("\n".join(sorted(texts)).encode()).hexdigest()
        if self._synced.get(uid) == digest:
            return
        with self._lock:
            wanted = {point_id(uid, t): t for t in texts}
            have = self._ids(uid)
            gone = [i for i in have if i not in wanted]
            if gone:
                self.c.delete(self.col, points_selector=qm.PointIdsList(points=gone))
            new = [(i, t) for i, t in wanted.items() if i not in have]
            if new:
                vectors = self.embed([t for _, t in new])
                self._ensure(len(vectors[0]))
                self.c.upsert(self.col, points=[qm.PointStruct(id=i, vector=v, payload={"uid": uid, "text": t})
                                                for (i, t), v in zip(new, vectors, strict=True)])
            self._synced[uid] = digest

    def _query(self, uid: str, vector: list[float], k: int) -> dict[str, float]:
        if not self.c.collection_exists(self.col):
            return {}
        res = self.c.query_points(self.col, query=vector, limit=k, with_payload=True,
                                  query_filter=self._user(uid)).points
        # seconde vérification : jamais le souvenir d'une autre personne, même si le filtre était mal posé
        return {p.payload["text"]: float(p.score) for p in res if p.payload.get("uid") == uid}

    def search(self, uid: str, query: str, k: int) -> dict[str, float]:
        """Souvenirs de cette personne proches de la question : texte → similarité."""
        if not self.c.collection_exists(self.col):
            return {}
        return self._query(uid, self.embed_query(query), k)

    def similar(self, uid: str, text: str) -> tuple[str, float] | None:
        """Souvenir existant le plus proche d'un nouveau souvenir (pour éviter les doublons)."""
        if not self.c.collection_exists(self.col):
            return None
        return next(iter(self._query(uid, self.embed([text])[0], 1).items()), None)

    def delete_user(self, uid: str) -> None:
        with self._lock:
            if self.c.collection_exists(self.col):
                self.c.delete(self.col, points_selector=qm.FilterSelector(filter=self._user(uid)))
            self._synced.pop(uid, None)
