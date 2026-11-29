"""Assemblage des composants à partir de la configuration."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property

from qdrant_client import QdrantClient

from .acl import Acl
from .answer import Answer, answer
from .config import Settings, get_settings
from .models import OpenAICompat
from .nextcloud import NextcloudClient
from .store import Store


@dataclass
class Services:
    s: Settings

    @cached_property
    def nc(self) -> NextcloudClient:
        return NextcloudClient(self.s)

    @cached_property
    def store(self) -> Store:
        url = self.s.qdrant_url
        client = QdrantClient(location=":memory:") if url == ":memory:" else QdrantClient(url=url)
        return Store(client, self.s.qdrant_collection)

    @cached_property
    def embedder(self) -> OpenAICompat:
        return OpenAICompat(self.s.embed_base_url, self.s.embed_api_key, self.s.embed_model)

    @cached_property
    def llm(self) -> OpenAICompat:
        return OpenAICompat(self.s.llm_base_url, self.s.llm_api_key, self.s.llm_model)

    @cached_property
    def vlm(self) -> OpenAICompat | None:
        if not self.s.vlm_model:
            return None
        return OpenAICompat(self.s.vlm_base_url, self.s.vlm_api_key, self.s.vlm_model, timeout=300)

    @cached_property
    def asr(self) -> OpenAICompat | None:
        if not self.s.asr_model:
            return None
        return OpenAICompat(self.s.asr_base_url, self.s.asr_api_key, self.s.asr_model, timeout=900)

    def acl(self) -> Acl:  # relu à chaque appel : une modification de acl.yaml s'applique sans redémarrage
        return Acl.load(self.s.acl_file)

    def groups_for_user(self, uid: str) -> list[str]:
        return self.acl().effective(self.nc.user_groups(uid))

    def ask(self, question: str, groups: list[str]) -> Answer:
        return answer(question, groups, self.store, self.embedder, self.llm, self.s.top_k)


_services: Services | None = None


def get_services() -> Services:
    global _services
    if _services is None:
        _services = Services(get_settings())
    return _services
