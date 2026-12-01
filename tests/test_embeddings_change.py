import json

import httpx
import respx

from pbkb.answer import query_vector
from pbkb.ingest import Processors, State, check_embedding_model, run_ingest
from pbkb.models import OpenAICompat

from conftest import FakeEmbedder, FakeNextcloud, make_pdf


class Emb(FakeEmbedder):
    def __init__(self, model, dim=128):
        self.model, self.dim = model, dim


def ingest(nc, store, acl, tmp_path, emb):
    return run_ingest(nc, store, emb, acl, State(tmp_path / "state.json"), ["/KB"],
                      Processors(chunk_size=600, min_native_chars=10))


def test_model_change_rebuilds_everything(tmp_path, store, acl):
    nc = FakeNextcloud({f"/KB/doc{i}.pdf": ("e", make_pdf([f"Document numéro {i} sur les hottes"])) for i in range(3)})
    r = ingest(nc, store, acl, tmp_path, Emb("nomic"))
    assert r.indexed == 3 and not r.rebuilt
    assert ingest(nc, store, acl, tmp_path, Emb("nomic")).unchanged == 3  # même modèle : rien à refaire

    r = ingest(nc, store, acl, tmp_path, Emb("qwen3-embedding", dim=64))
    assert "nomic → qwen3-embedding" in r.rebuilt and r.indexed == 3 and "index reconstruit" in r.summary()
    assert store.dim() == 64
    assert json.loads((tmp_path / "index_meta.json").read_text()) == {"embed_model": "qwen3-embedding"}


def test_dimension_change_detected_without_meta(tmp_path, store, acl):
    nc = FakeNextcloud({"/KB/a.pdf": ("e", make_pdf(["Texte assez long pour être indexé"]))})
    ingest(nc, store, acl, tmp_path, Emb("m"))
    (tmp_path / "index_meta.json").unlink()  # installation antérieure, sans fichier de suivi
    state = State(tmp_path / "state.json")
    assert check_embedding_model(store, Emb("m", dim=32), state).startswith("taille des vecteurs changée (128 → 32)")
    assert state.files == {} and not store.exists()


@respx.mock
def test_query_prefix_only_on_questions():
    route = respx.post("http://emb.test/v1/embeddings").mock(side_effect=lambda req: httpx.Response(
        200, json={"data": [{"index": i, "embedding": [1.0, 0.0]} for i, _ in enumerate(json.loads(req.content)["input"])]}))
    emb = OpenAICompat("http://emb.test/v1", "k", "qwen3", query_prefix="Instruct: cherche\nQuery: ")
    query_vector(emb, "hauteur sous plafond")
    emb.embed(["passage de document"])
    sent = [json.loads(c.request.content)["input"] for c in route.calls]
    assert sent == [["Instruct: cherche\nQuery: hauteur sous plafond"], ["passage de document"]]
