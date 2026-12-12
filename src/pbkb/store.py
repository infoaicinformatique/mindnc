"""Index vectoriel Qdrant. Chaque morceau porte la liste des groupes autorisés :
la recherche est filtrée côté base, un utilisateur ne peut donc jamais recevoir
un extrait qu'il n'a pas le droit de lire."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from qdrant_client import QdrantClient
from qdrant_client import models as qm

NS = uuid.UUID("5b1e3f0a-8c1d-4a57-9d55-70616c6d6263")


@dataclass
class Hit:
    score: float
    text: str
    path: str
    name: str
    page: int
    link: str
    method: str
    loc: str = ""
    file_id: str = ""
    kind: str = ""
    groups: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.loc or f"p. {self.page}"


class Store:
    def __init__(self, client: QdrantClient, collection: str):
        self.c = client
        self.col = collection

    def ensure(self, dim: int) -> None:
        if self.c.collection_exists(self.col):
            return
        self.c.create_collection(
            self.col, vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE)
        )
        for f in ("file_id", "groups", "kind"):
            self.c.create_payload_index(self.col, f, qm.PayloadSchemaType.KEYWORD)

    def exists(self) -> bool:
        return self.c.collection_exists(self.col)

    def dim(self) -> int | None:
        """Taille des vecteurs de l'index existant (None s'il n'existe pas)."""
        if not self.exists():
            return None
        vectors = self.c.get_collection(self.col).config.params.vectors
        return getattr(vectors, "size", None)

    def drop(self) -> None:
        if self.exists():
            self.c.delete_collection(self.col)

    def file_ids_with_method(self, method: str) -> set[str]:
        """Fichiers dont au moins un morceau a été obtenu par cette méthode (ex. « ocr »)."""
        if not self.exists():
            return set()
        flt = qm.Filter(must=[qm.FieldCondition(key="method", match=qm.MatchValue(value=method))])
        ids: set[str] = set()
        offset = None
        while True:
            points, offset = self.c.scroll(self.col, scroll_filter=flt, limit=512, offset=offset,
                                           with_payload=["file_id"], with_vectors=False)
            ids.update(str(pt.payload.get("file_id", "")) for pt in points)
            if offset is None:
                break
        ids.discard("")
        return ids

    def _file_filter(self, file_id: str) -> qm.Filter:
        return qm.Filter(must=[qm.FieldCondition(key="file_id", match=qm.MatchValue(value=file_id))])

    def delete_file(self, file_id: str) -> None:
        if self.exists():
            self.c.delete(self.col, points_selector=qm.FilterSelector(filter=self._file_filter(file_id)))

    def set_groups(self, file_id: str, groups: list[str]) -> None:
        if self.exists():
            self.c.set_payload(self.col, payload={"groups": groups}, points=self._file_filter(file_id))

    def upsert(self, file_id: str, base_payload: dict, chunks: list[tuple[int, int, str]],
               vectors: list[list[float]], meta: dict[int, tuple[str, str]]) -> None:
        """`meta` : numéro d'unité → (méthode d'extraction, libellé de citation)."""
        points = [
            qm.PointStruct(
                id=str(uuid.uuid5(NS, f"{file_id}:{page}:{idx}")),
                vector=vec,
                payload={**base_payload, "page": page, "chunk": idx, "text": text,
                         "method": meta.get(page, ("native", ""))[0], "loc": meta.get(page, ("", ""))[1]},
            )
            for (page, idx, text), vec in zip(chunks, vectors, strict=True)
        ]
        for i in range(0, len(points), 256):
            self.c.upsert(self.col, points=points[i:i + 256])

    def search(self, vector: list[float], groups: list[str], k: int = 8, kind: str | None = None) -> list[Hit]:
        if not groups or not self.exists():
            return []
        members = getattr(groups, "members", ())
        if any(not m for m in members):  # un membre sans aucun droit : rien n'est lisible par tous
            return []
        must = [qm.FieldCondition(key="groups", match=qm.MatchAny(any=list(g))) for g in [groups, *members]]
        if kind:
            must.append(qm.FieldCondition(key="kind", match=qm.MatchValue(value=kind)))
        res = self.c.query_points(
            self.col,
            query=vector,
            limit=k,
            with_payload=True,
            query_filter=qm.Filter(must=must),
        ).points
        return [
            Hit(score=p.score, text=p.payload["text"], path=p.payload["path"], name=p.payload["name"],
                page=p.payload["page"], link=p.payload.get("link", ""), method=p.payload.get("method", ""),
                loc=p.payload.get("loc", ""), file_id=p.payload.get("file_id", ""),
                kind=p.payload.get("kind", ""), groups=list(p.payload.get("groups", [])))
            for p in res
        ]
