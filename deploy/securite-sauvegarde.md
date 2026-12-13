# Durcissement et sauvegarde de la plateforme

Chaque étape se fait à la main, dans l'ordre, avec un test et un retour arrière.
AIServer : `cd /opt/docker/mindnc`. IA-Station : Open WebUI. NPM : Nginx Proxy Manager sur AIServer.

## A. Durcissement

### A1. Retirer le jeton délégué `openwebui`

Prérequis : tout le monde se connecte à Open WebUI par Authentik (bouton « Palm Beach »), et l'outil
`palmbeach-kb` est en authentification **OAuth**.

1. Sauvegarder puis commenter l'entrée (le fichier est relu à chaque appel : aucun redémarrage) :
   ```bash
   cp config/mcp_tokens.yaml config/mcp_tokens.yaml.$(date +%F)
   nano config/mcp_tokens.yaml      # commenter le bloc « - name: openwebui » (3 lignes)
   ```
2. Test : une question dans Open WebUI doit toujours citer des documents, et
   `docker compose logs --since 10m api | grep -E "OIDC|délégué|Nextcloud unique"` ne rien afficher.
3. Dans `~/owui.env` (IA-Station) : `ENABLE_FORWARD_USER_INFO_HEADERS=false`, puis redémarrer Open WebUI.
4. Retour arrière : décommenter le bloc.
5. Après une semaine sans souci : supprimer le bloc et la copie datée.

### A2. Entrée `hermes`

Son `sha256` vaut encore la valeur d'exemple (`remplacer-par-l-empreinte`) : aucun jeton ne peut y
correspondre, l'entrée est donc inerte, mais trompeuse.
- Hermes Agent n'utilise plus le MCP : supprimer l'entrée.
- Il l'utilise : créer un vrai jeton et mettre l'empreinte dans le fichier, le jeton dans `~/.hermes/.env` :
  ```bash
  docker compose run --rm api pbkb mcp-token --name hermes --groups Technique
  ```

### A3. Droits des fichiers sensibles (AIServer)

```bash
ls -l .env config/mcp_tokens.yaml data/app
chmod 600 .env config/mcp_tokens.yaml
```
Le conteneur lit `config/` en lecture seule : vérifier ensuite `docker compose logs --since 2m api`
(si le conteneur ne peut plus lire le fichier, revenir à 640 avec le groupe du conteneur).

### A4. Vérifier que le MCP ne passe que par NPM

```bash
ss -ltnp | grep -E ':(8080|8086|6333)\b'
```
Attendu : 8080/8086 sur `127.0.0.1` ou `172.17.0.1` seulement, et **pas** de 6333 (Qdrant).
Une écoute sur `0.0.0.0` permettrait de joindre le MCP sans passer par la liste d'accès de NPM.

### A5. Désactiver le LDAP d'Open WebUI

1. Vérifier d'abord le compte administrateur : se déconnecter, se reconnecter par « Palm Beach »,
   et contrôler qu'on arrive bien sur le compte **admin** existant (Administration › Utilisateurs :
   même e-mail, rôle admin, pas de doublon).
2. Dans `~/owui.env` :
   ```
   ENABLE_LDAP=false
   ENABLE_SIGNUP=false            # pas de création de compte par formulaire
   ENABLE_LOGIN_FORM=false        # seul le bouton Authentik reste affiché
   ```
   Redémarrer Open WebUI, puis tester une connexion admin et une connexion utilisateur.
3. Secours : en cas de panne d'Authentik, remettre `ENABLE_LOGIN_FORM=true` (et `ENABLE_LDAP=true`)
   puis redémarrer.

### A6. Réserver ia.pbcannes.org au réseau interne

NPM › Hosts › Proxy Hosts › `ia.pbcannes.org` › Access List : **Réseau interne** (la même que `kb`).
- La liste doit contenir les réseaux du site **et le sous-réseau du VPN WireGuard UniFi**, sinon les
  personnes en VPN seront refusées.
- Faire de même pour `sso.pbcannes.org` (Authentik) si rien d'extérieur n'en a besoin.
- Onglet SSL des trois hôtes : cocher **Force SSL** et **HTTP/2** ; HSTS une fois que tout est validé.
- Test : depuis le réseau interne, puis en VPN (OK), puis en 4G sans VPN (403 attendu).

## B. Sauvegarde

### Ce qui est sauvegardé

| Élément | Où | Pourquoi |
|---|---|---|
| `.env`, `config/`, `docker-compose*.yml` | AIServer | secrets, jetons, droits |
| `data/app` (bases SQLite copiées à chaud, `matrix/`) | AIServer | clés de chiffrement d'Atlas (irremplaçables), faits, état d'indexation |
| Instantanés Qdrant, une par collection | AIServer | évite des jours de réindexation et l'OCR |
| `webui.db`, fichiers envoyés, `owui.env` | IA-Station | comptes, conversations, assistants, réglages |

`data/app/ocr_cache` est exclu par défaut (gros, reconstructible) : `AVEC_CACHE_OCR=1` pour l'inclure.

### Mise en place (AIServer)

```bash
sudo bash deploy/sauvegarde.sh          # premier essai, à la main
ls -l /opt/sauvegardes/mindnc/
sudo bash deploy/sauvegarde.sh --verifier /opt/sauvegardes/mindnc/<date>
```
`--verifier` contrôle les archives et l'intégrité des bases SQLite, puis recharge chaque instantané
dans un **Qdrant jetable** (port local 16333, supprimé à la fin) et compare le nombre de points au
manifeste. La production n'est pas touchée. Il doit finir par « RESTAURATION D'ESSAI RÉUSSIE ».

Planification (après la nuit d'indexation, qui finit à 06h00), dans `crontab -e` de root :
```
30 6 * * * cd /opt/docker/mindnc && COPIE=<destination> bash deploy/sauvegarde.sh >> /var/log/sauvegarde-mindnc.log 2>&1
0 7 * * 0  cd /opt/docker/mindnc && bash deploy/sauvegarde.sh --verifier "$(ls -1d /opt/sauvegardes/mindnc/20* | tail -1)" >> /var/log/sauvegarde-mindnc.log 2>&1
```
La vérification tourne chaque dimanche sur la dernière sauvegarde.

### Mise en place (IA-Station)

Copier `deploy/sauvegarde-openwebui.sh` sur IA-Station, puis :
```bash
sudo bash sauvegarde-openwebui.sh
```
Cron root : `45 6 * * * COPIE=<destination> bash /opt/sauvegarde-openwebui.sh >> /var/log/sauvegarde-openwebui.log 2>&1`

### Copie hors serveur

Une sauvegarde sur le même disque ne protège pas d'une panne du serveur. `COPIE` accepte toute
destination rsync (NAS, autre serveur) : `sauvegarde@nas:/volume1/sauvegardes/mindnc`.
Elle exige une clé SSH de root vers la destination, sans mot de passe, limitée à ce dossier.

### Restauration réelle (AIServer)

```bash
S=/opt/sauvegardes/mindnc/<date>
cd /opt/docker/mindnc && (cd "$S" && sha256sum -c SHA256SUMS)
docker compose stop bot worker api
tar -xzf "$S/config.tar.gz"                       # .env, config/, docker-compose*.yml
mv data/app data/app.avant-restauration && mkdir data/app
tar -xzf "$S/data-app.tar.gz" -C data
docker compose up -d qdrant api
mkdir -p data/app/.restauration && cp "$S"/qdrant/*.snapshot data/app/.restauration/
docker compose cp deploy/sauvegarde_aide.py api:/tmp/sauvegarde_aide.py
for f in data/app/.restauration/*.snapshot; do
  c=$(basename "$f" .snapshot)
  docker compose exec -T api python /tmp/sauvegarde_aide.py restaurer "$c" "/app/data/.restauration/$c.snapshot"
done
rm -rf data/app/.restauration && docker compose up -d
```
Chaque collection affiche son nombre de points : il doit correspondre à `manifeste.json`.
Vérifier le propriétaire de `data/app` (celui du conteneur) si le bot ou l'api ne démarrent pas.

### Restauration réelle (IA-Station)

Arrêter Open WebUI, mettre de côté le contenu du volume, y extraire `data.tar.gz`, copier `webui.db`
à la racine du volume, remettre `owui.env`, redémarrer.
