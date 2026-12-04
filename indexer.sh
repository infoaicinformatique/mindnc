#!/usr/bin/env bash
# Indexation immédiate de la base Atlas, en arrière-plan (survit à la fermeture du SSH).
#   ./indexer.sh          lance (ou relance) l'indexation
#   ./indexer.sh etat     affiche la progression et les erreurs récentes
#   ./indexer.sh arreter  arrête l'indexation (reprise possible plus tard)
#   ./indexer.sh fin      remet le worker de nuit (une fois l'indexation terminée)
# Ne touche qu'au worker et au conteneur mindnc-ingest (ni bot, ni API, ni autres services).
set -u
cd "$(dirname "$(readlink -f "$0")")" || exit 1
NOM=mindnc-ingest

etat() {
  docker ps --filter name=$NOM --format "{{.Names}} : {{.Status}}" | grep . || echo "$NOM : arrêtée ou terminée"
  python3 -c "import json; s=json.load(open('data/app/ingest_status.json')); print('progression :', s['done'], '/', s['total'], 'fichiers | indexés', s['indexed'], '| erreurs', s['errors'])" 2>/dev/null
  if docker ps -a --format '{{.Names}}' | grep -qx $NOM; then
    L=$(docker logs --since 15m $NOM 2>&1)
    echo "15 dernières minutes : $(grep -c 'indexé ' <<<"$L") indexés, $(grep -c 'aistation.*200 OK' <<<"$L") appels IA-Station OK, $(grep -c 'ERROR pbkb.ingest' <<<"$L") échecs, $(grep -c 'Timeout' <<<"$L") délais dépassés"
    echo "--- dernières lignes utiles"
    docker logs --tail 200 $NOM 2>&1 | grep -E "aistation|indexé|ERROR|Timeout|terminée" | tail -10
  fi
}

case "${1:-lancer}" in
  lancer)
    echo "1. Suppression de l'ancienne indexation (si elle existe)"
    docker stop $NOM >/dev/null 2>&1; docker rm $NOM >/dev/null 2>&1
    echo "2. Arrêt du worker de nuit"
    docker compose stop worker || exit 1
    echo "3. Lancement de l'indexation en arrière-plan"
    docker compose run -d --rm --no-deps --name $NOM worker pbkb ingest >/dev/null || exit 1
    echo "4. Attente d'une minute…"
    sleep 60
    etat
    echo
    echo "Vous pouvez fermer le SSH. Suivi : ./indexer.sh etat   Arrêt : ./indexer.sh arreter"
    echo "Quand elle est terminée : ./indexer.sh fin (remet le worker de nuit)"
    ;;
  etat) etat ;;
  arreter) docker stop $NOM && echo "Indexation arrêtée (elle reprendra là où elle en était)." ;;
  fin)
    if docker ps --format '{{.Names}}' | grep -qx $NOM; then echo "L'indexation tourne encore : attendez qu'elle finisse ou faites ./indexer.sh arreter"; exit 1; fi
    docker compose up -d --no-deps worker && echo "Worker de nuit relancé (créneau de nuit)."
    ;;
  *) echo "Usage : $0 [lancer|etat|arreter|fin]"; exit 1 ;;
esac
