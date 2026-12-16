"""Assemblage des composants à partir de la configuration."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property

from qdrant_client import QdrantClient

from .acl import Acl
from .answer import Answer, ClaudeOptions, answer
from .facts import FactStore
from .reliability import FactEngine
from .config import Settings, get_settings
from .models import OpenAICompat, tls_verify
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
        client = QdrantClient(location=":memory:") if url == ":memory:" else QdrantClient(url=url, timeout=self.s.qdrant_timeout)
        return Store(client, self.s.qdrant_collection)

    @cached_property
    def _verify(self):
        return tls_verify(self.s.models_ca_file)

    @property
    def _image_limits(self) -> dict:
        return {"max_image_pixels": self.s.vlm_max_image_pixels, "max_image_tiles": self.s.vlm_max_image_tiles}

    @cached_property
    def embedder(self) -> OpenAICompat:
        return OpenAICompat(self.s.embed_base_url, self.s.embed_api_key, self.s.embed_model,
                            query_prefix=self.s.embed_query_prefix.replace("\\n", "\n"), verify=self._verify,
                            timeout=self.s.embed_timeout, embed_batch=self.s.embed_batch)

    @cached_property
    def llm(self) -> OpenAICompat:
        return OpenAICompat(self.s.llm_base_url, self.s.llm_api_key, self.s.llm_model, timeout=self.s.llm_timeout,
                            max_tokens=self.s.llm_max_tokens, no_think=self.s.llm_no_think,
                            extra=self.s.llm_extra, verify=self._verify)

    @cached_property
    def vlm(self) -> OpenAICompat | None:
        if not self.s.vlm_model:
            return None
        return OpenAICompat(self.s.vlm_base_url, self.s.vlm_api_key, self.s.vlm_model, timeout=300,
                            max_tokens=self.s.vlm_max_tokens, extra=self.s.vlm_extra, verify=self._verify,
                            **self._image_limits)

    @cached_property
    def video_vlm(self) -> OpenAICompat | None:
        """Vision des images de vidéos : modèle dédié s'il est renseigné, sinon le modèle de vision général."""
        if not self.s.video_vlm_model:
            return self.vlm
        return OpenAICompat(self.s.video_vlm_base_url or self.s.vlm_base_url,
                            self.s.video_vlm_api_key or self.s.vlm_api_key, self.s.video_vlm_model, timeout=300,
                            max_tokens=self.s.video_vlm_max_tokens, extra=self.s.vlm_extra, verify=self._verify,
                            **self._image_limits)

    def video_vision_enabled(self) -> bool:
        return self.video_vlm is not None and (bool(self.s.video_vlm_model) or self.s.vlm_for("videos"))

    @cached_property
    def asr(self) -> OpenAICompat | None:
        if not self.s.asr_model:
            return None
        return OpenAICompat(self.s.asr_base_url, self.s.asr_api_key, self.s.asr_model, timeout=900,
                            verify=self._verify)

    @cached_property
    def facts(self) -> FactStore | None:
        return FactStore(self.s.facts_db) if self.s.facts_enabled else None

    @cached_property
    def reasoner(self) -> OpenAICompat:
        if not self.s.reason_model:
            return self.llm
        return OpenAICompat(self.s.reason_base_url or self.s.llm_base_url, self.s.reason_api_key,
                            self.s.reason_model, timeout=900, verify=self._verify)

    @cached_property
    def vlm2(self) -> OpenAICompat | None:
        if not self.s.vlm2_model:
            return None
        return OpenAICompat(self.s.vlm2_base_url or self.s.vlm_base_url, self.s.vlm2_api_key, self.s.vlm2_model,
                            timeout=300, verify=self._verify, **self._image_limits)

    def fact_engine(self) -> FactEngine | None:
        if self.facts is None:
            return None
        return FactEngine(
            self.facts, lambda msgs: self.reasoner.chat(msgs, temperature=0.0, max_tokens=3000),
            self.vlm.describe_image if self.vlm else None, self.vlm2.describe_image if self.vlm2 else None,
            self.s.vote_zoom, self.s.vote_max_image_pages, self.s.vote_reread_max_tries,
            self.s.vote_reread_max_values, max(1, self.s.facts_workers))

    @cached_property
    def claude(self) -> ClaudeOptions | None:
        if not self.s.claude_enabled:
            return None
        from .claude import ClaudeClient

        return ClaudeOptions(ClaudeClient(self.s.claude_model, self.s.claude_effort),
                             self.s._list(self.s.claude_excluded_paths), self.s._list(self.s.claude_excluded_groups))

    def acl(self) -> Acl:  # relu à chaque appel : une modification de acl.yaml s'applique sans redémarrage
        return Acl.load(self.s.acl_file)

    def groups_for_user(self, uid: str) -> list[str]:
        return self.acl().effective(self.nc.user_groups(uid))

    def ask(self, question: str, groups: list[str], uid: str | None = None, notify=None,
            user_context: str = "", pistes: bool = False) -> Answer:
        from .overview import is_overview, overview_answer

        if groups and is_overview(question):  # « résume la base / le dossier X » : catalogue, pas extraits
            hint = ""
            try:
                st = json.loads(open("data/ingest_status.json", encoding="utf-8").read())
                if st.get("running"):
                    hint = (f"Indexation en cours ({st.get('done', 0)} / {st.get('total', 0)} fichiers examinés) : "
                            "l'aperçu s'enrichira au fil de l'indexation.")
            except (OSError, ValueError):
                pass
            return Answer(overview_answer(question, groups, "data", self.s.roots, self.llm.chat, hint), [],
                          engine="local")
        return answer(question, groups, self.store, self.embedder, self.llm, self.s.top_k,
                      facts=self.facts, claude=self.claude, uid=uid, notify=notify, user_context=user_context,
                      keywords=self.s.keyword_search, synonyms_file=self.s.synonyms_file,
                      reformulations=self.s.reformulations, multi_k=self.s.multi_top_k,
                      pistes=max(1, self.s.pistes_max) if pistes else 0)

    def index_status(self, groups: list[str]) -> str:
        """Réponse à « état de l'index » (documents visibles par ces groupes, progression)."""
        from .index_status import describe

        return describe(groups, "data")

    @cached_property
    def memory(self):
        """Mémoire par utilisateur (None si désactivée)."""
        if not self.s.memory_enabled:
            return None
        from .memory import MemoryService
        from .memory_index import RecallIndex

        index = None
        if self.s.memory_collection:
            index = RecallIndex(self.store.c, self.s.memory_collection, self.embedder.embed,
                                self.embedder.embed_query)
        return MemoryService(self.nc, self.s.memory_dir, chat=lambda m: self.llm.chat(m, max_tokens=800),
                             ttl_minutes=self.s.memory_ttl_minutes, groups=self.s._list(self.s.memory_groups),
                             editable=self.s.memory_editable, index=index, auto=self.s.memory_auto,
                             recall_k=self.s.memory_recall_k)


_services: Services | None = None


def get_services() -> Services:
    global _services
    if _services is None:
        _services = Services(get_settings())
    return _services
