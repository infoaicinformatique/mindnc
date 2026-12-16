#!/usr/bin/env bash
# Rend les cartes d'IA-Station au mode jour dès que l'indexation de nuit d'Atlas est terminée,
# sans attendre la fin du créneau (06:30). Lancé toutes les 10 min la nuit par pbkb-retour-jour.timer.
#
# Conditions : le bilan data/app/derniere_nuit.json date de cette nuit, son issue est « ok »
# (indexation terminée), et le retour n'a pas déjà été demandé cette nuit.
# Le retour passe par une clé SSH limitée à la seule commande « ia-nuit retablir » (voir LISEZMOI.md).
set -euo pipefail

DEPOT=${DEPOT:-/opt/docker/mindnc}
BILAN=$DEPOT/data/app/derniere_nuit.json
IA_STATION=${IA_STATION:-aic@aistation}
CLE=${CLE:-/root/.ssh/ia-nuit-retour}
DEBUT_NUIT=${DEBUT_NUIT:-00:30}       # même valeur que PBKB_NIGHT_START
MARQUE_DIR=$DEPOT/data/app/journal

[ -f "$BILAN" ] || exit 0
nuit=$(date +%F)
marque=$MARQUE_DIR/retour-jour-$nuit
[ -e "$marque" ] && exit 0

# Bilan de cette nuit, terminé ?
python3 - "$BILAN" "$nuit $DEBUT_NUIT" <<'PY' || exit 0
import datetime as dt, json, sys
d = json.load(open(sys.argv[1]))
debut = dt.datetime.strptime(sys.argv[2], "%Y-%m-%d %H:%M").timestamp()
sys.exit(0 if d.get("outcome") == "ok" and d.get("started", 0) >= debut - 600 else 1)
PY

echo "Indexation de nuit terminée : retour du mode jour demandé à IA-Station"
mkdir -p "$MARQUE_DIR"; touch "$marque"
# La commande est imposée par la clé côté IA-Station ; elle attend le rechargement du modèle (~5 min).
if ssh -i "$CLE" -o BatchMode=yes -o ConnectTimeout=20 "$IA_STATION" retablir; then
  echo "Mode jour rétabli"
else
  echo "Échec du retour au mode jour (les cartes reviendront à l'heure de fin)" >&2
  rm -f "$marque"; exit 1
fi
