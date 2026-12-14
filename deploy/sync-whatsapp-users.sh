#!/usr/bin/env bash
# Relie les comptes « fantômes » du pont WhatsApp (@whatsapp_…) aux comptes Nextcloud, pour qu'Atlas
# réponde à une personne qui lui écrit depuis WhatsApp avec ses propres droits.
#
# 1. Lit dans la base du pont (mautrix-whatsapp, table whatsmeow_lid_map, lecture seule) le numéro
#    vérifié par WhatsApp derrière chaque identifiant interne « lid-… ».
# 2. `pbkb whatsapp-comptes` compare ces numéros au téléphone des fiches Nextcloud (annuaire AD) :
#    un numéro porté par un seul compte → correspondance ; plusieurs comptes → ignoré.
# 3. Écrit config/matrix_users.whatsapp.yaml, relu par le bot sans redémarrage.
#
# À lancer depuis le dossier mindnc (sur AIServer), par exemple chaque nuit :
#   15 6 * * * root cd /opt/docker/mindnc && WA_DB_SQLITE=/chemin/sur/l/hote/mautrix-whatsapp.db deploy/sync-whatsapp-users.sh
#
# Base du pont, au choix :
#   - SQLite (type sqlite3-fk-wal) : WA_DB_SQLITE = chemin du fichier .db sur l'hôte (ouvert en lecture seule)
#   - PostgreSQL : WA_DB_CONTAINER (conteneur) + WA_DB_NAME (base), WA_DB_USER ($POSTGRES_USER du conteneur)
# Autre variable : WA_PREFIXE (whatsapp_).
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -z "${WA_DB_SQLITE:-}" && ( -z "${WA_DB_CONTAINER:-}" || -z "${WA_DB_NAME:-}" ) ]]; then
  echo "Indiquez WA_DB_SQLITE (fichier SQLite du pont) ou WA_DB_CONTAINER et WA_DB_NAME (PostgreSQL)." >&2
  exit 2
fi
OUT=config/matrix_users.whatsapp.yaml
LIDS=$(mktemp)
TMP=$(mktemp "$OUT.XXXXXX")
trap 'rm -f "$LIDS" "$TMP"' EXIT

if [[ -n "${WA_DB_SQLITE:-}" ]]; then
  [[ -f "$WA_DB_SQLITE" ]] || { echo "Fichier introuvable : $WA_DB_SQLITE" >&2; exit 2; }
  python3 - "$WA_DB_SQLITE" > "$LIDS" <<'PY'
import json, sqlite3, sys
from urllib.parse import quote
con = sqlite3.connect(f"file:{quote(sys.argv[1])}?mode=ro", uri=True)
print(json.dumps(dict(con.execute("SELECT lid, pn FROM whatsmeow_lid_map"))))
PY
else
  docker exec -e DB="$WA_DB_NAME" -e DBU="${WA_DB_USER:-}" "$WA_DB_CONTAINER" sh -c \
    'psql -X -v ON_ERROR_STOP=1 -U "${DBU:-$POSTGRES_USER}" -d "$DB" -tA -c "
       SELECT coalesce(json_object_agg(lid, pn), '"'"'{}'"'"') FROM whatsmeow_lid_map"' > "$LIDS"
fi

docker compose run --rm -T --no-deps bot \
  pbkb whatsapp-comptes --lid-map - --prefixe "${WA_PREFIXE:-whatsapp_}" < "$LIDS" > "$TMP"

chmod 644 "$TMP"
mv -f "$TMP" "$OUT"
trap 'rm -f "$LIDS"' EXIT
echo "$OUT : $(grep -vc '^#' "$OUT") correspondance(s)."
