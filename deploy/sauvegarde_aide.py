"""Aide à la sauvegarde, exécutée DANS le conteneur api (accès à Qdrant et à /app/data).

Copiée et lancée par deploy/sauvegarde.sh :
  python aide.py collections            -> JSON {collection: nombre de points}
  python aide.py instantane <col>       -> instantané Qdrant de la collection, sur la sortie standard
  python aide.py donnees                -> archive tar de /app/data sur la sortie standard
                                           (bases SQLite copiées à chaud, cache OCR exclu sauf AVEC_CACHE_OCR=1)
  python aide.py restaurer <col> <fichier>  -> recharge la collection depuis un instantané (fichier vu du conteneur)
"""
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path

import httpx

Q = os.environ.get("PBKB_QDRANT_URL", "http://qdrant:6333").rstrip("/")
DATA = Path("/app/data")
SQLITE = (".db", ".sqlite", ".sqlite3")
c = httpx.Client(timeout=httpx.Timeout(30, read=3600))


def collections() -> dict[str, int]:
    noms = [x["name"] for x in c.get(f"{Q}/collections").raise_for_status().json()["result"]["collections"]]
    return {n: c.get(f"{Q}/collections/{n}").raise_for_status().json()["result"].get("points_count") or 0
            for n in noms}


def instantane(col: str) -> None:
    nom = c.post(f"{Q}/collections/{col}/snapshots", params={"wait": "true"}).raise_for_status().json()["result"]["name"]
    try:
        with c.stream("GET", f"{Q}/collections/{col}/snapshots/{nom}") as r:
            r.raise_for_status()
            for bloc in r.iter_bytes(1 << 20):
                sys.stdout.buffer.write(bloc)
        sys.stdout.buffer.flush()
    finally:  # l'instantané n'est pas dans un volume : on le retire pour ne pas remplir le conteneur
        c.delete(f"{Q}/collections/{col}/snapshots/{nom}")


def donnees() -> None:
    cache_ocr = os.environ.get("AVEC_CACHE_OCR") == "1"
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar, tempfile.TemporaryDirectory() as tmp:
        for p in sorted(DATA.rglob("*")):
            rel = p.relative_to(DATA)
            if not p.is_file() or rel.parts[0].startswith(".") or (rel.parts[0] == "ocr_cache" and not cache_ocr):
                continue
            if p.name.endswith(("-wal", "-shm", "-journal")):
                continue  # repris dans la copie cohérente de la base
            if p.suffix in SQLITE:
                copie = Path(tmp) / "copie.db"
                copie.unlink(missing_ok=True)
                src, dst = sqlite3.connect(f"file:{p}?mode=ro", uri=True), sqlite3.connect(copie)
                src.backup(dst)
                src.close(), dst.close()
                tar.add(copie, arcname=f"app/{rel}")
            else:
                tar.add(p, arcname=f"app/{rel}")


def restaurer(col: str, fichier: str) -> None:
    with open(fichier, "rb") as f:
        r = c.post(f"{Q}/collections/{col}/snapshots/upload", params={"priority": "snapshot", "wait": "true"},
                   files={"snapshot": (Path(fichier).name, f)})
    r.raise_for_status()
    print(json.dumps({col: collections().get(col)}))


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["collections"]
    if cmd == "collections":
        print(json.dumps(collections()))
    elif cmd == "instantane":
        instantane(args[0])
    elif cmd == "donnees":
        donnees()
    elif cmd == "restaurer":
        restaurer(*args)
    else:
        sys.exit(__doc__)
