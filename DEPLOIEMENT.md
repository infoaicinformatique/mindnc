# Déploiement sur la VM d'Atlas

L'installation se fait en deux temps. D'abord, ce qui se prépare **hors de la VM** (Nextcloud, Synapse, modèles) ; ensuite, le script `deploy/installer.sh` **sur la VM**. Il vérifie tout avant de démarrer quoi que ce soit.

## 1. À préparer hors de la VM

### Nextcloud (nc.pbcannes.org)
- [ ] Créer le dossier **`/Base de connaissances`** avec ses sous-dossiers (Plans, Technique, Sécurité…) et le dossier des fiches **`_Cerveau`**.
- [ ] Créer le compte de service **`svc-hermes`** (local ou LDAP). Partager avec lui `/Base de connaissances` **en lecture seule**, sauf `_Cerveau/_Résumés` et `_Cerveau/_Brouillons`, à partager en écriture si le résumé et les brouillons doivent y être déposés.
- [ ] Créer pour `svc-hermes` un **mot de passe d'application** : Paramètres → Sécurité → Appareils et sessions.
- [ ] Prévoir un compte **admin ou sous-admin** (avec son mot de passe d'application) pour lire les groupes LDAP des utilisateurs. Sinon, donner ce droit à `svc-hermes`.
- [ ] Choisir les **groupes LDAP** par dossier, pour `config/acl.yaml`.

### Synapse (matrix.pbcannes.org)
- [x] Domaine des comptes du chat : `@prenom:matrix.pbcannes.org` (vérifié sur le serveur, `server_name` de Synapse). C'est le domaine de `PBKB_MATRIX_USER_ID` et de `PBKB_SUMMARY_ROOM`.
- [ ] Créer le compte du bot :
  ```bash
  register_new_matrix_user -c /data/homeserver.yaml -u atlas --no-admin http://localhost:8008
  ```
  Si Synapse refuse les mots de passe (connexion Nextcloud seule), générer un jeton avec l'API admin (voir README).
- [ ] Créer le salon **#base-connaissances** pour le résumé du matin et y inviter `@atlas`.

### Modèles (serveurs GPU)
- [ ] Sur la RTX PRO 4500, servir le **modèle de réponse** et les **embeddings** avec vLLM, en API compatible OpenAI. Exemples :
  ```bash
  vllm serve Qwen/Qwen3-30B-A3B-Instruct-2507 --port 8000
  ```
  ```bash
  vllm serve Qwen/Qwen3-Embedding-4B --task embed --port 8001
  ```
- [ ] Optionnel, sur les 5090 : un modèle de **vision** (OCR, plans, vidéos) et un modèle de **transcription** (Whisper ou Voxtral).
- [ ] Optionnel, sur l'EPYC : le **modèle de nuit** (llama.cpp `--api`), pour le relevé des valeurs.
- [ ] Vérifier que la VM d'Atlas atteint ces adresses. Le script le teste de toute façon.

### Optionnel
- [ ] Une **clé API Anthropic** pour les questions complexes (`PBKB_CLAUDE_ENABLED=true`).
- [ ] Un nom DNS **kb.pbcannes.org**, interne, et le reverse proxy `deploy/nginx-kb.conf`, seulement pour donner à Hermes Agent l'accès MCP.

## 2. Sur la VM

```bash
sudo git clone https://github.com/infoaicinformatique/mindnc /opt/mindnc && cd /opt/mindnc
```
```bash
sudo bash deploy/installer.sh
```
Le premier passage crée `.env` (droits 600) et les fichiers de `config/` depuis les exemples, puis s'arrête. Complétez-les, puis relancez :
```bash
sudo bash deploy/installer.sh
```
Le script :
1. vérifie les prérequis (Docker, espace disque) ;
2. contrôle les valeurs obligatoires du `.env` ;
3. teste depuis la VM l'accès à Nextcloud, à Synapse et à chaque modèle, en vérifiant que le modèle demandé est bien servi ;
4. donne le dossier `data/app` à l'utilisateur des conteneurs ;
5. construit l'image et contrôle la conversion DWG ;
6. lance `pbkb check` ;
7. démarre le bot, le serveur MCP et l'indexation de nuit.

`sudo bash deploy/installer.sh --check` refait toutes les vérifications sans rien modifier.

## 3. Après l'installation

1. **Première indexation**, de préférence un week-end pour les gros volumes :
   ```bash
   docker compose run --rm api pbkb ingest
   ```
2. **Test des droits**, avec deux comptes différents, par exemple un technicien et un serveur :
   ```bash
   docker compose run --rm api pbkb ask "Hauteur sous plafond du salon Croisette ?" --user jdupont
   ```
3. **Test dans le chat** : écrire en privé à `@atlas:matrix.pbcannes.org`.
4. **Hermes Agent**, optionnel : créer un jeton, puis compléter `~/.hermes/config.yaml` avec `deploy/hermes-config.yaml`.
   ```bash
   docker compose run --rm api pbkb mcp-token --name hermes --groups kb-technique
   ```
5. **Sauvegardes** : `deploy/sauvegarde.sh` (`.env`, `config/`, `data/app/` avec les clés de chiffrement du bot, instantanés Qdrant) et sa restauration d'essai `--verifier` ; voir `deploy/securite-sauvegarde.md`, qui couvre aussi Open WebUI et le durcissement.

## Droits dans les salons

Une réponse dans un salon est lue par tous ses membres. Atlas n'y utilise donc que les documents lisibles par **chacun** des membres, présents comme invités, demandeur compris. Les contradictions et les statistiques suivent la même règle. Quand des documents répondent à la question mais ne sont pas lisibles par tous, Atlas **nomme les membres qui n'y ont pas accès** (« Marie Martin n'y a pas accès »), sans rien révéler du contenu ni du titre de ces documents, et propose de poser la question en message privé, où seuls les droits du demandeur comptent. S'il peut quand même répondre avec les documents communs, il le fait et ajoute cette mention en fin de réponse.

- Un membre qu'Atlas ne sait pas relier à un compte Nextcloud, ou dont les groupes ne peuvent pas être lus, n'a droit à rien : dans ce salon, Atlas ne trouvera alors aucun document.
- Les autres bots et les comptes techniques présents dans les salons (par exemple Hermes) se déclarent dans `PBKB_MATRIX_ROOM_IGNORED_MEMBERS`, séparés par des virgules.
- Les groupes de chaque membre sont gardés 5 minutes : un changement de droits s'applique au plus 5 minutes plus tard.
- Conseil : regrouper dans un même salon des personnes aux droits proches (un salon Sécurité pour le groupe Sécurité), sinon les réponses s'appauvrissent.

## Comptes AD : correspondance Matrix → Nextcloud

Avec un annuaire AD, l'identifiant interne Nextcloud est l'objectGUID (`occ ldap:search`), alors que les comptes Matrix créés par la connexion Nextcloud s'appellent `@prenom.nom`. Deux réglages :

- **Compte de service** : `PBKB_NEXTCLOUD_USER` = son GUID, `PBKB_NEXTCLOUD_LOGIN` = son login (ex. `svc-mindnc`), auquel le mot de passe d'application est rattaché.
- **Utilisateurs** : Synapse conserve le « sub » OIDC de chaque compte, c'est-à-dire ce GUID. `deploy/sync-matrix-users.sh` le relève (lecture seule) dans `config/matrix_users.synapse.yaml`, que le bot relit sans redémarrage. À lancer sur la machine de la base Synapse, en cron :
  ```bash
  echo '*/15 * * * * root SYNAPSE_DB_CONTAINER=pbcan-chat-postgres-1 /opt/mindnc/deploy/sync-matrix-users.sh >/dev/null' | sudo tee /etc/cron.d/mindnc-matrix-users
  ```
  Les entrées de `config/matrix_users.yaml` restent prioritaires.

## Atlas depuis WhatsApp

Le pont WhatsApp du chat (mautrix-whatsapp, numéro dédié relié par `@nextcloud-sync`) fait apparaître chaque contact WhatsApp sous un compte « fantôme » : `@whatsapp_<numéro>` ou, le plus souvent, `@whatsapp_lid-<identifiant>`. Sans correspondance, Atlas ne lui reconnaît aucun droit. Pour qu'une personne interroge Atlas depuis son WhatsApp, avec ses droits :

1. **Téléphone dans l'annuaire** : le portable de chaque personne doit figurer sur sa fiche Nextcloud (champ « Téléphone »), de préférence alimenté par l'AD (attribut `mobile` relié dans la configuration LDAP de Nextcloud), donc non modifiable par l'utilisateur.
2. **Correspondance automatique** : `deploy/sync-whatsapp-users.sh` lit dans la base du pont (lecture seule, table `whatsmeow_lid_map`) le numéro vérifié par WhatsApp derrière chaque identifiant, le compare aux téléphones des fiches et écrit `config/matrix_users.whatsapp.yaml`, relu sans redémarrage. Un numéro porté par plusieurs comptes n'est relié à personne. La base du pont se trouve avec `docker exec pbcan-chat-whatsapp-1 grep -A6 "^database:" /data/config.yaml` : pour SQLite (`sqlite3-fk-wal`), le chemin du fichier dans le conteneur (`uri`), à traduire en chemin sur l'hôte avec `docker inspect pbcan-chat-whatsapp-1 -f '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'`. Chaque nuit :
   ```bash
   echo '15 6 * * * root cd /opt/docker/mindnc && WA_DB_SQLITE=<fichier .db sur l hôte> deploy/sync-whatsapp-users.sh >/dev/null' | sudo tee /etc/cron.d/mindnc-whatsapp-users
   ```
   (PostgreSQL : `WA_DB_CONTAINER=<conteneur> WA_DB_NAME=<base>` à la place de `WA_DB_SQLITE`.)
   Les entrées de `config/matrix_users.yaml` et de `matrix_users.synapse.yaml` restent prioritaires.
3. **Comptes techniques ignorés** dans `PBKB_MATRIX_ROOM_IGNORED_MEMBERS` : `@nextcloud-sync`, `@nextcloud-bot`, `@whatsappbot` et le fantôme du numéro dédié. Sinon Atlas les compte comme membres sans droits et n'utilise aucun document.
4. **Un groupe WhatsApp privé par personne** (la personne seule + le numéro dédié), où l'on invite Atlas. Ne jamais y ajouter d'autres personnes : tout le groupe lirait les réponses.

Les réponses d'Atlas (extraits de documents compris) partent alors dans WhatsApp, sur le téléphone de la personne.

## Questions relayées par un autre assistant (optionnel)

Un assistant généraliste présent dans le même salon (par exemple l'« Assistant IA », baibot, `@assistant:matrix.pbcannes.org`) peut demander à Atlas une information des documents pour la personne qui l'a sollicité :

```
PBKB_MATRIX_RELAY_BOTS=@assistant:matrix.pbcannes.org
PBKB_MATRIX_RELAY_MAX_PER_HOUR=3
```

(le même compte reste dans `PBKB_MATRIX_ROOM_IGNORED_MEMBERS`). Le bot écrit « Atlas, … » dans le fil (ou en réponse) ouvert par une personne ; Atlas répond dans ce fil :

- **droits** : ceux de la personne qui a écrit le message d'origine (racine du fil ou message cité), limités comme toujours aux documents que tous les membres du salon peuvent lire ;
- **refus** : en conversation privée avec le bot (Atlas ne répond pas), ou si l'auteur du message d'origine est inconnu, absent du salon ou lui-même un bot ;
- **une seule question par message de la personne** : le message du bot doit commencer par « Atlas, » ou « Atlas : » (« Atlas confirme… » n'est pas une question) ; après un relais, Atlas ignore le bot dans ce fil tant que la personne n'a pas réécrit ;
- **anti-boucle** : en plus, au plus `PBKB_MATRIX_RELAY_MAX_PER_HOUR` relais par fil et par heure ;
- pas de mémoire (ni personnelle ni de salon) pour ces questions.

La réponse d'Atlas mentionne le bot : baibot la reprend alors dans le fil (sa consigne doit lui dire de n'interroger Atlas qu'une fois par demande).

## Mode « pistes » (réponse exacte + éléments approchants)

Pour nourrir une réflexion, Atlas peut ajouter à sa réponse une partie **« Pistes approchantes (à vérifier) »** : des éléments proches de la question (équipement, local, lot, document, fournisseur comparables), chacun sourcé, avec ce qui le rapproche de la question et ce qui l'en distingue.

- **Quand** : automatiquement pour les questions relayées par l'Assistant IA ; en direct avec « Atlas, pistes : … » ; par le serveur MCP avec `ask(question, pistes=true)`. Sinon Atlas reste strict.
- **Recherche** : élargie (au moins 4 reformulations, sujets voisins) et diversifiée (2 extraits au plus par document), pour qu'un seul gros document ne remplisse pas tout.
- **Volume** : au plus `PBKB_PISTES_MAX` pistes (5 par défaut), les plus utiles d'abord.
- **Affichage court pour l'Assistant IA** : une réponse relayée commence par « Atlas — en bref : … » ; dans Element, le détail (réponse exacte, pistes, sources) est dans un bloc « Détail et sources » à déplier ; WhatsApp n'a pas de bloc repliable mais coupe lui-même les longs messages (« Lire la suite »). Le texte complet reste transmis à l'Assistant IA.
- **Garde-fous** : la réponse exacte reste séparée ; aucune valeur (référence, IP, puissance, cote, prix, date) n'est déduite d'un cas voisin ; droits inchangés (dans un salon, documents lisibles par tous les membres).

## Mémoire par utilisateur (optionnelle)

`PBKB_MEMORY_ENABLED=true` donne à Atlas une mémoire **par personne** :

- **« À retenir »** contient uniquement ce que la personne demande (« Atlas, retiens que je gère le site Croisette »). Les formules naturelles sont comprises aussi : « note que… », « n'oublie pas que… », « souviens-toi que… », « rappelle-toi que… », « garde en mémoire que… », « peux-tu retenir que… », « est-ce que tu peux te rappeler que… ». Il faut un « que » ou des deux-points : « tu te rappelles l'IP du switch ? » reste une question posée aux documents. Dans un salon, rien n'est enregistré sans la mention d'Atlas. Les commandes sont « ma mémoire », « oublie … », « oublie tout » et « nouveau sujet ».
- **« Souvenirs »** est la mémoire à long terme, apprise automatiquement (`PBKB_MEMORY_AUTO=true`) : après chaque réponse, en arrière-plan, le modèle local relève au plus 3 faits durables **sur la personne** (rôle, sites, locaux ou équipements suivis, chantiers en cours, préférences de réponse), **à partir de son seul message**, jamais des réponses ni des documents. Les secrets (mots de passe, codes) et les données sensibles sont écartés. Un fait déjà connu n'est pas répété ; un quasi-doublon est remplacé par la version la plus récente. Chaque souvenir est daté et visible dans la note, où la personne peut le corriger ou le supprimer.
- **Rappel** : à chaque question, les souvenirs utiles (au plus `PBKB_MEMORY_RECALL_K`) sont choisis par similarité (collection Qdrant `PBKB_MEMORY_COLLECTION`, filtrée par personne), mots communs et fraîcheur, puis donnés au modèle comme contexte, jamais comme source. La note reste la référence : la collection en est une copie, resynchronisée à chaque lecture (une ligne supprimée dans Nextcloud disparaît de l'index).
- **Commandes** : « ma mémoire » (tout relire), « oublie … » (retire ce qui contient ce texte), « oublie tout » (vide la note et l'index), « n'apprends plus » / « apprends à nouveau » (droit d'opposition), « nouveau sujet ».
- **Conversation en cours** contient ses dernières questions, qui permettent de comprendre « et pour le Riviera ? ». Elle est oubliée après `PBKB_MEMORY_TTL_MINUTES`, et elle est propre à un salon. Elle est effacée si les groupes de la personne changent.

Chaque note est un fichier Markdown, `PBKB_MEMORY_DIR/<prenom.nom>.md`, dans l'espace du compte de service. Il n'est partagé (modifiable par défaut) qu'avec la personne, lisible dans Nextcloud ou dans Obsidian. Le bot choisit la note d'après le compte Matrix, et ignore une note dont l'`uid` n'est pas celui de la personne. **La note ne contient jamais de réponse ni d'extrait de document** : elle sert à reformuler la question, et la réponse reste construite à partir des seuls documents autorisés. Les préférences ne sont jamais transmises à Claude. `PBKB_MEMORY_GROUPS` limite la mémoire à certains groupes.

**Isolation** : une note par compte Matrix, vérifiée par l'identifiant Nextcloud (`uid`) ; chaque souvenir indexé porte cet `uid`, la recherche Qdrant est filtrée dessus puis revérifiée à la lecture.

**Hermes et autres clients MCP** : outils `memoire_rappel`, `memoire_retenir`, `memoire_lire`, `memoire_oublier`, limités à la personne indiquée par `memoire: "@prenom.nom:serveur"` dans l'entrée du jeton (`pbkb mcp-token --name … --groups … --memoire @prenom.nom:serveur`). Sans `memoire`, ils refusent.

À savoir (RGPD) : le compte de service et les administrateurs Nextcloud peuvent lire ces notes. Il faut en informer les utilisateurs (finalité : adapter les réponses ; droit d'accès, de rectification, d'effacement et d'opposition par les commandes ci-dessus ou en modifiant la note).


### Dans le chat : mémoire personnelle en privé, mémoire de salon ailleurs

- **Message privé avec Atlas** : seule la mémoire **personnelle** sert (réservée à `PBKB_MEMORY_GROUPS`).
- **Salons** : chaque salon a **sa propre note**, distincte, partagée par **tous ses membres** (l'appartenance au salon suffit). La mémoire personnelle n'y est jamais utilisée. « retiens que… » complète la note du salon, « mémoire du salon » la montre, « oublie … » / « oublie tout » l'efface, « n'apprends plus » coupe l'apprentissage du salon.
- **Fils de discussion** : chaque fil a sa note et lit celle de son salon.
- **Espaces** : un salon (ou un sous-espace) lit la mémoire des espaces au-dessus (événements `m.space.parent`, jusqu'à 4 niveaux). « retiens pour l'espace que… » écrit dans l'espace le plus proche, « retiens pour le salon que… » depuis un fil écrit dans le salon.
- **Apprentissage** : à partir des seuls messages adressés à Atlas dans le salon, sur le **sujet** du salon (site, équipements, chantiers, conventions), jamais sur une personne ni à partir des documents.
- **Fichiers** : `PBKB_MEMORY_DIR/Salons/<nom>-<empreinte>.md`, `Salons/Fils/…` et `Espaces/…`, dans l'espace du compte de service, non partagés (modifiables par un administrateur dans Nextcloud).

## Activer la lecture des scans (OCR) après coup

Avec `PBKB_VLM_MODEL` renseigné et `PBKB_VLM_USES=ocr`, seule la lecture des pages scannées est activée. À l'indexation suivante, seuls les PDF qui ont des pages scannées sont retraités. Les autres sont simplement marqués comme vérifiés : un contrôle rapide du fichier, sans recalcul des passages. Comptez quelques secondes par page scannée.

Marche à suivre recommandée, l'OCR passant par le modèle de nuit d'IA-Station (aucun coût en ligne, aucune page ne sort du réseau) :

1. **Mesurer le volume**, sans rien télécharger : `docker compose run --rm --no-deps worker pbkb scans`. La commande lit `data/state.json` et donne le nombre de pages scannées non lues, par dossier, les PDF entièrement scannés (aujourd'hui introuvables) et une estimation du nombre de nuits (`--pages-par-heure`, 1 500 par défaut).
2. **Vérifier que le modèle lit les scans**, de jour, sur 20 vraies pages : `pbkb ocr-test "/Infos technique/DOE" --pages 20 --model ias=<modèle>` (identifiant donné par `/v1/models`, voir « Modèle de réponse sur IA-Station »). Le rapport donne la vitesse réelle, à reporter dans `--pages-par-heure`.
3. **Activer**, dans `.env` : l'OCR seul, avec la même adresse, la même clé et le même modèle que la réponse.

   ```bash
   PBKB_VLM_BASE_URL=<même valeur que PBKB_LLM_BASE_URL>
   PBKB_VLM_API_KEY=<même valeur que PBKB_LLM_API_KEY>
   PBKB_VLM_MODEL=<même valeur que PBKB_LLM_MODEL, s'il lit les images>
   PBKB_VLM_USES=ocr
   ```

   `PBKB_VLM_USES=ocr` est important : la valeur par défaut (`ocr,plans,videos`) ferait aussi décrire tous les plans et toutes les vidéos, bien plus long. Puis `docker compose up -d worker`. La nuit suivante, seuls les PDF à pages scannées sont retraités ; le résumé du matin donne l'avancement et les nuits restantes. Le texte lu est gardé dans `data/ocr_cache` : une réindexation ne relit pas les scans.

Si le modèle de nuit ne lit pas les images, servir un modèle de vision à part sur IA-Station (port 8001, par exemple Qwen3-VL) et le désigner dans `PBKB_VLM_MODEL`. Un OCR sur le processeur d'AIServer (Tesseract) n'est pas prévu : nettement moins bon sur les tableaux et les étiquettes des DOE, et plus lent sans GPU.

Les plans AutoCAD que la conversion DXF ne permet pas de relire sont repris avec la conversion « minimale » de LibreDWG (`-m`), puis, en dernier recours, par lecture directe de leurs textes (`dwgread -O JSON`). Leurs sources sont alors signalées « textes du plan, lecture simplifiée ».

Un plan qui reste illisible après ces trois essais est signalé une fois dans les erreurs, avec la version du DWG (`AC1032 AutoCAD 2018`…) et la cause de chaque essai, puis mis de côté. Il est retenté seulement s'il change dans Nextcloud ou si la version de LibreDWG change (image reconstruite). Les fichiers vides (0 octet) dans Nextcloud sont comptés à part (« fichiers vides ») et retentés seulement s'ils changent.

## OCR : cache, relecture et comparatif de modèles

Le texte OCR de chaque page est gardé dans `data/ocr_cache` (clé : image de la page + modèle). Une réindexation complète, par exemple après un changement de modèle d'embeddings, ne relit donc pas les scans : rien n'est payé deux fois avec un OCR en ligne. `PBKB_OCR_CACHE_DIR=` (vide) désactive le cache.

Après un changement de modèle d'OCR (`PBKB_VLM_MODEL`), les pages déjà lues ne sont pas relues automatiquement. Pour les faire relire avec le nouveau modèle à la prochaine indexation, et elles seules :

```bash
docker compose run --rm --no-deps worker pbkb relire-ocr            # tous les PDF scannés
docker compose run --rm --no-deps worker pbkb relire-ocr --dossier "/Infos technique/DOE"
```

Comparer des modèles d'OCR sur de vraies pages, sans rien indexer :

```bash
docker compose run --rm --no-deps -e PBKB_OCRTEST_KEY_GEMINI -e PBKB_OCRTEST_EXTRA_GEMINI worker \
  pbkb ocr-test "/Infos technique/DOE" --pages 20 \
  --model local=qwen/qwen3.8-27b --model gemini=<modèle>@https://<fournisseur>/v1 --price gemini=1.2/6
```

La clé d'un modèle en ligne se lit dans `PBKB_OCRTEST_KEY_<LIBELLÉ>` (exportée dans le shell, jamais sur la ligne de commande) ; `PBKB_OCRTEST_EXTRA_<LIBELLÉ>` ajoute des paramètres JSON, par exemple `{"reasoning_effort": "low"}` pour limiter la réflexion facturée. Le rapport (`data/app/ocr-test/<date>/rapport.md`) donne par modèle : vitesse, jetons par page, coût estimé pour 3 900 pages, et l'accord entre modèles. Pour mesurer l'exactitude, corriger à la main le texte d'une dizaine de pages (fichiers `<id>.txt`, voir `pages.txt`), les placer dans un dossier et relancer avec `--reference-dir data/ocr-ref` : le rapport ajoute l'exactitude et les valeurs critiques retrouvées (adresses IP, références). Attention : un modèle en ligne reçoit les pages entières, choisir des dossiers non sensibles.

## Nuit d'indexation avec IA-Station

La nuit, les deux RTX 5090 d'IA-Station sont entièrement réservées à l'indexation d'Atlas, et il n'y a aucun service de discussion. Les deux machines suivent le même créneau.

1. **Sur IA-Station** : `sudo ia-nuit activer`, qui fonctionne par défaut de 00:30 à 06:30 avec le modèle de jour, Qwen 4, réglé pour le débit. `sudo ia-nuit etat` montre la nuit en cours et la dernière nuit. Si `ia-indexation` est aussi activée, ne lui donnez pas le dossier du Palm Beach : sinon tout est indexé deux fois, dans deux bases.
2. **Sur la VM d'Atlas**, dans `.env` : `PBKB_NIGHT_START=00:30` et `PBKB_NIGHT_END=06:30`. À l'ouverture, le worker attend que le modèle de nuit réponde (45 min au plus), puis indexe jusqu'à 10 minutes avant la fin.
3. **Débit** : `PBKB_GPU_WORKERS` (16 par défaut) fixe le nombre de requêtes envoyées en même temps au modèle de vision. Côté IA-Station, `ia-nuit configurer --sequences` (64 par défaut) doit être au moins aussi grand. Si les cartes ne sont pas pleines la nuit (`nvidia-smi`, ou Grafana sur IA-Station), augmentez `PBKB_GPU_WORKERS`. Si des requêtes échouent par manque de mémoire, diminuez-le.
4. **Après le chargement initial** (deux à trois semaines), seuls les documents nouveaux ou modifiés sont traités : raccourcissez le créneau des deux côtés, par exemple `ia-nuit configurer --fin 03:00` et `PBKB_NIGHT_END=03:00`.

Le résumé du matin s'ouvre sur le **bilan de la nuit** : issue (terminée, arrêtée à l'heure de fin, en échec), durée, nombre de tentatives, fichiers vus, indexés et inchangés, erreurs regroupées par type et, si la nuit n'a pas suffi, les fichiers restants et une estimation du nombre de nuits. Il est publié par le bot dans `PBKB_SUMMARY_ROOM` même si le relevé des valeurs est désactivé, et même quand toutes les tentatives ont échoué. Le bilan ne contient aucun nom de fichier.

Pour le consulter sans parcourir les journaux :

- sur le serveur : `docker compose exec worker pbkb nuit` (ajoutez `--json` pour le bilan brut ; code de sortie 2 si la nuit a échoué) ;
- le fichier `data/app/derniere_nuit.json` (et l'historique des 30 dernières nuits dans `data/app/journal/nuit-*.json`) ;
- dans le chat, « état de l'index » se termine par une ligne sur la dernière nuit ;
- par le serveur MCP, l'outil `etat_indexation`.

## Banc d'essai de fiabilité sur de vrais plans

Avant le chargement initial, mesurer la fiabilité sur une dizaine de vrais documents (plans DWG/DXF, scans, PDF), sans rien indexer et sans toucher à la base des valeurs. Chaque fichier passe par la chaîne de nuit complète : lecture, OCR, vision, relevé des valeurs, vote, puis relecture ciblée des désaccords.

```bash
docker compose run --rm --no-deps worker pbkb banc-essai "/Base de connaissances/Plans" "/Infos technique/DOE/baie-B2.pdf" --fichiers 10
```

Le rapport, dans `data/app/banc/<date>/rapport.md`, donne par fichier la durée, les pages par méthode de lecture, les valeurs par statut et les valeurs en désaccord. Pour mesurer la justesse :

1. ouvrir `data/app/banc/<date>/verite-a-completer.csv` (Excel ou LibreOffice, séparateur `;`) : c'est la liste de tout ce qui a été relevé ;
2. vérifier chaque valeur sur le document, et inscrire la bonne valeur dans la colonne `valeur_juste` quand elle est fausse (une ligne peut aussi être ajoutée pour une valeur que le relevé a manquée) ;
3. relancer avec `--verite data/banc/<date>/verite-a-completer.csv`.

Le chiffre qui compte est la part des valeurs annoncées « exactes » ou « confirmées » qui sont justes : Atlas les présente sans réserve. Viser 100 % sur la dizaine de documents avant le chargement initial ; une valeur fausse annoncée fiable signale un modèle de vision à changer, ou un second modèle de vision (`PBKB_VLM2_MODEL`) à ajouter pour le vote.

## Qualité des réponses : questions types

`config/questions-qualite.yaml` contient une vingtaine de questions types, de plusieurs domaines, avec ce qu'on attend de chacune : les documents qui doivent servir de source, les mots qui doivent figurer dans la réponse (ou ne pas y figurer), ou un refus (question hors de la base, ou posée sans les droits). Après chaque mise à jour (code, modèle, réglages, réindexation), en journée, quand le modèle de réponse est en service :

```bash
cd /opt/docker/mindnc
docker compose run --rm --no-deps api pbkb qualite
docker compose run --rm --no-deps api pbkb qualite --domaine Technique --id doe-lanterneaux   # une partie seulement
docker compose run --rm --no-deps api pbkb qualite --juge   # + comparaison à la réponse de référence par le modèle
```

Chaque question est posée exactement comme dans Atlas et Open WebUI : mêmes droits (les `groupes` de la question, ou ceux du compte Nextcloud `utilisateur` ou `email`), même recherche, même modèle. Le rapport, dans `data/app/qualite/<date>/rapport.md`, donne le score global, le score par domaine, l'état de chaque question (OK, PARTIEL, ÉCHEC, ERREUR) avec ses critères, et le détail des questions non réussies (réponse obtenue, sources citées, ce qui manque). Il signale surtout les **régressions** par rapport au passage précédent ; la commande se termine alors avec le code 2, utilisable dans un script.

Pour un nouveau domaine (finance, RH…), passer ses questions à `actif: true` une fois ses dossiers indexés et ouverts dans `config/acl.yaml`, et garder les questions « Droits » qui vérifient qu'un groupe ne lit pas les documents d'un autre. Les questions marquées `a_valider: true` ont des attendus proposés, à confirmer ou corriger sur les documents.

## Vidéos et audios : son et image

Chaque vidéo est traitée deux fois : le **son** est transcrit, et des **images** (une toutes les `PBKB_VIDEO_FRAME_EVERY` secondes, images identiques écartées, `PBKB_VIDEO_MAX_FRAMES` au plus) sont décrites par un modèle de vision. Les deux sont citées avec leur horodatage. Les fichiers audio n'ont que la transcription.

**Transcription sans carte graphique** : le service `asr` du `docker-compose.yml` (Speaches, faster-whisper sur processeur). Il ne démarre que si `.env` contient `COMPOSE_PROFILES=asr`.

```bash
docker compose up -d asr
# identifiant exact du modèle large-v3-turbo dans le catalogue, puis téléchargement (une seule fois)
docker compose exec asr curl -s "http://localhost:8000/v1/registry?task=automatic-speech-recognition" | grep -io '"id":"[^"]*large-v3-turbo[^"]*"'
docker compose exec asr curl -s -X POST "http://localhost:8000/v1/models/<identifiant>"
```

Puis dans `.env` : `PBKB_ASR_BASE_URL=http://asr:8000/v1`, `PBKB_ASR_MODEL=<identifiant>`, `PBKB_ASR_API_KEY=none`, et recréer le worker. Si la transcription est trop lente, un modèle `small` va trois à quatre fois plus vite, au prix de la précision.

**Images des vidéos** : `PBKB_VIDEO_VLM_MODEL` désigne un modèle de vision léger (ex. Qwen3-VL-8B dans LM Studio), distinct du modèle d'OCR. Le renseigner suffit à activer la description des images. Sans lui, c'est `PBKB_VLM_MODEL` qui sert, si `PBKB_VLM_USES` contient `videos`.

Tester une vidéo avant la nuit : `docker compose run --rm worker pbkb media-test "/Infos technique/…/video.mp4"` affiche la transcription, les descriptions et les durées, sans rien indexer.

## Modèle de réponse sur IA-Station

IA-Station (projet « Système d'exploitation », dépôt `aisystem`) sert son modèle par une API compatible OpenAI, en HTTPS avec une clé. Le port 8000 (ou 8001 pour un second modèle) reste fermé au réseau : on passe toujours par l'API distante.

1. Sur IA-Station, console, onglet « API distante » : activer l'API, créer une clé nommée `atlas` et télécharger le certificat `ia-station.crt`. La clé ne s'affiche qu'une fois. En ligne de commande :
   ```bash
   sudo ia-api cle-creer atlas --expire 365
   ```
2. Sur AIServer, copier le certificat dans `config/ia-station.crt`, puis tester avec la clé saisie sans l'afficher :
   ```bash
   read -s -p "Clé IA-Station : " K && echo && curl -s --cacert config/ia-station.crt -H "Authorization: Bearer $K" https://<adresse>/v1/models; unset K
   ```
3. Dans `.env` :
   ```
   PBKB_LLM_BASE_URL=https://<adresse>/v1
   PBKB_LLM_MODEL=local
   PBKB_LLM_API_KEY=<la clé>
   PBKB_MODELS_CA_FILE=/app/config/ia-station.crt
   ```
4. Appliquer et vérifier (l'indexation ne démarre pas) :
   ```bash
   docker compose up -d --force-recreate --no-deps bot api
   ```
   ```bash
   docker compose exec api pbkb check
   ```

Le certificat doit porter l'adresse utilisée dans `PBKB_LLM_BASE_URL`. Si l'adresse d'IA-Station change, régénérer le certificat depuis sa console et le recopier. Changer de modèle de réponse ne demande pas de réindexation.

## Indexation immédiate en arrière-plan

Le worker n'indexe que la nuit. Pour indexer tout de suite (après un changement de modèle, par exemple), `indexer.sh` arrête le worker de nuit et lance l'indexation dans un conteneur à part, `mindnc-ingest`, qui continue après la fermeture du SSH :

| Commande | Effet |
|---|---|
| `./indexer.sh` | lance (ou relance) l'indexation ; affiche l'état au bout d'une minute |
| `./indexer.sh etat` | progression, appels réussis, échecs récents |
| `./indexer.sh arreter` | arrête l'indexation ; la suivante reprend là où elle en était |
| `./indexer.sh fin` | remet le worker de nuit, une fois l'indexation terminée |

Le script ne touche qu'au worker et à `mindnc-ingest`. `mindnc-ingest` ne redémarre pas après un redémarrage du serveur : relancer `./indexer.sh` ou `./indexer.sh fin`.

## Changer le compte du bot (ex. @hermes → @atlas)

Matrix ne permet pas de renommer un compte : on en crée un nouveau.

1. Créer le compte sur Synapse : `docker exec -it <conteneur synapse> register_new_matrix_user -c /data/homeserver.yaml -u atlas --no-admin http://localhost:8008`
2. Dans `.env` : `PBKB_MATRIX_USER_ID=@atlas:…`, `PBKB_MATRIX_PASSWORD=…`, `PBKB_MATRIX_BOT_NAMES=Atlas`, `PBKB_MATRIX_DISPLAY_NAME=Atlas`, puis recréer le bot. L'ancienne session est mise de côté automatiquement (`credentials-@hermes….json`) et le bot applique son nom affiché.
3. Inviter le nouveau compte dans les salons (dont le salon de supervision) ; il accepte seul les invitations du serveur. Prévenir les utilisateurs de rouvrir leur conversation privée.
4. Une fois la bascule vérifiée, désactiver l'ancien compte (API admin Synapse, `deactivate`).

## Mise à jour

```bash
cd /opt/mindnc && sudo git pull && sudo bash deploy/installer.sh
```

La base des valeurs (`data/app/facts.db`) se met à jour seule au premier démarrage ; les réglages ajoutés depuis la dernière installation sont facultatifs (valeurs par défaut dans `.env.example`). Après la mise à jour : `docker compose run --rm api pbkb check`, puis une question test à Atlas en message privé.

## En cas de problème

| Symptôme | Où regarder |
| --- | --- |
| Le bot ne répond pas | `docker compose logs -f bot` (connexion Matrix, invitation refusée, clés) |
| « Je n'arrive pas à déchiffrer » | Le bot a perdu ses clés : restaurer `data/app/matrix/`, ou fermer et rouvrir la conversation |
| Réponses vides ou « aucun document » | `pbkb ask … --user` pour tester les droits ; vérifier `config/acl.yaml` et les groupes LDAP |
| Un document existant n'est pas retrouvé (sigle, mot court) | La recherche combine le sens et les mots exacts (texte, nom du fichier et dossier). Ajouter le terme et ses équivalents dans `config/synonymes.yaml` (pris en compte à chaud) ; `PBKB_KEYWORD_SEARCH=false` revient à la seule recherche par le sens |
| Indexation de nuit | `docker compose exec worker pbkb nuit` (bilan de la dernière nuit) ; détail : `docker compose logs worker` et `data/app/ingest_errors.txt` ; le résumé du matin est dans `data/app/resumes/` |
| Conversion DWG en échec | `pbkb check`, ligne « Convertisseur DWG » ; solution de repli : ODA File Converter (voir `.env.example`) |
