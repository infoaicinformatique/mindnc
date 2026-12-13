"""Volume des pages scannées en attente d'OCR, lu dans l'état de l'indexation (sans rien télécharger).

Sert à décider d'activer l'OCR et à prévoir combien de nuits il faudra : chaque PDF indexé garde
le nombre de ses pages scannées non lues (« skipped »).
"""

from __future__ import annotations

from collections import defaultdict


def _folder(path: str, depth: int) -> str:
    parts = [p for p in path.strip("/").split("/")[:-1] if p]
    return "/" + "/".join(parts[:depth]) if parts else "/"


def pending_scans(files: dict[str, dict], depth: int = 2) -> dict:
    """Pages scannées non lues, par dossier (les `depth` premiers niveaux)."""
    by_folder: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [fichiers, pages]
    pages = n_files = only_scans = unknown = done = 0
    for info in files.values():
        if info.get("kind") != "pdf":
            continue
        done += info.get("ocr_pages", 0) or 0
        if "skipped" not in info:
            unknown += 1  # indexé avant le suivi des pages scannées : contrôlé à l'activation
            continue
        n = info.get("skipped", 0) or 0
        if n <= 0:
            continue
        n_files += 1
        pages += n
        if not info.get("chunks"):
            only_scans += 1  # PDF entièrement scanné : aujourd'hui introuvable dans la base
        row = by_folder[_folder(info.get("path", ""), depth)]
        row[0] += 1
        row[1] += n
    return {"files": n_files, "pages": pages, "only_scans": only_scans, "unknown": unknown,
            "ocr_done": done, "by_folder": sorted(by_folder.items(), key=lambda kv: -kv[1][1])}


def describe(files: dict[str, dict], pages_per_hour: int, night_hours: float, depth: int = 2,
             top: int = 15) -> str:
    r = pending_scans(files, depth)
    lines = [f"Pages scannées non lues : {r['pages']} dans {r['files']} PDF "
             f"(dont {r['only_scans']} PDF entièrement scannés, aujourd'hui introuvables dans la base)."]
    if r["ocr_done"]:
        lines.append(f"Pages déjà lues par l'OCR : {r['ocr_done']}.")
    if r["unknown"]:
        lines.append(f"{r['unknown']} PDF indexés avant le suivi des scans : contrôlés à l'activation de l'OCR.")
    if r["pages"] and pages_per_hour > 0:
        hours = r["pages"] / pages_per_hour
        nights = max(1, -(-hours // night_hours)) if night_hours > 0 else 0
        lines.append(f"Estimation à {pages_per_hour} pages/heure : {hours:.1f} h d'OCR, soit {int(nights)} nuit(s) "
                     f"de {night_hours:g} h (hors relevé des valeurs).")
    if r["by_folder"]:
        lines.append("")
        lines.append("| Dossier | PDF | Pages scannées |")
        lines.append("|---|---:|---:|")
        for folder, (nf, np_) in r["by_folder"][:top]:
            lines.append(f"| {folder} | {nf} | {np_} |")
        rest = r["by_folder"][top:]
        if rest:
            lines.append(f"| … {len(rest)} autres dossiers | {sum(x[1][0] for x in rest)} | "
                         f"{sum(x[1][1] for x in rest)} |")
    return "\n".join(lines)
