# Base de connaissances IA Palm Beach — phase 1 (MVP)

RAG local sur les documents techniques du Palm Beach stockés dans Nextcloud.
Mise en œuvre du document *Concept — Base de connaissances IA Palm Beach* (AIC Informatique, nov. 2026).

**Contenu de la phase 1**
- Indexation des **PDF** d'un ou plusieurs dossiers Nextcloud. Le texte natif est extrait sans modèle. Les pages scannées passent par l'OCR d'un modèle de vision (optionnel).
- Indexation incrémentale : seuls les fichiers nouveaux ou modifiés sont retraités (par etag), et les fichiers supprimés sont retirés de l'index.
- Créneau de nuit **00h30–06h00**. Le traitement s'arrête proprement à 6 h et reprend la nuit suivante.
- **Bot « Hermès » dans Nextcloud Talk**. L'utilisateur est identifié par sa session Nextcloud et ses groupes LDAP sont lus via l'API OCS.
- **Droits appliqués dans la base vectorielle** : chaque extrait porte les groupes autorisés et la recherche est filtrée par Qdrant. Un extrait interdit n'est jamais transmis au modèle.
- Réponses **sourcées** : citations `[n]` avec document, page et lien Nextcloud. Le bot dit « je ne trouve pas » plutôt que d'inventer, et une **contradiction** entre documents est signalée par ⚠️.
- **Serveur MCP** (`/mcp/`) pour **Hermes Agent** et les autres agents, avec un jeton par client et des droits par jeton.

**Phases suivantes** (non incluses) : AutoCAD DWG→DXF, vidéos et audios (Whisper/Voxtral), vote majoritaire, fiches Markdown « cerveau » validées (Obsidian), résumé des contradictions du matin, envoi à Claude des extraits filtrés pour les questions complexes, outil de calcul.

## Architecture

```
Nextcloud (WebDAV, OCS, Talk)
   │  PDF                  ▲ réponses signées         ▲ groupes LDAP
   ▼                       │                          │
worker « night » ──► Qdrant ◄── api : /talk/webhook (bot Hermès)
   │ embeddings              ▲     /mcp/  ◄── Hermes Agent (jeton)
   ▼                         │
vLLM (4500 : LLM + embeddings ; 5090 : vision/OCR)
```

### Pourquoi le bot Talk est servi par ce service et non par le plugin Talk d'Hermes Agent

Les plugins Nextcloud Talk d'Hermes Agent (`nextcloud-talk`, `nextcloud-talk-platform`) ne transmettent pas aux outils MCP l'identité de la personne qui pose la question. MCP ne propose qu'un en-tête d'identité statique ou lié au profil. Il serait donc impossible de garantir qu'un serveur de salle ne reçoive jamais un plan de sécurité.

Ce service reçoit donc lui-même le webhook Talk et applique les droits de l'utilisateur réel. Hermes Agent garde l'accès à toute la base via MCP, dans les limites de son jeton, pour ses propres tâches : analyses, tâches de nuit, autres canaux.

## Installation (VM d'Hermès sur l'EPYC)

### 1. Prérequis
- Docker et Docker Compose.
- Des endpoints compatibles OpenAI joignables depuis la VM :
  - un **LLM** sur la RTX PRO 4500 (vLLM) ;
  - un modèle d'**embeddings**, par exemple `Qwen/Qwen3-Embedding-4B` (`vllm serve … --task embed`) ;
  - optionnel : un modèle de **vision** sur les 5090 pour l'OCR des scans.
- Un **compte de service Nextcloud** (`svc-hermes`) qui a accès en lecture seule aux dossiers de la base, avec un mot de passe d'application. Il faut aussi un compte admin ou sous-admin pour lire les groupes des utilisateurs.

### 2. Configuration
```bash
cp .env.example .env
cp config/acl.example.yaml config/acl.yaml
cp config/mcp_tokens.example.yaml config/mcp_tokens.yaml
```
Complétez `.env`, puis adaptez `config/acl.yaml` (dossiers → groupes LDAP).
Une règle sur un sous-dossier **remplace** celle du parent. Sans règle, l'accès est refusé à tous, sauf à `admin_groups`.

### 3. Démarrage et vérification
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

### 4. Reverse proxy
Voir `deploy/nginx-kb.conf`. `/talk/webhook` doit être joignable par le serveur Nextcloud. `/mcp/` doit être réservé au réseau interne.

### 5. Bot Talk
Sur le serveur Nextcloud, installez le bot avec le même secret que `PBKB_TALK_BOT_SECRET` (générez-le avec `openssl rand -hex 32`) :
```bash
sudo -u www-data php occ talk:bot:install "Hermès" "<secret>" "https://kb.palmbeach.example/talk/webhook" "Assistant technique du Palm Beach" --feature webhook --feature response
```
Récupérez ensuite l'identifiant du bot :
```bash
sudo -u www-data php occ talk:bot:list
```
Puis activez le bot dans un salon :
```bash
sudo -u www-data php occ talk:bot:setup <bot-id> <jeton-du-salon>
```
Les modérateurs peuvent aussi l'activer eux-mêmes dans *Paramètres de la conversation → Bots*.

### 6. Hermes Agent (MCP)
Créez un jeton aux droits voulus, puis ajoutez l'entrée affichée dans `config/mcp_tokens.yaml` :
```bash
docker compose run --rm api pbkb mcp-token --name hermes --groups kb-technique
```
Placez le jeton dans `~/.hermes/.env` sous le nom `PBKB_MCP_TOKEN`, puis ajoutez `deploy/hermes-config.yaml` à `~/.hermes/config.yaml`.
Hermes dispose alors des outils `mcp_palmbeach_kb_search_documents` et `mcp_palmbeach_kb_ask`.

## Développement
```bash
python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```
```bash
pytest
```
Les tests couvrent les droits, l'aiguillage natif/OCR, le découpage, l'indexation incrémentale, la signature Talk, le bot de bout en bout et le MCP avec un vrai client.
