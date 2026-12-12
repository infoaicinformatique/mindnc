#!/usr/bin/env bash
# Installation de la base de connaissances Palm Beach (mindnc) sur la VM d'Atlas.
#
#   sudo bash deploy/installer.sh            # installation ou mise à jour, depuis le dossier du dépôt
#   sudo bash deploy/installer.sh --check    # vérifications seules (aucune modification)
#
# Le script est idempotent : il ne remplace jamais un .env ni un fichier de config/ existant.
set -euo pipefail

CHECK_ONLY=false
[[ "${1:-}" == "--check" ]] && CHECK_ONLY=true

cd "$(dirname "$0")/.."
ROOT=$(pwd)
APP_UID=10001  # utilisateur des conteneurs (cf. Dockerfile)

ok()   { printf '  \033[32m✔\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; WARNINGS=$((WARNINGS + 1)); }
fail() { printf '  \033[31m✘\033[0m %s\n' "$*"; ERRORS=$((ERRORS + 1)); }
step() { printf '\n\033[1m%s\033[0m\n' "$*"; }
WARNINGS=0
ERRORS=0

# Lit une variable du .env sans l'exécuter (les valeurs peuvent contenir des espaces)
envval() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }

# Teste un endpoint compatible OpenAI (/v1/models) ; vide = non configuré
probe_models() {
  # Interroge <url>/models comme le feront les conteneurs : avec la clé du service et, en HTTPS, le
  # certificat d'IA-Station (PBKB_MODELS_CA_FILE, /app/config/… = ./config/… vu depuis la VM).
  local label=$1 url=$2 model=$3 key=${4:-} host code rc out
  if [[ -z "$model" ]]; then warn "$label : non configuré (optionnel)"; return; fi
  host=$(sed -E 's#^[a-z]+://([^/:]+).*#\1#' <<<"$url")
  # Service du docker-compose (ex. asr) : n'existe que dans le réseau des conteneurs
  if [[ "$host" != *.* ]] && grep -qE "^  ${host}:" docker-compose.yml 2>/dev/null; then
    ok "$label : service « $host » du docker-compose (vérifié au démarrage par pbkb check)"; return
  fi
  local args=(-sS --max-time 10 -o /tmp/pbkb-models.json -w '%{http_code}')
  [[ -n "$key" ]] && args+=(-H "Authorization: Bearer $key")
  local ca; ca=$(envval PBKB_MODELS_CA_FILE)
  if [[ -n "$ca" && "$url" == https://* ]]; then
    ca=${ca/#\/app\/config/$ROOT/config}
    if [[ -f "$ca" ]]; then args+=(--cacert "$ca")
    else fail "$label : certificat $ca introuvable (PBKB_MODELS_CA_FILE)"; return; fi
  fi
  code=$(curl "${args[@]}" "${url%/}/models" 2>/tmp/pbkb-curl.err); rc=$?
  if (( rc == 0 )) && [[ "$code" == 200 ]]; then
    if grep -q "\"$model\"" /tmp/pbkb-models.json; then ok "$label : $model servi par $url"
    else fail "$label : $url répond, mais ne sert pas « $model » (voir $url/models)"; fi
    return
  fi
  case $rc in
    6) out="nom « $host » inconnu de la VM (DNS, ou ligne dans /etc/hosts)" ;;
    7) out="connexion refusée ou machine éteinte" ;;
    28) out="pas de réponse en 10 s (pare-feu, routage ?)" ;;
    35|51|58|60|77) out="certificat HTTPS refusé : renseigner PBKB_MODELS_CA_FILE (certificat d'IA-Station dans ./config)" ;;
    0) case $code in
         401|403) out="clé refusée (HTTP $code) : vérifier la clé API de ce service dans .env" ;;
         *) out="HTTP $code" ;;
       esac ;;
    *) out="curl $rc : $(head -c 200 /tmp/pbkb-curl.err)" ;;
  esac
  fail "$label : $url injoignable depuis la VM — $out"
}

step "1. Prérequis"
command -v docker >/dev/null && ok "docker $(docker --version | cut -d' ' -f3 | tr -d ,)" || fail "docker absent"
docker compose version >/dev/null 2>&1 && ok "docker compose $(docker compose version --short)" || fail "docker compose (plugin) absent"
command -v curl >/dev/null && ok "curl" || fail "curl absent"
FREE_GB=$(df -BG --output=avail "$ROOT" | tail -1 | tr -dc 0-9)
(( FREE_GB >= 20 )) && ok "espace disque libre : ${FREE_GB} Go" || warn "espace disque libre : ${FREE_GB} Go (prévoir ≥ 20 Go, plus l'index)"
MEM_GB=$(awk '/MemTotal/ {printf "%d", $2/1048576}' /proc/meminfo)
ok "mémoire : ${MEM_GB} Go"
(( ERRORS == 0 )) || { echo; echo "Installez d'abord les prérequis manquants."; exit 1; }

step "2. Fichiers de configuration"
if [[ ! -f .env ]]; then
  if $CHECK_ONLY; then fail ".env absent"; else
    cp .env.example .env && chmod 600 .env
    ok ".env créé depuis .env.example (droits 600) — À COMPLÉTER"
    NEW_ENV=true
  fi
else
  chmod 600 .env
  ok ".env présent"
fi
for f in acl mcp_tokens matrix_users; do
  if [[ -f config/$f.yaml ]]; then ok "config/$f.yaml présent"
  elif $CHECK_ONLY; then fail "config/$f.yaml absent"
  else cp "config/$f.example.yaml" "config/$f.yaml" && ok "config/$f.yaml créé depuis l'exemple — À ADAPTER"; fi
done
if [[ "${NEW_ENV:-false}" == true ]]; then
  echo
  echo "  Complétez maintenant .env (mots de passe d'application Nextcloud, compte Matrix du bot,"
  echo "  adresses des modèles) et config/acl.yaml (dossiers → groupes LDAP), puis relancez ce script."
  exit 0
fi

step "3. Valeurs obligatoires du .env"
for v in PBKB_NEXTCLOUD_URL PBKB_NEXTCLOUD_USER PBKB_NEXTCLOUD_APP_PASSWORD PBKB_MATRIX_HOMESERVER \
         PBKB_MATRIX_USER_ID PBKB_LLM_BASE_URL PBKB_LLM_MODEL PBKB_EMBED_BASE_URL PBKB_EMBED_MODEL; do
  [[ -n "$(envval $v)" ]] && ok "$v" || fail "$v vide"
done
if [[ -z "$(envval PBKB_MATRIX_PASSWORD)" && -z "$(envval PBKB_MATRIX_ACCESS_TOKEN)" && ! -f data/app/matrix/credentials.json ]]; then
  fail "PBKB_MATRIX_PASSWORD ou PBKB_MATRIX_ACCESS_TOKEN requis pour la première connexion du bot"
fi
if [[ "$(envval PBKB_CLAUDE_ENABLED)" == "true" && -z "$(envval ANTHROPIC_API_KEY)" ]]; then
  fail "PBKB_CLAUDE_ENABLED=true mais ANTHROPIC_API_KEY vide"
fi

step "4. Accès réseau depuis la VM"
NC=$(envval PBKB_NEXTCLOUD_URL)
curl -fsS --max-time 10 "${NC%/}/status.php" >/dev/null && ok "Nextcloud : $NC" || fail "Nextcloud injoignable : $NC"
HS=$(envval PBKB_MATRIX_HOMESERVER)
curl -fsS --max-time 10 "${HS%/}/_matrix/client/versions" >/dev/null && ok "Matrix : $HS" || fail "Synapse injoignable : $HS"
probe_models "Modèle de réponse" "$(envval PBKB_LLM_BASE_URL)" "$(envval PBKB_LLM_MODEL)" "$(envval PBKB_LLM_API_KEY)"
probe_models "Embeddings" "$(envval PBKB_EMBED_BASE_URL)" "$(envval PBKB_EMBED_MODEL)" "$(envval PBKB_EMBED_API_KEY)"
probe_models "Vision / OCR" "$(envval PBKB_VLM_BASE_URL)" "$(envval PBKB_VLM_MODEL)" "$(envval PBKB_VLM_API_KEY)"
probe_models "Transcription" "$(envval PBKB_ASR_BASE_URL)" "$(envval PBKB_ASR_MODEL)" "$(envval PBKB_ASR_API_KEY)"
REASON_URL=$(envval PBKB_REASON_BASE_URL); [[ -z "$REASON_URL" ]] && REASON_URL=$(envval PBKB_LLM_BASE_URL)
if [[ -n "$(envval PBKB_REASON_MODEL)" ]]; then
  REASON_KEY=$(envval PBKB_REASON_API_KEY); [[ -z "$REASON_KEY" ]] && REASON_KEY=$(envval PBKB_LLM_API_KEY)
  probe_models "Modèle de nuit (relevé des valeurs)" "$REASON_URL" "$(envval PBKB_REASON_MODEL)" "$REASON_KEY"
else
  warn "Modèle de nuit : non configuré, le modèle de réponse fera le relevé des valeurs"
fi

if (( ERRORS > 0 )); then
  echo; echo "$ERRORS erreur(s) : corrigez .env ou le réseau, puis relancez."; exit 1
fi
$CHECK_ONLY && { echo; echo "Vérifications terminées ($WARNINGS avertissement(s))."; exit 0; }

step "5. Dossiers de données"
mkdir -p data/app data/qdrant
chown -R "$APP_UID":"$APP_UID" data/app
chmod 700 data/app
ok "data/app appartient à l'utilisateur des conteneurs ($APP_UID), droits 700 (clés du bot, index des valeurs)"

step "6. Construction de l'image (LibreDWG compilé au premier passage : plusieurs minutes)"
docker compose build
ok "image construite"
docker compose run --rm --no-deps --entrypoint dwg2dxf api --version >/dev/null 2>&1 \
  && ok "LibreDWG (dwg2dxf) opérationnel dans l'image" \
  || warn "dwg2dxf ne répond pas dans l'image : conversion DWG indisponible (voir PBKB_DWG_CONVERTER_CMD)"

step "7. Vérification complète (pbkb check)"
docker compose up -d qdrant
sleep 3
if docker compose run --rm api pbkb check; then ok "configuration validée"
else
  echo; echo "Corrigez les points ✘ ci-dessus puis relancez ce script."; exit 1
fi

step "8. Démarrage"
docker compose up -d
sleep 5
docker compose ps
echo
echo "Installé. Étapes suivantes (voir README) :"
echo "  - première indexation   : docker compose run --rm api pbkb ingest      (de préférence un week-end)"
echo "  - test d'une question   : docker compose run --rm api pbkb ask \"…\" --user <uid-nextcloud>"
echo "  - jeton pour Hermes     : docker compose run --rm api pbkb mcp-token --name hermes --groups <groupes>"
echo "  - journaux du bot       : docker compose logs -f bot"
echo "  - SAUVEGARDER data/app/matrix (clés de chiffrement du bot) et data/app/facts.db"
