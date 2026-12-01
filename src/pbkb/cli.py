"""Ligne de commande : pbkb serve | bot | ingest | night | ask | mcp-token | check."""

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


def build_processors(svc) -> Processors:
    s = svc.s
    return Processors(
        ocr=svc.vlm.ocr_image if svc.vlm and s.vlm_for("ocr") else None,
        vision=svc.vlm.describe_image if svc.vlm and s.vlm_for("plans") else None,
        video_vision=svc.video_vlm.describe_image if svc.video_vision_enabled() else None,
        videos=svc.video_vision_enabled(),
        transcribe=(lambda audio, name: svc.asr.transcribe(audio, name, s.asr_language)) if svc.asr else None,
        dwg_cmd=s.dwg_converter_cmd, chunk_size=s.chunk_size, overlap=s.chunk_overlap,
        min_native_chars=s.min_native_chars, dpi=s.ocr_dpi, cad_dpi=s.cad_render_dpi,
        segment_seconds=s.audio_segment_seconds, frame_every=s.video_frame_every,
        max_frames=s.video_max_frames, max_file_mb=s.max_file_mb,
        fiche_dirs=s._list(s.fiche_dirs), facts=svc.fact_engine(),
    )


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


def cmd_ingest(deadline: float | None = None, morning_summary: bool = False) -> int:
    svc = get_services()
    s = svc.s
    proc = build_processors(svc)
    from .index_status import StatusWriter

    rep = run_ingest(svc.nc, svc.store, svc.embedder, svc.acl(), State("data/state.json"), s.roots, proc, deadline,
                     status=StatusWriter("data/ingest_status.json"))
    logging.info("Indexation terminée : %s", rep.summary())
    for e in rep.errors:
        logging.error("  %s", e)
    if morning_summary and svc.facts is not None:
        publish_summary(svc, rep.summary(), rep.resolved_contradictions)
    return 1 if rep.errors else 0


def publish_summary(svc, ingest_summary: str, resolved: int) -> None:
    """Écrit le résumé du matin (le bot Matrix le publie), et le dépose dans Nextcloud si configuré."""
    from .summary import build_summary, write_summary

    s = svc.s
    allowed = set(s._list(s.summary_groups)) or None
    text = build_summary(svc.facts, ingest_summary, resolved, allowed)
    path = write_summary(text, s.summary_dir)
    svc.facts.mark_reported()
    logging.info("Résumé du matin écrit : %s", path)
    if s.summary_nextcloud_dir:
        try:
            svc.nc.upload(f"{s.summary_nextcloud_dir.rstrip('/')}/{path.name}", text.encode())
        except Exception:
            logging.exception("Dépôt du résumé dans Nextcloud en échec")


def cmd_night() -> None:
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
        try:
            # marge de 10 min pour relever les contradictions et écrire le résumé avant la fin du créneau
            cmd_ingest(deadline=b.timestamp() - 600, morning_summary=True)
        except Exception:
            logging.exception("Indexation de nuit en échec")
        time.sleep(max(60, (b - dt.datetime.now(tz)).total_seconds()))


def cmd_mcp_token(name: str, groups: list[str]) -> None:
    from .mcp_server import new_token

    tok, digest = new_token()
    print(f"Jeton à donner au client (affiché une seule fois) :\n  {tok}\n")
    print(f"À ajouter dans {get_settings().mcp_tokens_file} :\n")
    print(f"  - name: {name}\n    sha256: \"{digest}\"\n    groups: [{', '.join(groups)}]")


def _fail(msg: str):
    raise RuntimeError(msg)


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
    step("Qdrant", lambda: f"collection présente : {svc.store.exists()}")
    step("Embeddings", lambda: f"dimension {len(svc.embedder.embed(['test'])[0])}")
    step("LLM", lambda: svc.llm.chat([{'role': 'user', 'content': 'Réponds juste OK.'}], max_tokens=10))
    step("Matrix", lambda: f"{svc.s.matrix_user_id} via {svc.s.matrix_homeserver} — "
                           + httpx.get(svc.s.matrix_homeserver.rstrip("/") + "/_matrix/client/versions",
                                       timeout=10).json()["versions"][-1])
    step("OCR et vision", lambda: svc.vlm.model if svc.vlm else "désactivé (PBKB_VLM_MODEL vide)")
    step("Valeurs et contradictions", lambda: f"{svc.s.facts_db} (modèle {svc.reasoner.model})"
         if svc.facts else "désactivé")
    step("Claude (questions complexes)", lambda: f"{svc.s.claude_model}, extraits exclus : "
         f"{svc.s.claude_excluded_paths or '—'} / groupes {svc.s.claude_excluded_groups or '—'}"
         if svc.s.claude_enabled else "désactivé (PBKB_CLAUDE_ENABLED=false)")
    step("Transcription", lambda: svc.asr.model if svc.asr else "désactivée (PBKB_ASR_MODEL vide)")
    step("Images des vidéos", lambda: svc.video_vlm.model if svc.video_vision_enabled()
         else "désactivées (PBKB_VIDEO_VLM_MODEL vide et « videos » absent de PBKB_VLM_USES)")
    step("ffmpeg", lambda: shutil.which("ffmpeg") or _fail("introuvable"))
    dwg_bin = svc.s.dwg_converter_cmd.split()[0]
    step("Convertisseur DWG", lambda: shutil.which(dwg_bin) or _fail(f"introuvable : {dwg_bin}"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="pbkb", description="Base de connaissances IA Palm Beach")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="serveur MCP (Hermes Agent)")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8080)
    sub.add_parser("bot", help="bot Matrix Hermès (chat PBCAN)")
    sub.add_parser("ingest", help="indexation immédiate (sans limite horaire)")
    sub.add_parser("night", help="indexation automatique dans le créneau de nuit")
    a = sub.add_parser("ask", help="poser une question en ligne de commande")
    a.add_argument("question")
    a.add_argument("--user", required=True, help="identifiant Nextcloud dont on applique les droits")
    t = sub.add_parser("mcp-token", help="créer un jeton MCP (ex. pour Hermes Agent)")
    t.add_argument("--name", required=True)
    t.add_argument("--groups", required=True, help="groupes séparés par des virgules")
    sub.add_parser("check", help="vérifier la configuration")
    fb = sub.add_parser("fiche-brouillon", help="brouillon de fiche Markdown d'un équipement, à partir des valeurs relevées")
    fb.add_argument("equipement")
    fb.add_argument("--deposer", action="store_true", help="déposer le brouillon dans <fiches>/_Brouillons sur Nextcloud")
    sub.add_parser("contradictions", help="lister les contradictions ouvertes")
    mt = sub.add_parser("media-test", help="tester la transcription et la vision sur une vidéo (sans indexer)")
    mt.add_argument("path", help="chemin Nextcloud de la vidéo ou de l'audio")
    mt.add_argument("--images", type=int, default=0, help="nombre maximal d'images décrites (défaut : réglage)")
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
    elif args.cmd == "ask":
        svc = get_services()
        print(svc.ask(args.question, svc.groups_for_user(args.user)).text)
    elif args.cmd == "mcp-token":
        cmd_mcp_token(args.name, [g.strip() for g in args.groups.split(",") if g.strip()])
    elif args.cmd == "check":
        sys.exit(cmd_check())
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
    elif args.cmd == "media-test":
        sys.exit(cmd_media_test(args.path, args.images))
    elif args.cmd == "contradictions":
        import json as _json

        svc = get_services()
        for c in (svc.facts.contradictions() if svc.facts else []):
            print(f"- {c['entity']} — {c['attribute']} ({c['kind']}, depuis {c['first_seen'][:10]})")
            for d in _json.loads(c["detail"]):
                print(f"    {d['valeur']}{' [fiche]' if d['officielle'] else ''} : {'; '.join(d['sources'])}")


if __name__ == "__main__":
    main()
