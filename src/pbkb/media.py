"""Vidéos et audios : transcription horodatée + analyse d'images clés.

- Audio extrait par ffmpeg (16 kHz mono), découpé en tronçons, transcrit par un endpoint
  compatible OpenAI ``/audio/transcriptions`` (Whisper ou Voxtral servis par vLLM).
- Vidéo : une image toutes les N secondes, images quasi identiques écartées, chaque image
  retenue décrite par le modèle de vision.
- Chaque passage est citable par son horodatage (« 02:15–03:10 »).
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .extract import Page

log = logging.getLogger("pbkb.media")

VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".wmv")
AUDIO_EXT = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma")

FRAME_PROMPT = (
    "Image extraite d'une vidéo technique du Palm Beach (Cannes), à {ts}. Décris factuellement ce "
    "qu'on voit : local, équipements, marques et références lisibles, étiquettes, écrans, câblage, "
    "texte affiché. Recopie exactement ce qui est lisible. N'invente rien. Réponds en français."
)


class DeadlineReached(Exception):
    """Fin du créneau de nuit atteinte en cours de fichier : il sera repris la nuit suivante."""


def ts(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _run(args: list[str], timeout: int = 3600) -> subprocess.CompletedProcess:
    res = subprocess.run(args, capture_output=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"{args[0]} en échec : {res.stderr.decode(errors='replace')[-400:]}")
    return res


def probe(path: Path) -> tuple[float, bool, bool]:
    """(durée en s, a une piste vidéo, a une piste audio)."""
    out = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,disposition",
                "-of", "json", str(path)], 120).stdout
    info = json.loads(out)
    streams = info.get("streams", [])
    video = any(s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
                for s in streams)
    audio = any(s.get("codec_type") == "audio" for s in streams)
    return float(info.get("format", {}).get("duration") or 0), video, audio


def audio_segments(path: Path, out_dir: Path, seconds: int) -> list[tuple[float, Path]]:
    """Découpe l'audio en tronçons WAV 16 kHz mono de `seconds` secondes."""
    pattern = out_dir / "seg%05d.wav"
    _run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
          "-f", "segment", "-segment_time", str(seconds), "-reset_timestamps", "1", str(pattern)])
    segs = sorted(out_dir.glob("seg*.wav"))
    return [(i * seconds, p) for i, p in enumerate(segs)]


@dataclass
class Sentence:
    start: float
    end: float
    text: str


def transcribe_file(path: Path, transcribe: Callable[[bytes, str], dict], seconds: int,
                    deadline_check: Callable[[], None] = lambda: None) -> list[Sentence]:
    out: list[Sentence] = []
    with tempfile.TemporaryDirectory() as tmp:
        for offset, seg in audio_segments(path, Path(tmp), seconds):
            deadline_check()
            res = transcribe(seg.read_bytes(), seg.name)
            if res.get("segments"):
                for s in res["segments"]:
                    if (s.get("text") or "").strip():
                        out.append(Sentence(offset + float(s.get("start", 0)), offset + float(s.get("end", 0)),
                                            s["text"].strip()))
            elif (res.get("text") or "").strip():  # endpoint sans horodatage fin
                out.append(Sentence(offset, offset + seconds, res["text"].strip()))
    return out


def group_sentences(sentences: list[Sentence], window: float = 60.0) -> list[tuple[float, float, str]]:
    """Regroupe la transcription en passages d'environ `window` secondes (unités citables)."""
    groups: list[tuple[float, float, str]] = []
    cur: list[Sentence] = []
    for s in sentences:
        if cur and s.end - cur[0].start > window:
            groups.append((cur[0].start, cur[-1].end, " ".join(x.text for x in cur)))
            cur = []
        cur.append(s)
    if cur:
        groups.append((cur[0].start, cur[-1].end, " ".join(x.text for x in cur)))
    return groups


def _gray_signature(png: bytes) -> bytes:
    import pymupdf

    pix = pymupdf.Pixmap(png)
    small = pymupdf.Pixmap(pymupdf.csGRAY, pix) if pix.n > 1 else pix
    small.shrink(4)  # ÷16 en largeur et hauteur
    return bytes(small.samples)


def _distance(a: bytes, b: bytes) -> float:
    if len(a) != len(b) or not a:
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def keyframes(path: Path, out_dir: Path, every: int, max_frames: int, min_change: float = 8.0
              ) -> list[tuple[float, bytes]]:
    """Une image toutes les `every` secondes, en écartant celles presque identiques à la précédente."""
    _run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf", f"fps=1/{every},scale='min(1280,iw)':-2",
          "-frames:v", str(max_frames * 4), str(out_dir / "f%05d.png")])
    kept: list[tuple[float, bytes]] = []
    last = None
    for i, f in enumerate(sorted(out_dir.glob("f*.png"))):
        png = f.read_bytes()
        sig = _gray_signature(png)
        if last is None or _distance(sig, last) >= min_change:
            kept.append((i * every + every / 2, png))  # fps=1/N prend l'image au milieu de l'intervalle
            last = sig
        if len(kept) >= max_frames:
            break
    return kept


def extract_media(path: Path, transcribe: Callable[[bytes, str], dict] | None,
                  vision: Callable[[bytes, str], str] | None, segment_seconds: int = 600,
                  frame_every: int = 30, max_frames: int = 40,
                  deadline_check: Callable[[], None] = lambda: None, workers: int = 1) -> list[Page]:
    duration, has_video, has_audio = probe(path)
    pages: list[Page] = []
    n = 0
    if has_audio and transcribe is not None:
        for start, end, text in group_sentences(transcribe_file(path, transcribe, segment_seconds, deadline_check)):
            n += 1
            pages.append(Page(n, f"Transcription {ts(start)}–{ts(end)} :\n{text}", "transcript",
                              f"{ts(start)}–{ts(end)}"))
    if has_video and vision is not None:
        from .parallel import Failed, pmap

        with tempfile.TemporaryDirectory() as tmp:
            frames = list(keyframes(path, Path(tmp), frame_every, max_frames))
        deadline_check()
        descs = pmap(lambda f: vision(f[1], FRAME_PROMPT.format(ts=ts(f[0]))).strip(), frames, workers)
        for (t, _), desc in zip(frames, descs):
            if isinstance(desc, Failed):
                log.error("vision en échec sur %s à %s : %s", path.name, ts(t), desc.error)
                continue
            if desc:
                n += 1
                pages.append(Page(n, f"Image à {ts(t)} :\n{desc}", "vision", f"image à {ts(t)}"))
    if not pages:
        log.warning("%s : rien d'exploitable (durée %s, vidéo=%s, audio=%s, transcription=%s, vision=%s)",
                    path.name, ts(duration), has_video, has_audio, transcribe is not None, vision is not None)
    return pages
