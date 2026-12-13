#!/usr/bin/env bash
# Sauvegarde d'Open WebUI (IA-Station) : base webui.db copiée à chaud, fichiers envoyés, réglages owui.env.
#
#   sudo bash sauvegarde-openwebui.sh
#
# Réglages : CONTENEUR (défaut open-webui), ENV_FILE (défaut ~/owui.env de l'utilisateur qui lance sudo),
#            DEST (défaut /opt/sauvegardes/open-webui), GARDER (14), COPIE (destination rsync, vide : aucune).
# Restauration : arrêter le conteneur, vider le volume, y extraire data.tar.gz, remettre owui.env, redémarrer.
set -euo pipefail
CONTENEUR=${CONTENEUR:-open-webui}
ENV_FILE=${ENV_FILE:-$(getent passwd "${SUDO_USER:-$USER}" | cut -d: -f6)/owui.env}
DEST=${DEST:-/opt/sauvegardes/open-webui}
GARDER=${GARDER:-14}
COPIE=${COPIE:-}
umask 077

vol=$(docker inspect "$CONTENEUR" -f '{{range .Mounts}}{{if eq .Destination "/app/backend/data"}}{{.Source}}{{end}}{{end}}')
[ -d "$vol" ] || { echo "volume /app/backend/data de $CONTENEUR introuvable" >&2; exit 1; }
jour=$(date +%F_%H%M)
mkdir -p "$DEST"; chmod 700 "$DEST"
tmp="$DEST/.en-cours-$jour"; rm -rf "$tmp"; mkdir -p "$tmp"
trap 'rm -rf "$tmp"' EXIT

echo "• webui.db (copie cohérente, conteneur en marche)"
docker exec "$CONTENEUR" python -c "import sqlite3; s=sqlite3.connect('file:/app/backend/data/webui.db?mode=ro', uri=True); d=sqlite3.connect('/tmp/webui-sauvegarde.db'); s.backup(d); d.close()"
docker cp "$CONTENEUR":/tmp/webui-sauvegarde.db "$tmp/webui.db"
docker exec "$CONTENEUR" rm -f /tmp/webui-sauvegarde.db
python3 -c 'import sqlite3,sys; r=sqlite3.connect(sys.argv[1]).execute("pragma integrity_check").fetchone()[0]; print("  intégrité :", r); sys.exit(r!="ok")' "$tmp/webui.db"

echo "• Fichiers du volume ($vol), sans la base ni le cache"
tar -czf "$tmp/data.tar.gz" -C "$vol" --exclude='./webui.db*' --exclude='./cache' .
[ -f "$ENV_FILE" ] && cp "$ENV_FILE" "$tmp/owui.env" || echo "  (owui.env absent : $ENV_FILE)"
(cd "$tmp" && sha256sum ./* > SHA256SUMS)
mv "$tmp" "$DEST/$jour"; trap - EXIT
echo "Sauvegarde : $DEST/$jour ($(du -sh "$DEST/$jour" | cut -f1))"

ls -1d "$DEST"/20??-??-??_???? 2>/dev/null | sort | head -n -"$GARDER" | xargs -r rm -rf
[ -z "$COPIE" ] || rsync -a --delete --include="/20??-??-??_????/***" --exclude="*" "$DEST"/ "$COPIE"/
