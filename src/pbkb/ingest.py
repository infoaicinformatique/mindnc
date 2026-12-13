"""Indexation : parcourt Nextcloud, ne retraite que les fichiers nouveaux ou modifiés,
supprime de l'index les fichiers disparus, et met à jour les droits si acl.yaml a changé.

Aiguillage par type (ordre de traitement de nuit = ordre du chargement initial du concept) :
PDF → plans AutoCAD (DWG/DXF) → vidéos et audios. Un fichier est retraité aussi quand un
traitement qui manquait à son premier passage devient disponible (ex. OCR, transcription).
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from .acl import Acl
from .cad import ConversionError, extract_dwg, dwg_to_dxf, extract_dxf
from .extract import Page, chunk_pages, extract_pdf
from .fiches import fiche_facts, fiche_pages, parse_fiche
from .media import AUDIO_EXT, VIDEO_EXT, DeadlineReached, extract_media
from .models import OpenAICompat
from .nextcloud import NextcloudClient, RemoteFile
from .office import OFFICE_EXT, extract_office
from .reliability import FactEngine
from .store import Store

log = logging.getLogger("pbkb.ingest")

KINDS = {".pdf": "pdf", ".dwg": "cad", ".dxf": "cad", **{e: "office" for e in OFFICE_EXT},
         **{e: "media" for e in VIDEO_EXT + AUDIO_EXT}}
# Ordre de nuit : fiches, puis ce qui se lit sans carte graphique (Word, Excel, texte), puis PDF (scans
# lus par l'OCR), plans, et vidéos en dernier : la base est utile dès la première nuit.
KIND_ORDER = {"fiche": 0, "office": 1, "pdf": 2, "cad": 3, "media": 4}
KIND_LABEL = {"fiche": "fiches", "pdf": "PDF", "office": "documents Word/Excel/texte", "cad": "plans AutoCAD",
              "media": "vidéos/audios"}


def _under(path: str, folder: str) -> bool:
    p, d = "/" + path.strip("/"), "/" + folder.strip("/")
    return p == d or p.startswith(d + "/")


def kind_of(path: str, fiche_dirs: list[str] = ()) -> str | None:
    ext = Path(path).suffix.lower()
    if ext == ".md":
        return "fiche" if any(_under(path, d) for d in fiche_dirs) else None
    return KINDS.get(ext)


@dataclass
class Processors:
    """Traitements disponibles (None = désactivé) et réglages."""
    ocr: Callable[[bytes], str] | None = None
    vision: Callable[[bytes, str], str] | None = None  # plans AutoCAD
    video_vision: Callable[[bytes, str], str] | None = None  # images des vidéos (None = comme `vision`)
    videos: bool = True  # False : aucune description des images des vidéos (seul le son est transcrit)
    transcribe: Callable[[bytes, str], dict] | None = None
    dwg_cmd: str = "dwg2dxf --as r2018 -y -o {output} {input}"
    cad_tool: str = ""  # version du convertisseur DWG : un plan mis de côté est retenté si elle change
    chunk_size: int = 1200
    overlap: int = 200
    min_native_chars: int = 40
    dpi: int = 300
    cad_dpi: int = 150
    segment_seconds: int = 600
    frame_every: int = 30
    max_frames: int = 40
    max_file_mb: int = 8000
    gpu_workers: int = 1  # requêtes envoyées en même temps aux modèles d'OCR et de vision (pages, vues, images)
    fiche_dirs: list[str] = field(default_factory=list)  # dossiers des fiches Markdown validées
    facts: FactEngine | None = None  # relevé des valeurs, vote majoritaire, contradictions

    @property
    def _video_vision(self):
        if not self.videos:
            return None
        return self.video_vision if self.video_vision is not None else self.vision

    def caps(self, kind: str) -> str:
        """Signature des traitements actifs pour ce type : si elle change, le fichier est retraité."""
        have = {"fiche": [], "pdf": [("ocr", self.ocr)], "office": [], "cad": [("vision", self.vision)],
                "media": [("asr", self.transcribe), ("vision", self._video_vision)]}[kind]
        have = have + [("faits", self.facts)]
        return ",".join(n for n, f in have if f is not None)


@dataclass
class Report:
    seen: int = 0
    indexed: int = 0
    unchanged: int = 0
    acl_updated: int = 0
    deleted: int = 0
    skipped_pages: int = 0
    too_big: int = 0
    empty: int = 0  # fichiers de 0 octet : rien à indexer, retentés seulement s'ils changent
    unreadable: int = 0  # plans illisibles mis de côté : retentés seulement s'ils changent
    rebuilt: str = ""  # raison d'une reconstruction complète de l'index (changement de modèle)
    new_contradictions: int = 0
    resolved_contradictions: int = 0
    reread_settled: int = 0  # valeurs en désaccord tranchées par la relecture ciblée
    reread_pending: int = 0  # relues sans majorité : relues à nouveau la nuit suivante
    fact_status: Counter = field(default_factory=Counter)
    by_kind: Counter = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    stopped_by_deadline: bool = False
    remaining: int = 0  # fichiers nouveaux ou modifiés pas encore traités (arrêt à l'heure de fin)

    def summary(self) -> str:
        kinds = ", ".join(f"{n} {KIND_LABEL[k]}" for k, n in sorted(self.by_kind.items()))
        s = (f"index reconstruit ({self.rebuilt}) ; " if self.rebuilt else "") + (f"{self.seen} fichiers vus, {self.indexed} indexés ({kinds or 'aucun'}), {self.unchanged} inchangés, "
             f"{self.acl_updated} droits mis à jour, {self.deleted} retirés, "
             + (f"{self.skipped_pages} pages scannées non lues (OCR désactivé), " if self.skipped_pages else "")
             + f"{self.too_big} fichiers trop volumineux, {self.empty} fichiers vides, {len(self.errors)} erreurs")
        if self.unreadable:
            s += f" (dont {self.unreadable} plan(s) illisible(s), retenté(s) seulement s'ils changent)"
        if self.fact_status:
            s += "; valeurs relevées : " + ", ".join(f"{n} {k}" for k, n in sorted(self.fact_status.items()))
        if self.reread_settled or self.reread_pending:
            s += (f"; relecture des désaccords : {self.reread_settled} tranchée(s), "
                  f"{self.reread_pending} toujours en désaccord")
        if self.new_contradictions or self.resolved_contradictions:
            s += (f"; {self.new_contradictions} nouvelle(s) contradiction(s), "
                  f"{self.resolved_contradictions} résolue(s)")
        if self.stopped_by_deadline:
            s += " — arrêt à l'heure de fin du créneau, la suite reprendra la nuit prochaine"
            if self.remaining:
                s += f" ({self.remaining} fichier(s) restant(s)"
                if self.indexed:
                    s += f", environ {-(-self.remaining // self.indexed)} nuit(s) au rythme de cette nuit"
                s += ")"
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


def extract_file(kind: str, local: Path, proc: Processors, deadline_check: Callable[[], None]) -> list[Page]:
    if kind == "fiche":
        fiche = parse_fiche(local.read_text(encoding="utf-8", errors="replace"), local.stem)
        pages = fiche_pages(fiche)
        pages[0].facts = fiche_facts(fiche)
        return pages
    if kind == "office":
        return extract_office(local)
    if kind == "pdf":
        return extract_pdf(local.read_bytes(), proc.ocr, proc.min_native_chars, proc.dpi, proc.gpu_workers)
    if kind == "cad":
        if local.suffix.lower() == ".dwg":
            out_dir = local.parent / "dxf"  # dossier distinct (ODA File Converter l'exige)
            out_dir.mkdir(exist_ok=True)
            return extract_dwg(local, out_dir, proc.dwg_cmd, proc.vision, proc.cad_dpi, proc.gpu_workers)
        return extract_dxf(local, proc.vision, proc.cad_dpi, proc.gpu_workers)
    return extract_media(local, proc.transcribe, proc._video_vision, proc.segment_seconds, proc.frame_every,
                         proc.max_frames, deadline_check, proc.gpu_workers)


def _only_ocr_added(kind: str, old_caps: str, new_caps: str) -> bool:
    """Seul l'OCR a été ajouté pour un PDF : inutile de tout réindexer si le fichier n'a aucune page scannée."""
    old, new = set(filter(None, old_caps.split(","))), set(filter(None, new_caps.split(",")))
    return kind == "pdf" and new - old == {"ocr"} and old <= new


def _has_scanned_pages(local: Path, min_native_chars: int) -> bool:
    import pymupdf

    with pymupdf.open(local) as doc:
        return any(len(page.get_text().strip()) < min_native_chars for page in doc)


def _page_image(kind: str, local: Path, loc: str, proc: Processors) -> bytes | None:
    """Image d'une page citée (« p. 3 », « présentation A1, vue ») pour la relecture ciblée."""
    if kind == "pdf":
        m = re.fullmatch(r"p\. (\d+)", loc)
        if not m:
            return None
        import pymupdf

        with pymupdf.open(local) as doc:
            n = int(m.group(1))
            return doc[n - 1].get_pixmap(dpi=proc.dpi).tobytes("png") if 0 < n <= len(doc) else None
    if kind == "cad" and loc.endswith(", vue"):
        from .cad import _load, render_png

        name = loc[: -len(", vue")]
        path = local
        if local.suffix.lower() == ".dwg":
            out_dir = local.parent / "dxf"
            out_dir.mkdir(exist_ok=True)
            path = dwg_to_dxf(local, out_dir, proc.dwg_cmd)
        doc = _load(path)
        for lay in [doc.modelspace()] + [doc.layouts.get(n) for n in doc.layouts.names_in_taborder() if n != "Model"]:
            if ("espace objet" if lay.name == "Model" else f"présentation {lay.name}") == name:
                return render_png(lay, proc.cad_dpi)
    return None


def reread_disagreements(nc: NextcloudClient, state: State, proc: Processors, fresh: set[str],
                         deadline_check: Callable[[], None], rep: Report) -> None:
    """Relecture ciblée, les nuits suivantes, des valeurs restées en désaccord : chaque fichier
    concerné est retéléchargé, seule la page en cause est rendue, et la question précise est posée.
    Les fichiers traités cette nuit sont laissés pour la nuit suivante (leur vote est tout frais)."""
    engine = proc.facts
    if engine is None or engine.vision is None:
        return
    rows = [r for r in engine.store.disagreements_to_reread(engine.reread_max_tries, fresh)
            if state.files.get(r["file_id"], {}).get("kind") in ("pdf", "cad")]
    rows = rows[: engine.reread_max_values]
    by_file: dict[str, list] = {}
    for r in rows:
        by_file.setdefault(r["file_id"], []).append(r)
    for fid, frows in by_file.items():
        deadline_check()
        known = state.files[fid]
        try:
            with tempfile.TemporaryDirectory(prefix="pbkb-") as tmp:
                local = Path(tmp) / Path(known["path"]).name
                nc.download_to(known["path"], local)
                images: dict[str, bytes | None] = {}
                for r in frows:
                    deadline_check()
                    if r["loc"] not in images:
                        images[r["loc"]] = _page_image(known["kind"], local, r["loc"], proc)
                    if images[r["loc"]] is None:
                        continue
                    if engine.reread(r, images[r["loc"]]) == "tranchée":
                        rep.reread_settled += 1
                    else:
                        rep.reread_pending += 1
        except DeadlineReached:
            raise
        except Exception:
            log.exception("relecture des désaccords en échec : %s", known["path"])


def mark_for_reocr(state: State, store: Store, prefix: str = "") -> int:
    """Fait relire, à la prochaine indexation, les PDF qui ont des pages OCR (après un changement
    de modèle d'OCR). Les PDF sans page scannée ne sont pas touchés. Renvoie le nombre de fichiers."""
    from_index = store.file_ids_with_method("ocr")
    n = 0
    for fid, e in state.files.items():
        if e.get("kind") != "pdf" or (prefix and not _under(e.get("path", ""), prefix)):
            continue
        if e.get("ocr_pages", 0) > 0 or fid in from_index:
            e["etag"] = "relire-ocr"
            n += 1
    state.save()
    return n


def check_embedding_model(store: Store, embedder, state: State) -> str:
    """Si le modèle d'embeddings a changé (nom ou taille des vecteurs), l'index est vidé et tous
    les fichiers seront retraités : des vecteurs de deux modèles ne sont pas comparables.
    Renvoie la raison de la reconstruction, ou "" si rien ne change."""
    meta_path = state.path.parent / "index_meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    except (OSError, ValueError):
        meta = {}
    model = getattr(embedder, "model", "") or ""
    reason = ""
    if meta.get("embed_model") and model and meta["embed_model"] != model:
        reason = f"modèle d'embeddings changé ({meta['embed_model']} → {model})"
    elif store.exists():
        current, dim = store.dim(), len(embedder.embed(["dimension"])[0])
        if current and current != dim:
            reason = f"taille des vecteurs changée ({current} → {dim})"
    if reason:
        log.warning("%s : index vidé, tous les fichiers seront réindexés", reason)
        store.drop()
        state.files.clear()
        state.save()
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps({"embed_model": model}, ensure_ascii=False), encoding="utf-8")
    return reason


class ServiceUnreachable(RuntimeError):
    """IA-Station ou Nextcloud ne répond plus pendant l'indexation : inutile d'essayer les fichiers
    suivants (chacun attendrait le délai de connexion). L'appelant peut relancer plus tard ; les
    fichiers déjà indexés sont conservés dans l'état et ne seront pas retraités."""


def run_ingest(nc: NextcloudClient, store: Store, embedder: OpenAICompat, acl: Acl, state: State,
               roots: list[str], proc: Processors, deadline: float | None = None, status=None) -> Report:
    """status : StatusWriter facultatif (progression lisible dans le chat, « état de l'index »)."""
    rep = Report()
    rep.rebuilt = check_embedding_model(store, embedder, state)
    present: dict[str, RemoteFile] = {}
    for root in roots:
        for f in nc.walk(root):
            if kind_of(f.path, proc.fiche_dirs):
                present[f.file_id] = f
    rep.seen = len(present)

    # Fichiers supprimés ou sortis du périmètre
    for fid in list(state.files):
        if fid not in present:
            store.delete_file(fid)
            if proc.facts:
                proc.facts.store.delete_file(fid)
            del state.files[fid]
            rep.deleted += 1
    state.save()

    def deadline_check() -> None:
        if deadline is not None and time.time() >= deadline:
            raise DeadlineReached()

    order = sorted(present.items(), key=lambda kv: (KIND_ORDER[kind_of(kv[1].path, proc.fiche_dirs)], kv[1].path))
    if status:
        status.start(len(order))
    unreachable: Exception | None = None
    fresh: set[str] = set()  # fichiers (re)traités cette nuit
    for done, (fid, f) in enumerate(order):
        if status:
            status.step(rep.indexed, len(rep.errors), done)
        kind = kind_of(f.path, proc.fiche_dirs)
        groups = acl.groups_for(f.path)
        caps = proc.caps(kind)
        known = state.files.get(fid)
        if (known and known["etag"] == f.etag and known.get("caps", caps) != caps
                and _only_ocr_added(kind, known.get("caps", ""), caps)):
            # OCR nouvellement activé : on ne retraite que les PDF qui ont des pages scannées
            try:
                scanned = known["skipped"] > 0 if "skipped" in known else None
                if scanned is None:
                    with tempfile.TemporaryDirectory(prefix="pbkb-") as tmp:
                        local = Path(tmp) / Path(f.path).name
                        nc.download_to(f.path, local)
                        scanned = _has_scanned_pages(local, proc.min_native_chars)
                if not scanned:
                    known["caps"] = caps
                    state.save()
                    rep.unchanged += 1
                    continue
            except Exception:
                log.exception("contrôle des pages scannées impossible, fichier retraité : %s", f.path)
        retry_plan = bool(known and known.get("unreadable") and known.get("converter", "") != proc.cad_tool)
        if known and known["etag"] == f.etag and known.get("caps", caps) == caps and not retry_plan:
            if known.get("groups") != groups or known.get("path") != f.path:
                store.set_groups(fid, groups)
                if proc.facts:
                    proc.facts.store.set_groups(fid, groups)
                known.update(groups=groups, path=f.path)
                rep.acl_updated += 1
                state.save()
            else:
                rep.unchanged += 1
            continue
        if f.size > proc.max_file_mb * 1024 * 1024:
            rep.too_big += 1
            log.warning("ignoré (trop volumineux, %d Mo) : %s", f.size // 2**20, f.path)
            continue
        def set_aside(**why) -> None:
            """Fichier mis de côté (vide, plan illisible) : noté avec son etag pour n'être retenté que
            s'il change dans Nextcloud (ou si les capacités d'extraction changent)."""
            store.delete_file(fid)
            if proc.facts:
                proc.facts.store.delete_file(fid)
            state.files[fid] = {"etag": f.etag, "path": f.path, "groups": groups, "kind": kind, "caps": caps,
                                "chunks": 0, "pages": 0, "skipped": 0, "ocr_pages": 0, **why}
            state.save()

        try:
            deadline_check()
            with tempfile.TemporaryDirectory(prefix="pbkb-") as tmp:
                local = Path(tmp) / Path(f.path).name
                nc.download_to(f.path, local)
                if local.stat().st_size == 0:
                    log.warning("fichier vide dans Nextcloud (0 octet), ignoré : %s", f.path)
                    set_aside(empty=True)
                    rep.empty += 1
                    continue
                try:
                    pages = extract_file(kind, local, proc, deadline_check)
                except ConversionError as e:
                    if kind != "cad":
                        raise
                    set_aside(unreadable=str(e)[:500], converter=proc.cad_tool)
                    rep.unreadable += 1
                    raise  # signalé une fois dans les erreurs, puis mis de côté
            rep.skipped_pages += sum(1 for p in pages if p.method == "skipped")
            chunks = chunk_pages(pages, proc.chunk_size, proc.overlap)
            store.delete_file(fid)
            if chunks:
                labels = {p.number: p.label for p in pages}
                vectors = embedder.embed([f"{f.name} — {labels[p]}\n{t}" for p, _, t in chunks])
                store.ensure(len(vectors[0]))
                store.upsert(
                    fid,
                    {"file_id": fid, "path": f.path, "name": f.name, "etag": f.etag, "kind": kind,
                     "groups": groups, "link": nc.link(fid)},
                    chunks, vectors, {p.number: (p.method, p.label) for p in pages},
                )
            if proc.facts:
                deadline_check()
                counts = proc.facts.process_file(fid, f.path, f.name, groups, pages,
                                                 official=kind == "fiche" and pages[0].method == "fiche")
                rep.fact_status.update(counts)
                fresh.add(fid)
            state.files[fid] = {"etag": f.etag, "path": f.path, "groups": groups, "kind": kind, "caps": caps,
                                "chunks": len(chunks), "pages": len(pages),
                                "skipped": sum(1 for p in pages if p.method == "skipped"),
                                "ocr_pages": sum(1 for p in pages if p.method == "ocr")}
            state.save()
            rep.indexed += 1
            rep.by_kind[kind] += 1
            log.info("indexé %s (%d unités, %d morceaux)", f.path, len(pages), len(chunks))
        except DeadlineReached:
            rep.stopped_by_deadline = True
            rep.remaining = sum(1 for fid2, f2 in order[done:]
                                if state.files.get(fid2, {}).get("etag") != f2.etag)
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            log.error("service injoignable sur %s (%s) : indexation interrompue", f.path, e)
            rep.errors.append(f"{f.path}: {e}")
            unreachable = e
            break
        except Exception as e:  # un fichier en erreur ne bloque pas les autres
            log.exception("échec sur %s", f.path)
            rep.errors.append(f"{f.path}: {e}")
    if unreachable is not None:
        if status:
            status.step(rep.indexed, len(rep.errors), done, force=True)
            status.finish()
        raise ServiceUnreachable(f"service injoignable : {unreachable}") from unreachable
    if proc.facts:
        if not rep.stopped_by_deadline:
            try:
                reread_disagreements(nc, state, proc, fresh, deadline_check, rep)
            except DeadlineReached:
                rep.stopped_by_deadline = True
        rep.new_contradictions, rep.resolved_contradictions = proc.facts.store.refresh_contradictions()
    if status:
        status.step(rep.indexed, len(rep.errors), len(order) if not rep.stopped_by_deadline else done, force=True)
        status.finish(rep.stopped_by_deadline)
    return rep
