import hashlib
import math
import re

import pymupdf
import pytest
from qdrant_client import QdrantClient

from pbkb.acl import Acl
from pbkb.nextcloud import RemoteFile
from pbkb.store import Store


class FakeEmbedder:
    """Sac de mots haché : suffisant pour tester la recherche sans modèle."""
    dim = 128

    def embed(self, texts):
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for w in re.findall(r"\w+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1
            n = math.sqrt(sum(x * x for x in v)) or 1
            out.append([x / n for x in v])
        return out


class FakeLLM:
    def __init__(self):
        self.calls = []

    def chat(self, messages, **kw):
        self.calls.append(messages)
        return "<think>raisonnement</think>La hauteur sous plafond est de 4,20 m [1]."


def make_pdf(pages: list[str]) -> bytes:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


class FakeNextcloud:
    def __init__(self, files: dict[str, tuple[str, bytes]]):
        # path -> (etag, data)
        self.files = files
        self.groups = {}
        self.emails = {}   # e-mail -> uid

    def walk(self, root):
        return [RemoteFile(path=p, file_id=str(abs(hash(p)) % 10**8), etag=e, content_type="application/pdf",
                           size=len(d)) for p, (e, d) in self.files.items() if p.startswith(root)]

    def download(self, path):
        return self.files[path][1]

    def download_to(self, path, dest):
        with open(dest, "wb") as fh:
            fh.write(self.files[path][1])

    def link(self, fid):
        return f"https://cloud.test/f/{fid}"

    def user_groups(self, uid):
        return self.groups.get(uid, [])

    def user_by_email(self, email):
        return self.emails.get(email.strip().lower())


@pytest.fixture
def store():
    return Store(QdrantClient(location=":memory:"), "test")


@pytest.fixture
def acl():
    return Acl(rules=sorted([("/KB", ["kb-tous"]), ("/KB/Sécurité", ["kb-securite"])],
                            key=lambda r: len(r[0]), reverse=True),
               default=[], admin_groups=["admin"])
