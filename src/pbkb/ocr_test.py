"""Comparatif d'OCR sur de vraies pages scannées (« pbkb ocr-test »).

Chaque modèle lit les mêmes pages ; le rapport donne, par modèle : vitesse, jetons consommés,
coût estimé (si un tarif est fourni) et, si des textes de référence existent, l'exactitude et
la part des valeurs critiques (adresses IP, références) retrouvées. Rien n'est indexé.

Modèles : « libellé=modèle » (serveur de vision configuré, PBKB_VLM_*) ou
« libellé=modèle@https://serveur/v1 » (autre serveur compatible OpenAI). La clé d'un autre serveur
est lue dans la variable PBKB_OCRTEST_KEY_<LIBELLÉ> (jamais sur la ligne de commande), et ses
paramètres éventuels dans PBKB_OCRTEST_EXTRA_<LIBELLÉ> (JSON, ex. {"reasoning_effort": "low"})."""

from __future__ import annotations

import datetime as dt
import difflib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .models import OpenAICompat

IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
CODE_RE = re.compile(r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9][A-Z0-9-]{3,}\b")


@dataclass
class SamplePage:
    id: str
    source: str
    number: int
    png: bytes


@dataclass
class ModelResult:
    label: str
    model: str
    texts: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


def safe_id(name: str, number: int) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", Path(name).stem).strip("_")[:60] + f"_p{number}"


def parse_models(specs: list[str], vlm_base: str, vlm_key: str, vlm_extra: dict,
                 env: dict | None = None, verify=True,
                 image_limits: dict | None = None) -> list[tuple[str, OpenAICompat]]:
    env = os.environ if env is None else env
    limits = image_limits or {}
    out = []
    for spec in specs:
        if "=" not in spec:
            raise ValueError(f"modèle mal décrit : {spec!r} (attendu libellé=modèle ou libellé=modèle@url)")
        label, rest = spec.split("=", 1)
        label = label.strip()
        model, _, url = rest.partition("@")
        if url:
            key = env.get(f"PBKB_OCRTEST_KEY_{label.upper()}", "")
            if not key:
                raise ValueError(f"clé manquante : définir PBKB_OCRTEST_KEY_{label.upper()}")
            extra = json.loads(env.get(f"PBKB_OCRTEST_EXTRA_{label.upper()}", "") or "{}")
            client = OpenAICompat(url, key, model.strip(), timeout=300, max_tokens=4096, extra=extra,
                                  verify=verify, **limits)
        else:
            client = OpenAICompat(vlm_base, vlm_key, model.strip(), timeout=300, max_tokens=4096, extra=vlm_extra,
                                  verify=verify, **limits)
        out.append((label, client))
    return out


def parse_prices(specs: list[str]) -> dict[str, tuple[float, float]]:
    """« libellé=entrée/sortie » en $ par million de jetons, ex. gemini=1.2/6."""
    prices = {}
    for spec in specs:
        label, _, val = spec.partition("=")
        p_in, _, p_out = val.partition("/")
        prices[label.strip()] = (float(p_in), float(p_out or 0))
    return prices


def collect_pages(nc, paths: list[str], n: int, min_native_chars: int, dpi: int,
                  per_file: int = 3) -> list[SamplePage]:
    """Pages scannées (peu ou pas de texte natif), au plus `per_file` par PDF pour varier."""
    import pymupdf

    files: list[str] = []
    for p in paths:
        if p.lower().endswith(".pdf"):
            files.append(p)
        else:
            files.extend(sorted(f.path for f in nc.walk(p) if f.path.lower().endswith(".pdf")))
    pages: list[SamplePage] = []
    for path in files:
        if len(pages) >= n:
            break
        with tempfile.TemporaryDirectory(prefix="pbkb-ocrtest-") as tmp:
            local = Path(tmp) / Path(path).name
            nc.download_to(path, local)
            taken = 0
            with pymupdf.open(local) as doc:
                for i, page in enumerate(doc, start=1):
                    if len(page.get_text("text").strip()) >= min_native_chars:
                        continue
                    pages.append(SamplePage(safe_id(Path(path).name, i), path, i,
                                          page.get_pixmap(dpi=dpi).tobytes("png")))
                    taken += 1
                    if taken >= per_file or len(pages) >= n:
                        break
    return pages


def run_models(pages: list[SamplePage], models: list[tuple[str, OpenAICompat]], progress=print) -> list[ModelResult]:
    results = []
    for label, client in models:
        res = ModelResult(label, client.model)
        before = dict(client.usage)
        for pg in pages:
            t0 = time.monotonic()
            try:
                res.texts[pg.id] = client.ocr_image(pg.png).strip()
            except Exception as e:  # un échec n'arrête pas le comparatif
                res.errors[pg.id] = f"{type(e).__name__}: {e}"[:200]
            res.seconds += time.monotonic() - t0
            progress(f"  {label} : {pg.id} ({time.monotonic() - t0:.1f} s)")
        res.tokens_in = client.usage["input"] - before["input"]
        res.tokens_out = client.usage["output"] - before["output"]
        results.append(res)
    return results


def _norm(text: str) -> str:
    return " ".join(text.split())


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm(a), _norm(b), autojunk=False).ratio()


def critical_values(text: str) -> set[str]:
    return set(IP_RE.findall(text)) | set(CODE_RE.findall(text.upper()))


def load_references(directory: str | None, pages: list[SamplePage]) -> dict[str, str]:
    if not directory:
        return {}
    d = Path(directory)
    return {pg.id: (d / f"{pg.id}.txt").read_text(encoding="utf-8")
            for pg in pages if (d / f"{pg.id}.txt").exists()}


def summarize(pages: list[SamplePage], results: list[ModelResult], prices: dict[str, tuple[float, float]],
              refs: dict[str, str], total_pages: int) -> list[dict]:
    rows = []
    first = results[0] if results else None
    for r in results:
        ok = [p.id for p in pages if p.id in r.texts]
        n = max(1, len(ok))
        row = {"modèle": f"{r.label} ({r.model})", "pages lues": f"{len(ok)}/{len(pages)}",
               "s/page": round(r.seconds / max(1, len(pages)), 1),
               "jetons entrée/page": round(r.tokens_in / n) if r.tokens_in else "—",
               "jetons sortie/page": round(r.tokens_out / n) if r.tokens_out else "—"}
        if r.label in prices and (r.tokens_in or r.tokens_out):
            p_in, p_out = prices[r.label]
            per_page = (r.tokens_in * p_in + r.tokens_out * p_out) / 1e6 / n
            row["coût/page ($)"] = round(per_page, 4)
            row[f"coût {total_pages} pages ($)"] = round(per_page * total_pages, 1)
        common = [i for i in ok if i in refs]
        if common:
            row["exactitude"] = f"{100 * sum(similarity(r.texts[i], refs[i]) for i in common) / len(common):.1f} %"
            want = set().union(*(critical_values(refs[i]) for i in common))
            got = set().union(*(critical_values(r.texts[i]) for i in common))
            row["valeurs critiques"] = f"{len(want & got)}/{len(want)}" if want else "—"
        elif first is not None and r is not first:
            both = [i for i in ok if i in first.texts]
            if both:
                row[f"accord avec {first.label}"] = f"{100 * sum(similarity(r.texts[i], first.texts[i]) for i in both) / len(both):.1f} %"
        rows.append(row)
    return rows


def markdown_table(rows: list[dict]) -> str:
    cols: list[str] = []
    for r in rows:
        cols += [c for c in r if c not in cols]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(str(r.get(c, "")) for c in cols) + " |" for r in rows]
    return "\n".join(lines)


def write_report(out_dir: Path, pages: list[SamplePage], results: list[ModelResult], rows: list[dict]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir.chmod(0o700)
    (out_dir / "pages.txt").write_text("\n".join(f"{p.id}\t{p.source}\tp. {p.number}" for p in pages) + "\n",
                                       encoding="utf-8")
    for r in results:
        d = out_dir / re.sub(r"[^A-Za-z0-9_-]+", "_", r.label)
        d.mkdir(exist_ok=True)
        for pid, text in r.texts.items():
            (d / f"{pid}.txt").write_text(text, encoding="utf-8")
        for pid, err in r.errors.items():
            (d / f"{pid}.erreur.txt").write_text(err, encoding="utf-8")
    report = out_dir / "rapport.md"
    report.write_text(f"# Comparatif OCR — {dt.datetime.now():%d/%m/%Y %H:%M}\n\n{markdown_table(rows)}\n\n"
                      f"Pages testées : voir pages.txt. Textes lus : un dossier par modèle.\n", encoding="utf-8")
    return report
