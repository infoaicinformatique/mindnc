#!/usr/bin/env bash
# Sauvegarde de la base de connaissances (AIServer) : Qdrant, .env, config/, data/app.
#
#   sudo bash deploy/sauvegarde.sh                 sauvegarde dans $DEST/AAAA-MM-JJ_HHMM (+ copie $COPIE si défini)
#   sudo bash deploy/sauvegarde.sh --verifier DIR  restauration d'essai dans un Qdrant jetable : rien en production
#
# Réglages (variables d'environnement) :
#   APP_DIR  dossier du dépôt            (défaut /opt/docker/mindnc)
#   DEST     dossier des sauvegardes     (défaut /opt/sauvegardes/mindnc)
#   GARDER   sauvegardes locales gardées (défaut 14)
#   COPIE    destination rsync hors serveur, ex. sauvegarde@nas:/volume1/sauvegardes/mindnc (vide : aucune)
#   AVEC_CACHE_OCR=1  inclure data/app/ocr_cache (gros, mais évite de refaire l'OCR après une perte)
set -euo pipefail
APP_DIR=${APP_DIR:-/opt/docker/mindnc}
DEST=${DEST:-/opt/sauvegardes/mindnc}
GARDER=${GARDER:-14}
COPIE=${COPIE:-}
QDRANT_IMAGE=${QDRANT_IMAGE:-qdrant/qdrant:v1.15.4}
umask 077
cd "$APP_DIR"
dc() { docker compose "$@"; }
aide() { dc cp deploy/sauvegarde_aide.py api:/tmp/sauvegarde_aide.py >/dev/null; dc exec -T -e AVEC_CACHE_OCR="${AVEC_CACHE_OCR:-0}" api python /tmp/sauvegarde_aide.py "$@"; }

verifier() {
  local dir=$1 nom=qdrant-verif-$$ port=16333 ok=0
  [ -f "$dir/manifeste.json" ] || { echo "manifeste.json absent de $dir" >&2; exit 1; }
  echo "• Archives et bases SQLite"
  tar -tzf "$dir/config.tar.gz" >/dev/null && tar -tzf "$dir/data-app.tar.gz" >/dev/null
  local t; t=$(mktemp -d); trap 'rm -rf "$t"; docker rm -f "$nom" >/dev/null 2>&1 || true' EXIT
  tar -xzf "$dir/data-app.tar.gz" -C "$t"
  find "$t" -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -print0 | while IFS= read -r -d '' f; do
    r=$(python3 -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("pragma integrity_check").fetchone()[0])' "$f")
    echo "  ${f#$t/} : $r"; [ "$r" = ok ]
  done
  echo "• Qdrant : restauration d'essai dans un conteneur jetable ($nom, port local $port)"
  docker run -d --name "$nom" -p 127.0.0.1:$port:6333 "$QDRANT_IMAGE" >/dev/null
  for _ in $(seq 60); do curl -sf "http://127.0.0.1:$port/readyz" >/dev/null && break; sleep 1; done
  python3 - "$dir" "$port" <<'PY' || ok=1
import json, subprocess, sys
d, port = sys.argv[1], sys.argv[2]
attendu = json.load(open(f"{d}/manifeste.json"))["qdrant"]
erreurs = 0
for col, n in attendu.items():
    subprocess.run(["curl", "-sf", "-X", "POST",
                    f"http://127.0.0.1:{port}/collections/{col}/snapshots/upload?priority=snapshot&wait=true",
                    "-F", f"snapshot=@{d}/qdrant/{col}.snapshot"], check=True, stdout=subprocess.DEVNULL)
    out = subprocess.run(["curl", "-sf", f"http://127.0.0.1:{port}/collections/{col}"], check=True,
                         capture_output=True, text=True).stdout
    lu = json.loads(out)["result"].get("points_count") or 0
    etat = "OK" if lu == n else "ÉCART"
    erreurs += lu != n
    print(f"  {col} : {lu} points restaurés / {n} attendus  {etat}")
sys.exit(1 if erreurs else 0)
PY
  [ $ok -eq 0 ] && echo "RESTAURATION D'ESSAI RÉUSSIE : $dir" || { echo "RESTAURATION D'ESSAI EN ÉCHEC : $dir" >&2; exit 1; }
}

if [ "${1:-}" = "--verifier" ]; then verifier "${2:?dossier de sauvegarde attendu}"; exit; fi

jour=$(date +%F_%H%M)
mkdir -p "$DEST"; chmod 700 "$DEST"
tmp="$DEST/.en-cours-$jour"; rm -rf "$tmp"; mkdir -p "$tmp/qdrant"
trap 'rm -rf "$tmp"' EXIT

echo "• Configuration : .env, config/, docker-compose*.yml"
tar -czf "$tmp/config.tar.gz" .env config docker-compose*.yml
echo "• data/app (bases SQLite copiées à chaud, clés de chiffrement du bot)"
aide donnees > "$tmp/data-app.tar.gz"
echo "• Qdrant"
cols=$(aide collections)
for col in $(python3 -c 'import json,sys; print(" ".join(json.loads(sys.argv[1])))' "$cols"); do
  aide instantane "$col" > "$tmp/qdrant/$col.snapshot"
  echo "  $col : $(du -h "$tmp/qdrant/$col.snapshot" | cut -f1)"
done
python3 -c 'import json,sys; json.dump({"date": sys.argv[1], "qdrant": json.loads(sys.argv[2]), "commit": sys.argv[3]}, open(sys.argv[4], "w"), indent=1)' \
  "$jour" "$cols" "$(git rev-parse --short HEAD 2>/dev/null || echo ?)" "$tmp/manifeste.json"
(cd "$tmp" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
mv "$tmp" "$DEST/$jour"; trap - EXIT
echo "Sauvegarde : $DEST/$jour ($(du -sh "$DEST/$jour" | cut -f1))"

# Rotation : on garde les $GARDER plus récentes
ls -1d "$DEST"/20??-??-??_???? 2>/dev/null | sort | head -n -"$GARDER" | xargs -r rm -rf

if [ -n "$COPIE" ]; then
  echo "• Copie hors serveur : $COPIE"
  rsync -a --delete --include="/20??-??-??_????/***" --exclude="*" "$DEST"/ "$COPIE"/
fi
