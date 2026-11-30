#!/usr/bin/env bash
# Relève dans Synapse la correspondance compte Matrix → identifiant Nextcloud et l'écrit dans
# config/matrix_users.synapse.yaml (lu par le bot, sans redémarrage).
#
# Pour les comptes créés par la connexion Nextcloud (OIDC), Synapse conserve le « sub » OIDC,
# qui est l'identifiant interne Nextcloud : l'objectGUID pour les comptes AD/LDAP, alors que la
# partie locale Matrix est dérivée du nom ou de l'adresse (@prenom.nom).
#
# À lancer sur la machine qui héberge la base de Synapse (lecture seule), par exemple en cron :
#   */15 * * * * root SYNAPSE_DB_CONTAINER=pbcan-chat-postgres-1 /opt/mindnc/deploy/sync-matrix-users.sh
#
# Variables : SYNAPSE_DB_CONTAINER (obligatoire), SYNAPSE_DB_NAME (synapse),
#             SYNAPSE_DB_USER ($POSTGRES_USER du conteneur), OIDC_AUTH_PROVIDER (oidc-nextcloud).
set -euo pipefail
cd "$(dirname "$0")/.."

: "${SYNAPSE_DB_CONTAINER:?SYNAPSE_DB_CONTAINER requis (conteneur PostgreSQL de Synapse)}"
DB=${SYNAPSE_DB_NAME:-synapse}
PROVIDER=${OIDC_AUTH_PROVIDER:-oidc-nextcloud}
OUT=config/matrix_users.synapse.yaml
TMP=$(mktemp "$OUT.XXXXXX")
trap 'rm -f "$TMP"' EXIT

[[ "$PROVIDER" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "OIDC_AUTH_PROVIDER invalide" >&2; exit 2; }

# Comptes actifs liés au fournisseur OIDC ; sortie JSON (valide en YAML), une entrée par ligne.
docker exec -e DB="$DB" -e DBU="${SYNAPSE_DB_USER:-}" "$SYNAPSE_DB_CONTAINER" sh -c \
  'psql -X -v ON_ERROR_STOP=1 -U "${DBU:-$POSTGRES_USER}" -d "$DB" -tA -c "
     SELECT coalesce(json_object_agg(e.user_id, e.external_id ORDER BY e.user_id), '"'"'{}'"'"')
     FROM user_external_ids e JOIN users u ON u.name = e.user_id
     WHERE e.auth_provider = '"'"'$0'"'"' AND u.deactivated = 0"' "$PROVIDER" > "$TMP"

N=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$TMP")
if (( N == 0 )); then
  echo "Aucune correspondance trouvée (fournisseur $PROVIDER) : $OUT laissé inchangé." >&2
  exit 1
fi
chmod 644 "$TMP"
mv -f "$TMP" "$OUT"
trap - EXIT
echo "$N correspondance(s) écrite(s) dans $OUT"
