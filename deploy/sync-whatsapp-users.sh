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
#   15 6 * * * root cd /opt/docker/mindnc && WA_DB_CONTAINER=pbcan-chat-postgres-1 WA_DB_NAME=whatsapp deploy/sync-whatsapp-users.sh
#
# Variables : WA_DB_CONTAINER (obligatoire, conteneur PostgreSQL du pont), WA_DB_NAME (obligatoire),
#             WA_DB_USER ($POSTGRES_USER du conteneur), WA_PREFIXE (whatsapp_).
set -euo pipefail
cd "$(dirname "$0")/.."

: "${WA_DB_CONTAINER:?WA_DB_CONTAINER requis (conteneur PostgreSQL de la base du pont WhatsApp)}"
: "${WA_DB_NAME:?WA_DB_NAME requis (nom de la base du pont WhatsApp)}"
OUT=config/matrix_users.whatsapp.yaml
LIDS=$(mktemp)
TMP=$(mktemp "$OUT.XXXXXX")
trap 'rm -f "$LIDS" "$TMP"' EXIT

docker exec -e DB="$WA_DB_NAME" -e DBU="${WA_DB_USER:-}" "$WA_DB_CONTAINER" sh -c \
  'psql -X -v ON_ERROR_STOP=1 -U "${DBU:-$POSTGRES_USER}" -d "$DB" -tA -c "
     SELECT coalesce(json_object_agg(lid, pn), '"'"'{}'"'"') FROM whatsmeow_lid_map"' > "$LIDS"

docker compose run --rm -T --no-deps bot \
  pbkb whatsapp-comptes --lid-map - --prefixe "${WA_PREFIXE:-whatsapp_}" < "$LIDS" > "$TMP"

chmod 644 "$TMP"
mv -f "$TMP" "$OUT"
trap 'rm -f "$LIDS"' EXIT
echo "$OUT : $(grep -vc '^#' "$OUT") correspondance(s)."
