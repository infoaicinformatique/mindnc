"""Ligne de commande : pbkb serve | bot | ingest | night | nuit | ask | mcp-token | check | droits | retours | qualite…"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import shutil
import sys
import time
from zoneinfo import ZoneInfo

import httpx

from .config import get_settings
from .ingest import Processors, State, run_ingest
from .services import get_services


def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def night_window(now: dt.datetime, start: str, end: str) -> tuple[dt.datetime, dt.datetime]:
    """Prochain créneau [début, fin] (ou le créneau en cours si on est dedans)."""
    s, e = _hm(start), _hm(end)
    for day in (now.date() - dt.timedelta(days=1), now.date(), now.date() + dt.timedelta(days=1)):
        a = dt.datetime.combine(day, s, now.tzinfo)
        b = dt.datetime.combine(day if e > s else day + dt.timedelta(days=1), e, now.tzinfo)
        if now < b:
            return a, b
    raise AssertionError("unreachable")


def _cached_ocr(svc):
    if not svc.s.ocr_cache_dir:
        return svc.vlm.ocr_image
    from .ocr_cache import OcrCache

    return OcrCache(svc.s.ocr_cache_dir, svc.vlm.model).wrap(svc.vlm.ocr_image)


def build_processors(svc) -> Processors:
    from .cad import converter_version

    s = svc.s
    return Processors(
        ocr=_cached_ocr(svc) if svc.vlm and s.vlm_for("ocr") else None,
        vision=svc.vlm.describe_image if svc.vlm and s.vlm_for("plans") else None,
        video_vision=svc.video_vlm.describe_image if svc.video_vision_enabled() else None,
        videos=svc.video_vision_enabled(),
        transcribe=(lambda audio, name: svc.asr.transcribe(audio, name, s.asr_language)) if svc.asr else None,
        dwg_cmd=s.dwg_converter_cmd, cad_tool=converter_version(s.dwg_converter_cmd), chunk_size=s.chunk_size, overlap=s.chunk_overlap,
        min_native_chars=s.min_native_chars, dpi=s.ocr_dpi, cad_dpi=s.cad_render_dpi,
        segment_seconds=s.audio_segment_seconds, frame_every=s.video_frame_every,
        max_frames=s.video_max_frames, max_file_mb=s.max_file_mb, gpu_workers=max(1, s.gpu_workers),
        fiche_dirs=s._list(s.fiche_dirs), facts=svc.fact_engine(),
    )


def cmd_ocr_test(paths: list[str], pages: int, models: list[str], prices: list[str], reference_dir: str,
                 total_pages: int) -> int:
    """Comparatif d'OCR sur de vraies pages scannées, sans rien indexer."""
    from pathlib import Path

    from .models import tls_verify
    from .ocr_test import collect_pages, load_references, markdown_table, parse_models, parse_prices, \
        run_models, summarize, write_report

    svc = get_services()
    s = svc.s
    specs = models or [f"local={s.vlm_model}"]
    clients = parse_models(specs, s.vlm_base_url, s.vlm_api_key, s.vlm_extra, verify=tls_verify(s.models_ca_file),
                           image_limits=svc._image_limits)
    print(f"Recherche de {pages} pages scannées dans : {', '.join(paths)}")
    sample = collect_pages(svc.nc, paths, pages, s.min_native_chars, s.ocr_dpi)
    if not sample:
        print("Aucune page scannée trouvée (toutes ont du texte natif).")
        return 1
    print(f"{len(sample)} pages retenues ; lecture par {len(clients)} modèle(s)…")
    results = run_models(sample, clients)
    rows = summarize(sample, results, parse_prices(prices), load_references(reference_dir, sample), total_pages)
    report = write_report(Path("data/ocr-test") / dt.datetime.now().strftime("%Y%m%d-%H%M"), sample, results, rows)
    print("\n" + markdown_table(rows))
    print(f"\nRapport et textes lus : {report.parent} (dans le conteneur : /app/{report.parent})")
    return 0


def cmd_banc(paths: list[str], n: int, verite: str, relecture: bool) -> int:
    """Banc d'essai de fiabilité sur de vrais documents de Nextcloud, sans rien indexer."""
    import dataclasses
    import tempfile
    from pathlib import Path

    from .banc import bench_kind, load_truth, report, run_bench, score, write_truth_template
    from .facts import FactStore

    svc = get_services()
    s = svc.s
    engine = svc.fact_engine()
    if engine is None:
        print("Relevé des valeurs désactivé (PBKB_FACTS_ENABLED=false) : rien à mesurer.")
        return 1
    files: list[str] = []
    for p in paths:
        if bench_kind(p):
            files.append(p)
        else:
            files.extend(sorted(f.path for f in svc.nc.walk(p) if bench_kind(f.path)))
    files = list(dict.fromkeys(files))[:n]
    if not files:
        print("Aucun PDF, plan (DWG/DXF) ni document Word/Excel trouvé.")
        return 1
    out = Path("data/banc") / dt.datetime.now().strftime("%Y%m%d-%H%M")
    out.mkdir(parents=True, exist_ok=True)
    facts = FactStore(out / "facts.db")
    proc = build_processors(svc)
    proc.facts = dataclasses.replace(engine, store=facts)
    if proc.facts.vision is None and relecture:
        print("Pas de modèle de vision configuré : relecture ciblée impossible, ignorée.")
    models = {"relevé (nuit)": svc.reasoner.model, "OCR/vision": svc.vlm.model if svc.vlm else "",
              "second modèle de vision": s.vlm2_model}
    print(f"{len(files)} fichier(s) ; résultats dans {out}")
    with tempfile.TemporaryDirectory(prefix="pbkb-banc-") as tmp:
        local_files = []
        for i, path in enumerate(files):
            local = Path(tmp) / str(i) / Path(path).name
            local.parent.mkdir()
            svc.nc.download_to(path, local)
            local_files.append((path, local))
        results = run_bench(local_files, proc, facts, reread=relecture)
    sc = score(facts, load_truth(verite)) if verite else None
    text = report(results, facts, models, sc, relecture)
    (out / "rapport.md").write_text(text, encoding="utf-8")
    write_truth_template(facts, out / "verite-a-completer.csv")
    print("\n" + text)
    print(f"Rapport : {out}/rapport.md (dans le conteneur : /app/{out}/rapport.md)")
    if sc is None:
        print(f"Pour mesurer la justesse : compléter {out}/verite-a-completer.csv (colonne valeur_juste), "
              f"puis relancer avec --verite {out}/verite-a-completer.csv")
    return 0


def cmd_qualite(fichier: str, domaines: list[str], ids: list[str], juge: bool, tout: bool) -> int:
    """Pose le jeu de questions types comme Atlas et Open WebUI, note les réponses et signale les régressions."""
    from pathlib import Path

    from . import qualite as ql
    from .answer import retrieve

    questions = [q for q in ql.load_questions(fichier) if q.actif or tout]
    if domaines:
        wanted = {ql.norm(d) for d in domaines}
        questions = [q for q in questions if ql.norm(q.domaine) in wanted]
    if ids:
        questions = [q for q in questions if q.id in ids]
    if not questions:
        print("Aucune question à poser (vérifiez --domaine, --id, ou « actif » dans le fichier).")
        return 1
    svc = get_services()
    acl = svc.acl()

    def groups_for(q):
        if q.email:
            uid = svc.nc.user_by_email(q.email)
            if not uid:
                raise ValueError(f"aucun compte Nextcloud avec l'adresse {q.email}")
            return svc.groups_for_user(uid)
        if q.utilisateur:
            return svc.groups_for_user(q.utilisateur)
        return acl.effective(q.groupes)

    base = Path("data/qualite")
    out = base / ql.stamp()
    meta = {"date": dt.datetime.now().strftime("%d/%m/%Y %H:%M"), "fichier": fichier,
            "modeles": {"réponse": svc.llm.model, "embeddings": svc.embedder.model,
                        "Claude": "activé" if svc.claude else "désactivé"},
            "juge": juge}
    print(f"{len(questions)} question(s) ; résultats dans {out}")
    results = ql.run(questions, groups_for, lambda text, groups: svc.ask(text, groups),
                     lambda text, groups: retrieve(text, groups, svc.store, svc.embedder, svc.s.top_k),
                     chat=svc.llm.chat if juge else None)
    before = ql.previous(base)
    worse, better = ql.compare(results, before)
    ql.save(results, out, meta)
    run_name = next(iter(before.values()))["_run"] if before else ""
    text = ql.report(results, meta, worse, better, run_name)
    (out / "rapport.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    print(f"Rapport : {out}/rapport.md (dans le conteneur : /app/{out}/rapport.md)")
    return 2 if worse else 0


def cmd_media_test(path: str, max_frames: int) -> int:
    """Traite une vidéo ou un audio de Nextcloud sans rien indexer : transcription, images, durées."""
    import tempfile
    from pathlib import Path

    from .claude import redact
    from .media import extract_media

    svc = get_services()
    s = svc.s
    proc = build_processors(svc)
    print(f"Transcription : {svc.asr.model if svc.asr else 'désactivée'}")
    vlm = svc.video_vlm if svc.video_vision_enabled() else None
    print(f"Images : {vlm.model if vlm else 'désactivées'}")
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / Path(path).name
        t0 = time.monotonic()
        svc.nc.download_to(path, local)
        print(f"Téléchargement : {time.monotonic() - t0:.0f} s")
        timings = {"asr": 0.0, "vision": 0.0, "images": 0}

        def timed(key, fn):
            if fn is None:
                return None

            def run(*a):
                t = time.monotonic()
                try:
                    return fn(*a)
                finally:
                    timings[key] += time.monotonic() - t
                    if key == "vision":
                        timings["images"] += 1
            return run

        from .media import probe

        duration = probe(local)[0]
        pages = extract_media(local, timed("asr", proc.transcribe), timed("vision", proc._video_vision),
                              s.audio_segment_seconds, s.video_frame_every, max_frames or s.video_max_frames)
    print(f"Durée du média : {duration / 60:.1f} min")
    print(f"Transcription : {timings['asr']:.0f} s"
          + (f" (×{duration / timings['asr']:.1f} temps réel)" if timings["asr"] else ""))
    if timings["images"]:
        print(f"Images : {timings['images']} décrites en {timings['vision']:.0f} s "
              f"({timings['vision'] / timings['images']:.1f} s par image)")
    for pg in pages:
        print(f"\n--- {pg.loc or pg.number} [{pg.method}]\n{redact(pg.text)[0][:600]}")
    return 0 if pages else 1


def ingest_once(deadline: float | None = None):
    """Une indexation complète ; écrit la liste des erreurs et renvoie le Report."""
    svc = get_services()
    s = svc.s
    proc = build_processors(svc)
    from .index_status import StatusWriter

    rep = run_ingest(svc.nc, svc.store, svc.embedder, svc.acl(), State("data/state.json"), s.roots, proc, deadline,
                     status=StatusWriter("data/ingest_status.json"))
    logging.info("Indexation terminée : %s", rep.summary())
    for e in rep.errors:
        logging.error("  %s", e)
    try:
        path = write_error_report("data", rep.summary(), rep.errors)
        logging.info("Liste des erreurs : %s", path)
    except Exception:
        logging.exception("Écriture de la liste des erreurs en échec")
    return rep


def cmd_ingest(deadline: float | None = None) -> int:
    rep = ingest_once(deadline)
    return 1 if rep.errors else 0


def write_error_report(data_dir, summary: str, errors: list[str], keep: int = 30,
                       now: dt.datetime | None = None):
    """Écrit la liste des fichiers en erreur, regroupés par type, dans <data>/ingest_errors.txt
    (dernière indexation) et dans <data>/journal/ (historique des `keep` dernières)."""
    from collections import Counter
    from pathlib import Path

    from .night_report import error_kind

    now = now or dt.datetime.now()
    kinds = Counter(error_kind(e) for e in errors)
    lines = [f"Indexation du {now:%d/%m/%Y à %H:%M}", summary, ""]
    if errors:
        lines.append(f"{len(errors)} fichier(s) en erreur, par type :")
        lines += [f"  {n:5d}  {k}" for k, n in kinds.most_common()]
        lines += ["", "Détail (chemin : erreur) :"] + [f"  {e}" for e in sorted(errors)]
    else:
        lines.append("Aucun fichier en erreur.")
    text = "\n".join(lines) + "\n"
    data = Path(data_dir)
    journal = data / "journal"
    journal.mkdir(parents=True, exist_ok=True)
    (journal / f"erreurs-{now:%Y%m%d-%H%M}.txt").write_text(text, encoding="utf-8")
    for old in sorted(journal.glob("erreurs-*.txt"))[:-keep]:
        old.unlink()
    latest = data / "ingest_errors.txt"
    latest.write_text(text, encoding="utf-8")
    return latest


def publish_summary(svc, ingest_summary: str, resolved: int, night_block: str = "") -> None:
    """Écrit le résumé du matin (le bot Matrix le publie dans PBKB_SUMMARY_ROOM), et le dépose dans
    Nextcloud si configuré. Sans relevé des valeurs, il se limite au bilan de la nuit."""
    from .summary import build_summary, write_summary

    s = svc.s
    allowed = set(s._list(s.summary_groups)) or None
    text = build_summary(svc.facts, ingest_summary, resolved, allowed, night_block=night_block)
    path = write_summary(text, s.summary_dir)
    if svc.facts is not None:
        svc.facts.mark_reported()
    logging.info("Résumé du matin écrit : %s", path)
    if s.summary_nextcloud_dir:
        try:
            svc.nc.upload(f"{s.summary_nextcloud_dir.rstrip('/')}/{path.name}", text.encode())
        except Exception:
            logging.exception("Dépôt du résumé dans Nextcloud en échec")


def finish_night(svc, started: float, reports: list, failures: list[str], attempts: int,
                 model_ready: bool, data_dir: str = "data", now=time.time) -> dict:
    """Bilan de fin de nuit : écrit data/derniere_nuit.json, le journalise et publie le résumé du matin.
    Appelé aussi quand toutes les tentatives ont échoué, pour que l'échec se voie dans le chat."""
    from . import night_report

    rep = reports[-1] if reports else None
    night = night_report.build(started, now(), rep, attempts, failures, model_ready)
    try:
        night_report.write(night, data_dir)
    except Exception:
        logging.exception("Écriture du bilan de la nuit en échec")
    logging.info("Bilan de la nuit : %s", night_report.short(night))
    try:
        publish_summary(svc, rep.summary() if rep else "aucune indexation aboutie",
                        rep.resolved_contradictions if rep else 0, night_block=night_report.render(night))
    except Exception:
        logging.exception("Publication du résumé du matin en échec")
    return night


def run_night_slot(ingest, deadline: float, retry_s: float, now=time.time, sleep=time.sleep) -> bool:
    """Lance l'indexation de nuit et la relance après un échec (IA-Station injoignable, Nextcloud
    indisponible…) tant qu'il reste assez de temps avant `deadline`. Renvoie True si elle a abouti."""
    attempt = 0
    while True:
        attempt += 1
        try:
            ingest(deadline)
            if attempt > 1:
                logging.info("Indexation de nuit réussie à la tentative %d", attempt)
            return True
        except Exception as e:
            if attempt == 1:
                logging.exception("Indexation de nuit en échec")
            else:
                logging.error("Indexation de nuit en échec (tentative %d) : %s", attempt, e)
            if deadline - now() <= retry_s:
                logging.error("Plus assez de temps dans le créneau : abandon jusqu'à la nuit prochaine")
                return False
            logging.info("Nouvel essai dans %d min", round(retry_s / 60))
            sleep(retry_s)


def wait_ready(probe, until: float, every: float = 30, now=time.time, sleep=time.sleep) -> bool:
    """Attend que le modèle de nuit d'IA-Station réponde (il se charge au début du créneau).
    Renvoie False si `until` est atteint sans réponse."""
    first = True
    while True:
        try:
            probe()
            if not first:
                logging.info("Modèle de nuit prêt")
            return True
        except Exception as e:
            if first:
                logging.info("Modèle de nuit pas encore prêt (%s) : attente", str(e)[:120])
                first = False
        if now() + every > until:
            return False
        sleep(every)


def cmd_night() -> None:
    """Indexation de nuit : à l'ouverture du créneau, attend le modèle de nuit d'IA-Station (ia-nuit),
    puis indexe jusqu'à 10 min avant la fin (les deux cartes lui sont réservées), en relançant après
    une panne tant que le créneau est ouvert."""
    s = get_settings()
    tz = ZoneInfo(s.timezone)
    while True:
        now = dt.datetime.now(tz)
        a, b = night_window(now, s.night_start, s.night_end)
        if now < a:
            logging.info("Prochain créneau de nuit : %s → %s", a, b)
            time.sleep(min((a - now).total_seconds(), 3600))
            continue
        logging.info("Créneau de nuit ouvert jusqu'à %s", b.time())
        deadline = b.timestamp() - 600  # 10 min pour les contradictions et le résumé du matin
        svc = get_services()
        started, ready = time.time(), True
        if svc.vlm is not None:
            probe = lambda: svc.vlm.chat([{"role": "user", "content": "Réponds juste : OK"}], max_tokens=5)  # noqa: E731
            ready_by = min(deadline, time.time() + max(1, s.night_ready_minutes) * 60)
            ready = wait_ready(probe, ready_by)
            if not ready:
                logging.error("Le modèle de nuit ne répond pas après %d min : indexation lancée quand même "
                              "(documents sans OCR ; les scans seront repris)", s.night_ready_minutes)
        reports, failures = [], []

        def attempt(d: float) -> None:
            try:
                reports.append(ingest_once(deadline=d))
            except Exception as e:
                failures.append(f"{type(e).__name__}: {e}")
                raise

        run_night_slot(attempt, deadline, max(60, s.night_retry_minutes * 60))
        finish_night(svc, started, reports, failures, len(reports) + len(failures), ready)
        time.sleep(max(60, (b - dt.datetime.now(tz)).total_seconds()))


def cmd_retours(jours: int, fichier: str, modele: str | None, deposer: bool) -> int:
    """Rapport des 👍/👎 d'Open WebUI sur les `jours` derniers jours."""
    from .models import tls_verify
    from .retours import build_report, fetch_export, load_export, select, write_report

    s = get_settings()
    tz = ZoneInfo(s.timezone)
    fin = dt.datetime.now(tz)
    debut = fin - dt.timedelta(days=jours)
    if fichier:
        export = load_export(fichier)
    elif s.openwebui_url and s.openwebui_api_key:
        export = fetch_export(s.openwebui_url, s.openwebui_api_key, debut, verify=tls_verify(s.models_ca_file))
    else:
        print("Indiquez --fichier (export d'Open WebUI) ou PBKB_OPENWEBUI_URL et PBKB_OPENWEBUI_API_KEY.")
        return 2
    retours = select(export, debut, s.feedback_model if modele is None else modele)
    text = build_report(retours, debut, fin, tz)
    path = write_report(text, s.feedback_dir, fin)
    print(text)
    print(f"Rapport écrit : {path}")
    if deposer:
        if not s.feedback_nextcloud_dir:
            print("PBKB_FEEDBACK_NEXTCLOUD_DIR n'est pas réglé : rapport non déposé dans Nextcloud.")
            return 2
        get_services().nc.upload(f"{s.feedback_nextcloud_dir.rstrip('/')}/{path.name}", text.encode())
        print(f"Déposé dans {s.feedback_nextcloud_dir.rstrip('/')}/{path.name}")
    return 0


def cmd_nuit(as_json: bool = False, data_dir: str = "data") -> int:
    """Affiche le bilan de la dernière nuit (code 2 si elle a échoué, 1 si aucun bilan)."""
    import json as _json

    from . import night_report

    night = night_report.read(data_dir)
    if night is None:
        print("Aucun bilan de nuit pour l'instant (data/derniere_nuit.json absent).")
        return 1
    print(_json.dumps(night, ensure_ascii=False, indent=1) if as_json else night_report.render(night))
    return 2 if night["outcome"] == "echec" else 0


def cmd_mcp_token(name: str, groups: list[str], memoire: str = "", delegue: bool = False) -> None:
    from .mcp_server import new_token

    tok, digest = new_token()
    print(f"Jeton à donner au client (affiché une seule fois) :\n  {tok}\n")
    print(f"À ajouter dans {get_settings().mcp_tokens_file} :\n")
    print(f"  - name: {name}\n    sha256: \"{digest}\"\n    groups: [{', '.join(groups)}]")
    if memoire:
        print(f"    memoire: \"{memoire}\"")
    if delegue:
        print("    delegue: true")


def _fail(msg: str):
    raise RuntimeError(msg)


def llm_probe(llm) -> str:
    """Vrai appel au modèle de réponse, avec le budget de jetons réel : un modèle qui réfléchit
    (Qwen3…) épuiserait un petit budget avant de répondre, ce qui donnait une fausse alerte."""
    t = time.monotonic()
    text = llm.chat([{"role": "user", "content": "Réponds uniquement par le mot OK."}])
    if not (text or "").strip():
        _fail(f"{llm.model} : réponse vide (budget PBKB_LLM_MAX_TOKENS={llm.max_tokens} épuisé par la réflexion ?)")
    return f"{llm.model} : « {text.strip()[:40]} » en {time.monotonic() - t:.1f} s"


def _minor(version: str) -> tuple[int, int]:
    parts = (version.lstrip("v").split(".") + ["0", "0"])[:2]
    return int(parts[0]), int(parts[1])


def qdrant_probe(url: str, client_version: str, exists: bool) -> str:
    """Version du serveur Qdrant et compatibilité avec le client installé (même majeure, écart
    de mineure au plus 1, comme l'exige qdrant-client)."""
    if url == ":memory:":
        return f"en mémoire, collection présente : {exists}"
    server = httpx.get(url.rstrip("/") + "/", timeout=10).json().get("version", "?")
    s, c = _minor(server), _minor(client_version)
    msg = f"serveur {server}, client {client_version}, collection présente : {exists}"
    if s[0] != c[0] or abs(s[1] - c[1]) > 1:
        _fail(msg + " — versions incompatibles : reconstruire l'image (pyproject fixe le client)")
    return msg


def asr_probe(asr) -> str:
    """Le modèle de transcription doit être installé sur le serveur (Speaches l'exige)."""
    try:
        r = asr.http.get(f"{asr.base}/models", headers=asr.headers, timeout=10)
        ids = {m.get("id") for m in r.json().get("data", [])} if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        ids = None
    if ids is not None and asr.model not in ids:
        _fail(f"{asr.model} absent du serveur de transcription (installés : {', '.join(sorted(filter(None, ids))) or 'aucun'})")
    return asr.model + ("" if ids is not None else " (liste des modèles indisponible, non vérifié)")


def cmd_check() -> int:
    """Vérifie les connexions (Nextcloud, Qdrant, modèles) avant la mise en service."""
    svc = get_services()
    ok = True

    def step(label, fn):
        nonlocal ok
        try:
            print(f"✔ {label} : {fn()}")
        except Exception as e:
            ok = False
            print(f"✘ {label} : {e}")

    step("Droits (acl.yaml)", lambda: f"{len(svc.acl().rules)} règles")
    step("Nextcloud WebDAV", lambda: ", ".join(f"{r} → {len(svc.nc.walk(r))} fichiers" for r in svc.s.roots))
    step("Nextcloud groupes", lambda: f"{svc.s.nextcloud_user} ∈ {svc.nc.user_groups(svc.s.nextcloud_user)}")
    from importlib.metadata import version as _version

    step("Qdrant", lambda: qdrant_probe(svc.s.qdrant_url, _version("qdrant-client"), svc.store.exists()))
    step("Embeddings", lambda: f"dimension {len(svc.embedder.embed(['test'])[0])}")
    step("LLM", lambda: llm_probe(svc.llm))
    step("Matrix", lambda: f"{svc.s.matrix_user_id} via {svc.s.matrix_homeserver} — "
                           + httpx.get(svc.s.matrix_homeserver.rstrip("/") + "/_matrix/client/versions",
                                       timeout=10).json()["versions"][-1])
    step("OCR et vision", lambda: (svc.vlm.model + (f", cache {svc.s.ocr_cache_dir}" if svc.s.ocr_cache_dir else ""))
         if svc.vlm else "désactivé (PBKB_VLM_MODEL vide)")
    step("Valeurs et contradictions", lambda: f"{svc.s.facts_db} (modèle {svc.reasoner.model})"
         if svc.facts else "désactivé")
    step("Claude (questions complexes)", lambda: f"{svc.s.claude_model}, extraits exclus : "
         f"{svc.s.claude_excluded_paths or '—'} / groupes {svc.s.claude_excluded_groups or '—'}"
         if svc.s.claude_enabled else "désactivé (PBKB_CLAUDE_ENABLED=false)")
    step("Transcription", lambda: asr_probe(svc.asr) if svc.asr else "désactivée (PBKB_ASR_MODEL vide)")
    step("Images des vidéos", lambda: svc.video_vlm.model if svc.video_vision_enabled()
         else "désactivées (PBKB_VIDEO_VLM_MODEL vide et « videos » absent de PBKB_VLM_USES)")
    step("ffmpeg", lambda: shutil.which("ffmpeg") or _fail("introuvable"))
    dwg_bin = svc.s.dwg_converter_cmd.split()[0]
    from .cad import converter_version
    step("Convertisseur DWG", lambda: (shutil.which(dwg_bin) and converter_version(svc.s.dwg_converter_cmd))
         or _fail(f"introuvable : {dwg_bin}"))
    return 0 if ok else 1


def cmd_droits(user: str, profils: str, question: str) -> int:
    """Bilan des droits par domaine, ce que voit une personne, ou test d'un compte par profil."""
    from . import droits

    svc = get_services()
    acl, index = svc.acl(), droits.load_index("data/state.json")

    def resolve(compte: str) -> tuple[str, list[str]]:
        uid = svc.nc.user_by_email(compte) if "@" in compte else compte
        if not uid:
            raise LookupError("aucun compte Nextcloud (ou plusieurs) avec cette adresse e-mail")
        return uid, svc.nc.user_groups(uid)

    if user:
        uid, groups = resolve(user)
        print(droits.format_user(user, uid, groups, acl, index))
        return 0
    if profils:
        search = None
        if question:
            vec = svc.embedder.embed([question])[0]
            search = lambda groups: [h.path for h in svc.store.search(vec, groups, k=max(svc.s.top_k, 20))]  # noqa: E731
        results = [droits.check_profile(p, acl, resolve, index, search) for p in droits.load_profiles(profils)]
        print(droits.format_profiles(results))
        return 0 if all(r.ok for r in results) else 1
    try:
        known = droits.known_groups_from(svc.nc)
    except Exception as e:
        print(f"(groupes Nextcloud non vérifiés : {e})")
        known = None
    if not index:
        print("(index vide ou introuvable : data/state.json ; les nombres de documents seront à 0)")
    print(droits.format_audit(acl, droits.audit(acl, index, svc.s.roots, known)))
    return 0


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="pbkb", description="Base de connaissances IA Palm Beach")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="serveur MCP (Hermes Agent)")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8080)
    sub.add_parser("bot", help="bot Matrix Atlas (chat PBCAN)")
    sub.add_parser("ingest", help="indexation immédiate (sans limite horaire)")
    sub.add_parser("night", help="indexation automatique dans le créneau de nuit")
    nu = sub.add_parser("nuit", help="bilan de la dernière nuit d'indexation (durée, fichiers, erreurs)")
    nu.add_argument("--json", action="store_true", help="bilan brut (JSON)")
    a = sub.add_parser("ask", help="poser une question en ligne de commande")
    a.add_argument("question")
    a.add_argument("--user", required=True, help="identifiant Nextcloud dont on applique les droits")
    t = sub.add_parser("mcp-token", help="créer un jeton MCP (ex. pour Hermes Agent)")
    t.add_argument("--name", required=True)
    t.add_argument("--groups", default="", help="groupes séparés par des virgules (ignorés avec --delegue)")
    t.add_argument("--delegue", action="store_true",
                   help="droits de la personne indiquée par le client à chaque appel (Open WebUI), pas du jeton")
    t.add_argument("--memoire", default="", help="compte Matrix dont ce jeton peut lire et écrire la mémoire")
    sub.add_parser("check", help="vérifier la configuration")
    dr = sub.add_parser("droits", help="droits par domaine : bilan d'acl.yaml, ce que voit une personne, "
                                       "test d'un compte par profil")
    dr.add_argument("--user", default="", help="identifiant Nextcloud ou e-mail : domaines lisibles par cette personne")
    dr.add_argument("--profils", default="", help="fichier des comptes de test par profil (config/profils.yaml)")
    dr.add_argument("--question", default="", help="avec --profils : vraie recherche dans l'index pour chaque profil")
    fb = sub.add_parser("fiche-brouillon", help="brouillon de fiche Markdown d'un équipement, à partir des valeurs relevées")
    fb.add_argument("equipement")
    fb.add_argument("--deposer", action="store_true", help="déposer le brouillon dans <fiches>/_Brouillons sur Nextcloud")
    sub.add_parser("contradictions", help="lister les contradictions ouvertes")
    ot = sub.add_parser("ocr-test", help="comparer des modèles d'OCR sur de vraies pages scannées (sans indexer)")
    ot.add_argument("paths", nargs="+", help="PDF ou dossiers Nextcloud où prendre les pages")
    ot.add_argument("--pages", type=int, default=20, help="nombre de pages scannées à tester (défaut 20)")
    ot.add_argument("--model", action="append", default=[],
                    help="libellé=modèle (serveur de vision configuré) ou libellé=modèle@https://serveur/v1 ; "
                         "clé dans PBKB_OCRTEST_KEY_<LIBELLÉ>")
    ot.add_argument("--price", action="append", default=[], help="libellé=entrée/sortie en $ par million de jetons")
    ot.add_argument("--reference-dir", default="", help="dossier de textes de référence <id>.txt (voir pages.txt)")
    ot.add_argument("--total-pages", type=int, default=3900, help="pages à OCR pour l'estimation du coût total")
    sc = sub.add_parser("scans", help="compter les pages scannées en attente d'OCR, par dossier (sans rien indexer)")
    sc.add_argument("--pages-par-heure", type=int, default=1500,
                    help="débit d'OCR supposé pour l'estimation (à remplacer par celui mesuré avec ocr-test)")
    sc.add_argument("--profondeur", type=int, default=2, help="niveaux de dossiers regroupés (défaut 2)")
    ro = sub.add_parser("relire-ocr", help="faire relire les pages scannées à la prochaine indexation "
                                           "(après un changement de modèle d'OCR)")
    ro.add_argument("--dossier", default="", help="limiter à ce dossier Nextcloud")
    be = sub.add_parser("banc-essai", help="mesurer la fiabilité (OCR, vision, vote, relecture) sur de vrais "
                                           "plans et PDF, sans rien indexer")
    be.add_argument("paths", nargs="+", help="fichiers ou dossiers Nextcloud (PDF, DWG, DXF, Word, Excel)")
    be.add_argument("--fichiers", type=int, default=10, help="nombre de fichiers au plus (défaut 10)")
    be.add_argument("--verite", default="", help="CSV fichier;equipement;attribut;valeur des valeurs justes")
    be.add_argument("--sans-relecture", action="store_true", help="ne pas relire les valeurs en désaccord")
    qu = sub.add_parser("qualite", help="poser le jeu de questions types et noter les réponses "
                                        "(détecte les régressions après une mise à jour)")
    qu.add_argument("--fichier", default="config/questions-qualite.yaml", help="jeu de questions (YAML)")
    qu.add_argument("--domaine", action="append", default=[], help="seulement ce domaine (répétable)")
    qu.add_argument("--id", action="append", default=[], help="seulement cette question (répétable)")
    qu.add_argument("--juge", action="store_true",
                    help="faire aussi comparer chaque réponse à la réponse de référence par le modèle")
    qu.add_argument("--tout", action="store_true", help="poser aussi les questions inactives (actif: false)")
    mt = sub.add_parser("media-test", help="tester la transcription et la vision sur une vidéo (sans indexer)")
    mt.add_argument("path", help="chemin Nextcloud de la vidéo ou de l'audio")
    mt.add_argument("--images", type=int, default=0, help="nombre maximal d'images décrites (défaut : réglage)")
    rt = sub.add_parser("retours", help="rapport des 👍/👎 des utilisateurs d'Open WebUI")
    rt.add_argument("--jours", type=int, default=7, help="période couverte (défaut 7 jours)")
    rt.add_argument("--fichier", default="", help="export JSON d'Open WebUI (sinon lu par l'API)")
    rt.add_argument("--modele", default=None, help="filtre sur l'identifiant du modèle (défaut : réglage)")
    rt.add_argument("--deposer", action="store_true", help="déposer aussi le rapport dans Nextcloud")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        from .app import create_app

        uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True)
    elif args.cmd == "bot":
        from .matrixbot import run_bot

        run_bot(get_services())
    elif args.cmd == "ingest":
        sys.exit(cmd_ingest())
    elif args.cmd == "night":
        cmd_night()
    elif args.cmd == "nuit":
        sys.exit(cmd_nuit(args.json))
    elif args.cmd == "ask":
        svc = get_services()
        print(svc.ask(args.question, svc.groups_for_user(args.user)).text)
    elif args.cmd == "mcp-token":
        if not args.delegue and not args.groups.strip():
            p.error("mcp-token : --groups ou --delegue est obligatoire")
        cmd_mcp_token(args.name, [g.strip() for g in args.groups.split(",") if g.strip()], args.memoire,
                      args.delegue)
    elif args.cmd == "check":
        sys.exit(cmd_check())
    elif args.cmd == "droits":
        sys.exit(cmd_droits(args.user, args.profils, args.question))
    elif args.cmd == "fiche-brouillon":
        from .fiches import draft_fiche

        svc = get_services()
        if svc.facts is None:
            sys.exit("Relevé des valeurs désactivé (PBKB_FACTS_ENABLED=false).")
        text = draft_fiche(args.equipement, svc.facts)
        print(text)
        if args.deposer:
            folder = svc.s._list(svc.s.fiche_dirs)[0].rstrip("/") + "/_Brouillons"
            name = re.sub(r"[^\w .-]+", "_", args.equipement).strip() or "fiche"
            svc.nc.upload(f"{folder}/{name}.md", text.encode())
            print(f"Déposé dans {folder}/{name}.md")
    elif args.cmd == "ocr-test":
        sys.exit(cmd_ocr_test(args.paths, args.pages, args.model, args.price, args.reference_dir, args.total_pages))
    elif args.cmd == "scans":
        from .scans import describe as describe_scans

        st = get_settings()
        start, end = (dt.datetime.strptime(x, "%H:%M") for x in (st.night_start, st.night_end))
        hours = ((end - start).total_seconds() / 3600) % 24 - 10 / 60  # arrêt 10 min avant la fin
        print(describe_scans(State("data/state.json").files, args.pages_par_heure, hours, args.profondeur))
    elif args.cmd == "relire-ocr":
        from .ingest import mark_for_reocr

        svc = get_services()
        n = mark_for_reocr(State("data/state.json"), svc.store, args.dossier)
        print(f"{n} PDF avec des pages scannées seront relus à la prochaine indexation "
              f"(modèle d'OCR : {svc.s.vlm_model or 'non configuré'}).")
    elif args.cmd == "banc-essai":
        sys.exit(cmd_banc(args.paths, args.fichiers, args.verite, not args.sans_relecture))
    elif args.cmd == "qualite":
        sys.exit(cmd_qualite(args.fichier, args.domaine, args.id, args.juge, args.tout))
    elif args.cmd == "media-test":
        sys.exit(cmd_media_test(args.path, args.images))
    elif args.cmd == "retours":
        sys.exit(cmd_retours(args.jours, args.fichier, args.modele, args.deposer))
    elif args.cmd == "contradictions":
        import json as _json

        svc = get_services()
        for c in (svc.facts.contradictions() if svc.facts else []):
            print(f"- {c['entity']} — {c['attribute']} ({c['kind']}, depuis {c['first_seen'][:10]})")
            for d in _json.loads(c["detail"]):
                print(f"    {d['valeur']}{' [fiche]' if d['officielle'] else ''} : {'; '.join(d['sources'])}")


if __name__ == "__main__":
    main()
