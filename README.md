# Base de connaissances IA Palm Beach — phases 1 à 3

RAG local sur les documents techniques du Palm Beach stockés dans Nextcloud, interrogé depuis le **chat PBCAN** (Element / Matrix).
Mise en œuvre du document *Concept — Base de connaissances IA Palm Beach* (AIC Informatique, nov. 2026).

**Contenu de la phase 1**
- Indexation des **PDF** d'un ou plusieurs dossiers Nextcloud. Le texte natif est extrait sans modèle. Les pages scannées passent par l'OCR d'un modèle de vision (optionnel).
- Indexation incrémentale : seuls les fichiers nouveaux ou modifiés sont retraités (par etag), et les fichiers supprimés sont retirés de l'index.
- **Nuit d'indexation 00h30–06h30**, avec `ia-nuit` sur IA-Station : pendant ce créneau, les deux RTX 5090 sont réservées à l'indexation, sans service de discussion. Atlas attend que le modèle de nuit réponde (`PBKB_NIGHT_READY_MINUTES`), puis lui envoie beaucoup de requêtes en même temps : pages scannées, vues de plans et images de vidéos (`PBKB_GPU_WORKERS`, 16), relevé et vote page par page (`PBKB_FACTS_WORKERS`, 4). Le traitement s'arrête proprement 10 minutes avant la fin et reprend la nuit suivante. Le résumé du matin s'ouvre sur le bilan de la nuit (durée, fichiers vus, indexés et inchangés, erreurs par type, fichiers restants et nombre de nuits estimé), aussi lisible par `pbkb nuit` et l'outil MCP `etat_indexation`. Une fois le chargement initial terminé, on raccourcit le créneau des deux côtés.
- **Bot « Atlas » dans le chat PBCAN** :
  - il répond en message privé, et dans un salon quand on le mentionne ;
  - il gère le **chiffrement de bout en bout** d'Element ;
  - il identifie la personne par son compte Matrix, créé via la connexion Nextcloud, et lit ses groupes LDAP via l'API OCS de Nextcloud.
- **Droits appliqués dans la base vectorielle** : chaque extrait porte les groupes autorisés et la recherche est filtrée par Qdrant. Un extrait interdit n'est jamais transmis au modèle. Les comptes d'autres serveurs Matrix (fédération) sont refusés.
- **Salons : droits communs à tous les membres**. Une réponse dans un salon est lue par tous ses membres : Atlas n'y utilise que les documents lisibles par chacun d'eux, présents et invités. Un membre dont il ne connaît pas les droits n'a droit à rien. En message privé, seuls les droits du demandeur comptent. Les autres bots se déclarent dans `PBKB_MATRIX_ROOM_IGNORED_MEMBERS`.
- Réponses **sourcées** : citations `[n]` avec document, page et lien Nextcloud. Le bot dit « je ne trouve pas » plutôt que d'inventer, et une **contradiction** entre documents est signalée par ⚠️.
- **Serveur MCP** (`/mcp/`) pour **Hermes Agent** et les autres agents, avec un jeton par client et des droits par jeton.

**Contenu de la phase 2**
- **Documents bureautiques** : Word `.docx` (une unité par partie, délimitée par les titres, tableaux et en-têtes compris), anciens `.doc` (via `antiword`, inclus dans l'image), Excel `.xlsx`/`.xlsm` (une unité par feuille visible, valeurs calculées) et texte `.txt`/`.csv`/`.log` (UTF-8 ou Windows-1252). Lecture directe, sans modèle.
- **Plans AutoCAD (DWG, DXF)** : le DWG est converti en DXF (LibreDWG, inclus dans l'image, ou ODA File Converter). Le DXF fournit sans modèle les valeurs exactes :
  - textes par calque ;
  - **cotes avec leur valeur mesurée** (et la valeur réelle quand le texte de cote est forcé) ;
  - **symboles (blocs) comptés avec leurs attributs** (repère, référence, adresse IP…) ;
  - calques et unités ;
  - une unité citable par présentation (« espace objet », « présentation A1 »).

  Si un modèle de vision est configuré, chaque présentation est aussi rendue en image (A3) et décrite.
- **Vidéos et audios** (mp4, mov, mkv, avi, webm, mp3, wav, m4a, ogg, flac…) :
  - transcription horodatée par Whisper ou Voxtral (endpoint `/v1/audio/transcriptions` de vLLM), en tronçons de 10 min ;
  - une image toutes les 30 s analysée par le modèle de vision, les images quasi identiques étant écartées ;
  - citations par horodatage (« visite TGBT.mp4, 02:15–03:10 », « image à 04:30 »).
- **Ordre de nuit** : fiches, documents Word/Excel/texte (sans carte graphique), PDF, plans, puis vidéos : la base est utile dès la première nuit. Une vidéo interrompue en fin de créneau est reprise la nuit suivante. Les fichiers sont téléchargés en flux, sans tout charger en mémoire.
- **Retraitement automatique** : un fichier indexé sans OCR, sans vision ou sans transcription est retraité dès que ce traitement est configuré.
- **Prudence des réponses** : les cotes DXF sont présentées comme exactes, et les lectures visuelles et transcriptions comme « à vérifier ».

**Contenu de la phase 3 (fiabilité)**
- **Fiches Markdown validées** (couche « cerveau ») :
  - une fiche par équipement ou par local, dans `/Base de connaissances/_Cerveau`, modifiable dans Obsidian ;
  - une fiche `statut: validé` est la version officielle : elle sort en premier dans les recherches et prime dans les réponses ;
  - `pbkb fiche-brouillon "SW-B2" --deposer` prépare un brouillon à partir des valeurs relevées, avec les points à trancher.
- **Relevé des valeurs** (adresse IP, emplacement, référence, cote, puissance…) :
  - par le gros modèle de nuit pour les textes ;
  - par lecture directe des attributs de blocs pour les DXF, valeurs exactes ;
  - les valeurs équivalentes sont reconnues comme identiques (« 2,85 m » = « 2850 mm », « 010.000.012.005 » = « 10.0.12.5 », « @IP » = « adresse IP »).
- **Vote majoritaire** sur les pages lues à partir d'une image (scans, plans rendus) :
  - chaque valeur est relue par la lecture OCR, le modèle de vision sur l'image entière, 4 zooms agrandis, un second modèle de vision s'il est configuré, et le DXF quand il existe ;
  - accord → « confirmée », DXF → « exacte », égalité → « désaccord », signalé ;
  - seuls les documents nouveaux ou modifiés passent au vote.
- **Contradictions** :
  - toute valeur différente d'un document à l'autre pour un même équipement est relevée, et un écart avec une fiche validée est signalé comme tel ;
  - une contradiction se referme d'elle-même quand les documents sont corrigés ;
  - `pbkb contradictions` les liste, et Hermes Agent y accède par l'outil MCP `list_contradictions`.
- **Résumé du matin** :
  - publié par le bot dans le salon Matrix configuré, et déposé dans Nextcloud si demandé ;
  - il donne les nouvelles contradictions avec leurs sources, celles qui sont résolues et les valeurs en désaccord ;
  - il est écrit avant la fin du créneau de nuit.
- **Réponses** : elles indiquent le statut des valeurs (« valeur confirmée », « à confirmer », contradiction connue).
- **Outil de calcul** : le modèle ne calcule jamais lui-même. Il écrit un bloc de calcul que l'outil exécute de façon sûre (aucun code arbitraire), et la réponse affiche les valeurs relevées avec leurs sources, puis le calcul et le résultat.
- **Questions complexes → Claude**, quand la question demande une analyse, une comparaison ou une synthèse, ou quand le modèle local le demande :
  - l'utilisateur est prévenu (20 à 30 secondes) ;
  - seuls des extraits **filtrés** sont envoyés : les dossiers ou groupes sensibles (Sécurité) sont exclus, et les mots de passe, codes d'accès, clés et jetons sont masqués ;
  - chaque envoi est journalisé dans `data/claude_audit.jsonl` (qui, quand, quels documents, combien de masquages), sans le texte ;
  - si Claude est indisponible, la réponse est produite en local.

- **Relecture des désaccords** : les nuits suivantes, une valeur restée en désaccord est relue sur l'image de sa page, avec la question précise (« adresse IP de SW-B2 ? ») : image entière, zooms plus fins (3 × 3) et second modèle de vision. Deux lectures d'accord à la majorité tranchent (« confirmée », ou « exacte » si elle rejoint le DXF). Sinon elle est relue la nuit suivante, 3 nuits au plus (`PBKB_VOTE_REREAD_MAX_TRIES`), 40 valeurs par nuit au plus (`PBKB_VOTE_REREAD_MAX_VALUES`). Une valeur déjà tranchée par une fiche validée n'est pas relue.

- **Qualité des réponses** : `pbkb qualite` pose un jeu de questions types (`config/questions-qualite.yaml`, tous domaines, droits compris), note chaque réponse (sources retrouvées et citées, mots attendus, refus) et signale les régressions par rapport au passage précédent (voir DEPLOIEMENT.md).

- **Banc d'essai** : `pbkb banc-essai <dossiers>` passe une dizaine de vrais documents par toute la chaîne de nuit, sans rien indexer, et mesure, avec un fichier de vérité, la part des valeurs annoncées fiables qui sont justes (voir DEPLOIEMENT.md).

**Limites connues** : une valeur toujours sans majorité après les relectures reste à trancher dans une fiche, ou en corrigeant le document (il est alors retraité). La relecture concerne les PDF et les vues de plans ; elle passe après l'indexation de la nuit, donc seulement s'il reste du temps avant la fin du créneau. Le rapprochement des équipements se fait par leur nom normalisé, d'où l'intérêt des alias dans les fiches (`alias: [SW-B2]`).

## Architecture

```
            Nextcloud nc.pbcannes.org (WebDAV : PDF ; OCS : groupes LDAP)
               │                                  ▲
               ▼                                  │
worker « night » ──► Qdrant ◄── bot « Atlas » ◄──┴── Synapse matrix.pbcannes.org ◄── Element
   │ embeddings          ▲         (sortant uniquement, E2EE)
   ▼                     │
vLLM (4500 : LLM + embeddings ; 5090 : OCR)       api /mcp/ ◄── Hermes Agent (jeton)
```

### Pourquoi le bot est servi par ce service et non par la passerelle Matrix d'Hermes Agent

Les passerelles de messagerie d'Hermes Agent ne transmettent pas aux outils MCP l'identité de la personne qui écrit. MCP ne propose qu'un en-tête d'identité statique ou lié au profil. On ne pourrait donc pas garantir qu'un serveur de salle ne reçoive jamais un plan de sécurité.

Le bot de ce service applique donc les droits de la personne réelle. Hermes Agent garde l'accès à la base via MCP, dans les limites de son jeton, pour ses propres tâches : analyses, tâches de nuit, etc.

## Installation (VM d'Atlas sur l'EPYC)

> Guide pas à pas et script d'installation vérifié : voir **[DEPLOIEMENT.md](DEPLOIEMENT.md)** et `deploy/installer.sh`.

### 1. Prérequis
- Docker et Docker Compose.
- Des endpoints compatibles OpenAI joignables depuis la VM :
  - un **LLM** sur la RTX PRO 4500 (vLLM) ;
  - un modèle d'**embeddings**, par exemple `Qwen/Qwen3-Embedding-4B` (`vllm serve … --task embed`) ;
  - optionnel : un modèle de **vision** sur les 5090 pour l'OCR des scans, la lecture des plans et les images des vidéos ;
  - optionnel : un modèle de **transcription** (Whisper large-v3 ou Voxtral) servi par vLLM sur les 5090 ;
  - optionnel : le **gros modèle de réflexion** de nuit (ex. DeepSeek via llama.cpp sur l'EPYC) pour le relevé des valeurs ;
  - optionnel : une **clé API Anthropic** (`ANTHROPIC_API_KEY`) pour les questions complexes, avec `PBKB_CLAUDE_ENABLED=true`.
- Un **compte de service Nextcloud** (`svc-hermes`) qui a accès en lecture seule aux dossiers de la base, avec un mot de passe d'application. Il faut aussi un compte admin ou sous-admin pour lire les groupes des utilisateurs.

### 2. Compte Matrix du bot
Sur le serveur Synapse, créez le compte du bot :
```bash
register_new_matrix_user -c /data/homeserver.yaml -u atlas --no-admin http://localhost:8008
```
Si Synapse n'accepte que la connexion par Nextcloud (OIDC) et refuse les mots de passe, il faut un jeton d'accès. Obtenez-le avec un compte administrateur Synapse :
```bash
curl -X POST -H "Authorization: Bearer <jeton-admin>" https://matrix.pbcannes.org/_synapse/admin/v1/users/@atlas:matrix.pbcannes.org/login -d '{}'
```
Mettez le jeton obtenu dans `PBKB_MATRIX_ACCESS_TOKEN` (au lieu de `PBKB_MATRIX_PASSWORD`).

Le bot crée son appareil de chiffrement au premier démarrage. Ses clés sont dans `data/app/matrix/` : **sauvegardez ce dossier**, sinon le bot ne pourra plus lire les anciens échanges chiffrés.

### 3. Configuration
```bash
cp .env.example .env
cp config/acl.example.yaml config/acl.yaml
cp config/mcp_tokens.example.yaml config/mcp_tokens.yaml
cp config/matrix_users.example.yaml config/matrix_users.yaml
```
Complétez `.env`, puis adaptez `config/acl.yaml` (dossiers → groupes LDAP).
Une règle sur un sous-dossier **remplace** celle du parent. Sans règle, l'accès est refusé à tous, sauf à `admin_groups`.
La base couvre tous les domaines (technique, finance, RH, direction…) : un domaine = un dossier + une règle + des groupes. Marche à suivre et tests par profil : `deploy/nouveau-domaine.md`.

Par défaut, `@jdupont:matrix.pbcannes.org` correspond à l'utilisateur Nextcloud `jdupont`. Listez les exceptions dans `config/matrix_users.yaml`.

### 4. Démarrage et vérification
```bash
docker compose up -d --build
```
```bash
docker compose run --rm api pbkb check
```
```bash
docker compose run --rm api pbkb ingest
```
La commande `ingest` lance une première indexation immédiate. Pour le chargement initial des gros volumes, lancez-la le week-end. Le service `worker` prend ensuite le relais chaque nuit.

Pour tester une question avec les droits d'un utilisateur :
```bash
docker compose run --rm api pbkb ask "Hauteur sous plafond du salon Croisette ?" --user jdupont
```
Pour voir les droits sans poser de question : `pbkb droits` (bilan par domaine), `pbkb droits --user <identifiant ou e-mail>` (ce que voit une personne), `pbkb droits --profils config/profils.yaml` (un compte de test par profil, code de sortie 1 en cas d'écart).

### 5. Utilisation dans le chat
- **En privé** : ouvrez une discussion avec `@atlas:matrix.pbcannes.org` et posez votre question.
- **Dans un salon** : invitez le bot, puis écrivez « Atlas : … » ou mentionnez-le.
- Le bot accepte automatiquement les invitations des comptes du Palm Beach et refuse les autres.

### 6. Hermes Agent (MCP)
Créez un jeton aux droits voulus, puis ajoutez l'entrée affichée dans `config/mcp_tokens.yaml` :
```bash
docker compose run --rm api pbkb mcp-token --name hermes --groups kb-technique
```
Placez le jeton dans `~/.hermes/.env` sous le nom `PBKB_MCP_TOKEN`, puis ajoutez `deploy/hermes-config.yaml` à `~/.hermes/config.yaml`.
Hermes dispose alors des outils `mcp_palmbeach_kb_search_documents` et `mcp_palmbeach_kb_ask`.
Pour le reverse proxy du MCP, voir `deploy/nginx-kb.conf` (réseau interne uniquement).

### 7. Open WebUI (MCP, droits par personne)
Open WebUI est partagé par plusieurs personnes : son jeton est **délégué**. À chaque appel, Open WebUI indique l'e-mail de la personne connectée, et le serveur applique les groupes Nextcloud du compte qui a cette adresse, comme Atlas dans le chat. Un nouveau domaine (finance…) s'ouvre donc par une simple règle dans `config/acl.yaml`, pour tous les clients à la fois.
```bash
docker compose run --rm api pbkb mcp-token --name openwebui --delegue
```
Ajoutez l'entrée affichée dans `config/mcp_tokens.yaml`. Côté Open WebUI :
- variable d'environnement `ENABLE_FORWARD_USER_INFO_HEADERS=true` (envoie `X-OpenWebUI-User-Email`), puis redémarrage ;
- inscription libre fermée (`ENABLE_SIGNUP=false`), et adresses des comptes identiques à celles de Nextcloud ;
- Administration › Réglages › Intégrations : type « MCP (Streamable HTTP) », URL `http://kb.pbcannes.org/mcp/` (avec le `/` final), authentification Bearer avec le jeton ;
- modèle : outil coché, « Function Calling » sur Native.

Sans en-tête, ou si aucun compte Nextcloud (ou plusieurs) n'a cette adresse, rien n'est visible. Le serveur fait confiance à l'en-tête parce que seul Open WebUI détient le jeton : ne le copiez nulle part ailleurs.

**Mieux, sans secret partagé : connexion par Authentik.** Open WebUI transmet le jeton d'accès Authentik de la personne ; pbkb le vérifie (`PBKB_OIDC_ISSUER`, `PBKB_OIDC_AUDIENCE`) et applique les groupes Nextcloud du compte qui a son e-mail. Réglages complets : `deploy/authentik-openwebui.md`.

### 8. Retours des utilisateurs (👍/👎 d'Open WebUI)
`pbkb retours` fait le point sur les avis donnés aux réponses dans Open WebUI : taux de satisfaction, motifs des 👎, et la liste des questions qui ont échoué (question, motif, commentaire, début de la réponse, documents cités). Une réponse 👎 sans aucun document cité signale souvent un document absent, non indexé ou mal trouvé.

Confidentialité : Open WebUI garde une copie de toute la conversation avec chaque avis. Le rapport n'en reprend que la question notée et 300 caractères de la réponse ; ni nom, ni e-mail, ni titre, ni reste de la conversation. Comme les questions peuvent toucher tous les domaines (finance…), le rapport est à réserver aux administrateurs.

**Une fois, sans clé** : Administration › Évaluations › Exporter, copier le fichier dans `data/app/` puis
```bash
docker compose run --rm api pbkb retours --fichier data/export.json --jours 30
```
**Chaque semaine** : dans Open WebUI, autoriser les clés d'API (Administration › Réglages › Général), créer une clé avec un compte administrateur (Réglages › Compte), puis dans `.env` :
```
PBKB_OPENWEBUI_URL=https://ia.pbcannes.org
PBKB_OPENWEBUI_API_KEY=sk-...
PBKB_FEEDBACK_MODEL=<identifiant du modèle « Assistant documents Palm Beach », vide = tous>
PBKB_FEEDBACK_NEXTCLOUD_DIR=<dossier Nextcloud réservé aux administrateurs, facultatif>
```
et une ligne de cron sur le serveur (lundi 7 h) :
```
0 7 * * 1  cd /opt/docker/mindnc && docker compose run --rm api pbkb retours --deposer >/dev/null 2>&1
```
Les rapports sont dans `data/app/retours/` (les 26 derniers sont gardés). Sans `--deposer`, rien ne part vers Nextcloud.

## Développement
```bash
python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```
```bash
pytest
```
Tests réels contre un Synapse de test (comptes `atlas`, `jdupont`, `intrus`, mot de passe `pw-<nom>`) :
```bash
PBKB_TEST_HS=http://127.0.0.1:8008 PBKB_TEST_SERVER=pbcannes.test pytest tests/test_matrix_live.py
```
