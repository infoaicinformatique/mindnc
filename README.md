# Base de connaissances IA Palm Beach — phases 1 et 2

RAG local sur les documents techniques du Palm Beach stockés dans Nextcloud, interrogé depuis le **chat PBCAN** (Element / Matrix).
Mise en œuvre du document *Concept — Base de connaissances IA Palm Beach* (AIC Informatique, nov. 2026).

**Contenu de la phase 1**
- Indexation des **PDF** d'un ou plusieurs dossiers Nextcloud. Le texte natif est extrait sans modèle. Les pages scannées passent par l'OCR d'un modèle de vision (optionnel).
- Indexation incrémentale : seuls les fichiers nouveaux ou modifiés sont retraités (par etag), et les fichiers supprimés sont retirés de l'index.
- Créneau de nuit **00h30–06h00**. Le traitement s'arrête proprement à 6 h et reprend la nuit suivante.
- **Bot « Hermès » dans le chat PBCAN** :
  - il répond en message privé, et dans un salon quand on le mentionne ;
  - il gère le **chiffrement de bout en bout** d'Element ;
  - il identifie la personne par son compte Matrix, créé via la connexion Nextcloud, et lit ses groupes LDAP via l'API OCS de Nextcloud.
- **Droits appliqués dans la base vectorielle** : chaque extrait porte les groupes autorisés et la recherche est filtrée par Qdrant. Un extrait interdit n'est jamais transmis au modèle. Les comptes d'autres serveurs Matrix (fédération) sont refusés.
- Réponses **sourcées** : citations `[n]` avec document, page et lien Nextcloud. Le bot dit « je ne trouve pas » plutôt que d'inventer, et une **contradiction** entre documents est signalée par ⚠️.
- **Serveur MCP** (`/mcp/`) pour **Hermes Agent** et les autres agents, avec un jeton par client et des droits par jeton.

**Contenu de la phase 2**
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
- **Ordre de nuit** : PDF, puis plans, puis vidéos, comme le chargement initial prévu par le concept. Une vidéo interrompue à 6 h est reprise la nuit suivante. Les fichiers sont téléchargés en flux, sans tout charger en mémoire.
- **Retraitement automatique** : un fichier indexé sans OCR, sans vision ou sans transcription est retraité dès que ce traitement est configuré.
- **Prudence des réponses** : les cotes DXF sont présentées comme exactes, et les lectures visuelles et transcriptions comme « à vérifier ».

**Phases suivantes** (non incluses) : vote majoritaire (zooms, deux modèles de vision, croisement DXF), fiches Markdown « cerveau » validées (Obsidian), résumé des contradictions du matin, envoi à Claude des extraits filtrés pour les questions complexes, outil de calcul.

## Architecture

```
            Nextcloud nc.pbcannes.org (WebDAV : PDF ; OCS : groupes LDAP)
               │                                  ▲
               ▼                                  │
worker « night » ──► Qdrant ◄── bot « Hermès » ◄──┴── Synapse matrix.pbcannes.org ◄── Element
   │ embeddings          ▲         (sortant uniquement, E2EE)
   ▼                     │
vLLM (4500 : LLM + embeddings ; 5090 : OCR)       api /mcp/ ◄── Hermes Agent (jeton)
```

### Pourquoi le bot est servi par ce service et non par la passerelle Matrix d'Hermes Agent

Les passerelles de messagerie d'Hermes Agent ne transmettent pas aux outils MCP l'identité de la personne qui écrit. MCP ne propose qu'un en-tête d'identité statique ou lié au profil. On ne pourrait donc pas garantir qu'un serveur de salle ne reçoive jamais un plan de sécurité.

Le bot de ce service applique donc les droits de la personne réelle. Hermes Agent garde l'accès à la base via MCP, dans les limites de son jeton, pour ses propres tâches : analyses, tâches de nuit, etc.

## Installation (VM d'Hermès sur l'EPYC)

### 1. Prérequis
- Docker et Docker Compose.
- Des endpoints compatibles OpenAI joignables depuis la VM :
  - un **LLM** sur la RTX PRO 4500 (vLLM) ;
  - un modèle d'**embeddings**, par exemple `Qwen/Qwen3-Embedding-4B` (`vllm serve … --task embed`) ;
  - optionnel : un modèle de **vision** sur les 5090 pour l'OCR des scans, la lecture des plans et les images des vidéos ;
  - optionnel : un modèle de **transcription** (Whisper large-v3 ou Voxtral) servi par vLLM sur les 5090.
- Un **compte de service Nextcloud** (`svc-hermes`) qui a accès en lecture seule aux dossiers de la base, avec un mot de passe d'application. Il faut aussi un compte admin ou sous-admin pour lire les groupes des utilisateurs.

### 2. Compte Matrix du bot
Sur le serveur Synapse, créez le compte du bot :
```bash
register_new_matrix_user -c /data/homeserver.yaml -u hermes --no-admin http://localhost:8008
```
Si Synapse n'accepte que la connexion par Nextcloud (OIDC) et refuse les mots de passe, il faut un jeton d'accès. Obtenez-le avec un compte administrateur Synapse :
```bash
curl -X POST -H "Authorization: Bearer <jeton-admin>" https://matrix.pbcannes.org/_synapse/admin/v1/users/@hermes:pbcannes.org/login -d '{}'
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

Par défaut, `@jdupont:pbcannes.org` correspond à l'utilisateur Nextcloud `jdupont`. Listez les exceptions dans `config/matrix_users.yaml`.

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

### 5. Utilisation dans le chat
- **En privé** : ouvrez une discussion avec `@hermes:pbcannes.org` et posez votre question.
- **Dans un salon** : invitez le bot, puis écrivez « Hermès : … » ou mentionnez-le.
- Le bot accepte automatiquement les invitations des comptes du Palm Beach et refuse les autres.

### 6. Hermes Agent (MCP)
Créez un jeton aux droits voulus, puis ajoutez l'entrée affichée dans `config/mcp_tokens.yaml` :
```bash
docker compose run --rm api pbkb mcp-token --name hermes --groups kb-technique
```
Placez le jeton dans `~/.hermes/.env` sous le nom `PBKB_MCP_TOKEN`, puis ajoutez `deploy/hermes-config.yaml` à `~/.hermes/config.yaml`.
Hermes dispose alors des outils `mcp_palmbeach_kb_search_documents` et `mcp_palmbeach_kb_ask`.
Pour le reverse proxy du MCP, voir `deploy/nginx-kb.conf` (réseau interne uniquement).

## Développement
```bash
python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```
```bash
pytest
```
Tests réels contre un Synapse de test (comptes `hermes`, `jdupont`, `intrus`, mot de passe `pw-<nom>`) :
```bash
PBKB_TEST_HS=http://127.0.0.1:8008 PBKB_TEST_SERVER=pbcannes.test pytest tests/test_matrix_live.py
```
