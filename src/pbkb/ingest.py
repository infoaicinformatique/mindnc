"""Indexation : parcourt Nextcloud, ne retraite que les fichiers nouveaux ou modifiés,
supprime de l'index les fichiers disparus, et met à jour les droits si acl.yaml a changé."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .acl import Acl
from .extract import chunk_pages, extract_pdf
from .models import OpenAICompat
from .nextcloud import NextcloudClient, RemoteFile
from .store import Store

log = logging.getLogger("pbkb.ingest")

SUPPORTED = (".pdf",)  # MVP : PDF uniquement (AutoCAD, vidéos, audios : phase 2)


@dataclass
class Report:
    seen: int = 0
    indexed: int = 0
    unchanged: int = 0
    acl_updated: int = 0
    deleted: int = 0
    skipped_pages: int = 0
    errors: list[str] = field(default_factory=list)
    stopped_by_deadline: bool = False

    def summary(self) -> str:
        s = (f"{self.seen} fichiers vus, {self.indexed} indexés, {self.unchanged} inchangés, "
             f"{self.acl_updated} droits mis à jour, {self.deleted} retirés, "
             f"{self.skipped_pages} pages scannées non lues (OCR désactivé), {len(self.errors)} erreurs")
        if self.stopped_by_deadline:
            s += " — arrêt à l'heure de fin du créneau, la suite reprendra la nuit prochaine"
        return s


class State:
    """Mémoire de ce qui a déjà été indexé (fichier JSON à côté des données)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.files: dict[str, dict] = {}
        if self.path.exists():
            self.files = json.loads(self.path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.files, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)


def run_ingest(nc: NextcloudClient, store: Store, embedder: OpenAICompat, acl: Acl, state: State,
               roots: list[str], ocr: Callable[[bytes], str] | None, chunk_size: int, overlap: int,
               min_native_chars: int, dpi: int, deadline: float | None = None) -> Report:
    rep = Report()
    present: dict[str, RemoteFile] = {}
    for root in roots:
        for f in nc.walk(root):
            if f.path.lower().endswith(SUPPORTED):
                present[f.file_id] = f
    rep.seen = len(present)

    # Fichiers supprimés ou sortis du périmètre
    for fid in list(state.files):
        if fid not in present:
            store.delete_file(fid)
            del state.files[fid]
            rep.deleted += 1
    state.save()

    for fid, f in sorted(present.items(), key=lambda kv: kv[1].path):
        groups = acl.groups_for(f.path)
        known = state.files.get(fid)
        if known and known["etag"] == f.etag:
            if known.get("groups") != groups or known.get("path") != f.path:
                store.set_groups(fid, groups)
                known.update(groups=groups, path=f.path)
                rep.acl_updated += 1
                state.save()
            else:
                rep.unchanged += 1
            continue
        if deadline is not None and time.time() >= deadline:
            rep.stopped_by_deadline = True
            break
        try:
            data = nc.download(f.path)
            pages = extract_pdf(data, ocr, min_native_chars, dpi)
            rep.skipped_pages += sum(1 for p in pages if p.method == "skipped")
            chunks = chunk_pages(pages, chunk_size, overlap)
            store.delete_file(fid)
            if chunks:
                vectors = embedder.embed([f"{f.name} — page {p}\n{t}" for p, _, t in chunks])
                store.ensure(len(vectors[0]))
                store.upsert(
                    fid,
                    {"file_id": fid, "path": f.path, "name": f.name, "etag": f.etag,
                     "groups": groups, "link": nc.link(fid)},
                    chunks, vectors, {p.number: p.method for p in pages},
                )
            state.files[fid] = {"etag": f.etag, "path": f.path, "groups": groups,
                                "chunks": len(chunks), "pages": len(pages)}
            state.save()
            rep.indexed += 1
            log.info("indexé %s (%d pages, %d morceaux)", f.path, len(pages), len(chunks))
        except Exception as e:  # un fichier en erreur ne bloque pas les autres
            log.exception("échec sur %s", f.path)
            rep.errors.append(f"{f.path}: {e}")
    return rep
