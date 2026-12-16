"""Configuration chargée depuis les variables d'environnement (préfixe PBKB_) ou le fichier .env."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PBKB_", env_file=".env", extra="ignore")

    # --- Nextcloud -------------------------------------------------------
    nextcloud_url: str = "https://cloud.example.com"
    # Compte de service en lecture seule sur les dossiers indexés (mot de passe d'application).
    nextcloud_user: str = "svc-hermes"
    # Login du compte de service, s'il diffère de son identifiant interne (comptes LDAP/AD :
    # l'identifiant interne est souvent l'objectGUID, alors que le mot de passe d'application
    # est rattaché au login). Vide = nextcloud_user.
    nextcloud_login: str = ""
    nextcloud_app_password: str = ""
    # Dossiers à indexer, relatifs à la racine du compte de service, séparés par des virgules.
    nextcloud_roots: str = "/Base de connaissances"
    # Compte admin (ou sous-admin) pour lire les groupes LDAP d'un utilisateur via l'API OCS.
    # Laisser vide pour réutiliser le compte de service (il doit alors pouvoir lister les groupes).
    nextcloud_admin_user: str = ""
    nextcloud_admin_app_password: str = ""
    verify_tls: bool = True

    # --- Bot Matrix (chat PBCAN) ----------------------------------------
    matrix_homeserver: str = "https://matrix.pbcannes.org"
    matrix_user_id: str = "@atlas:matrix.pbcannes.org"
    matrix_password: str = ""  # utilisé à la première connexion seulement (jeton conservé ensuite)
    # Variante si la connexion par mot de passe est désactivée sur Synapse (OIDC seul) :
    # jeton obtenu via l'API admin Synapse (POST /_synapse/admin/v1/users/<id>/login).
    matrix_access_token: str = ""
    matrix_store_path: str = "data/matrix"  # clés de chiffrement du bot : à sauvegarder
    matrix_bot_names: str = "Atlas"  # noms auxquels le bot réagit dans un salon
    # Dans un salon, Atlas n'utilise que les documents lisibles par TOUS ses membres. Comptes à ne pas
    # compter (autres bots, comptes techniques), séparés par des virgules ; un membre inconnu n'a droit à rien.
    matrix_room_ignored_members: str = ""
    # Bots autorisés à poser une question à Atlas pour une personne (ex. l'Assistant IA), séparés par
    # des virgules. Seulement dans un salon, en réponse au message d'une personne connue : Atlas répond
    # avec les droits de cette personne, limités comme toujours à ce que tous les membres peuvent lire.
    matrix_relay_bots: str = ""
    matrix_relay_max_per_hour: int = 3  # relais au plus par fil (ou par message d'origine) et par heure
    matrix_display_name: str = "Atlas"  # nom affiché dans Element, appliqué au démarrage (vide = inchangé)
    matrix_user_map_file: str = "config/matrix_users.yaml"  # exceptions @mxid → uid Nextcloud

    @property
    def matrix_server_name(self) -> str:
        return self.matrix_user_id.split(":", 1)[1]

    # --- Modèles (endpoints compatibles OpenAI : vLLM, llama.cpp, …) ----
    llm_base_url: str = "http://rtx4500:8000/v1"
    llm_api_key: str = "local"
    llm_model: str = "Qwen/Qwen3-30B-A3B-Instruct-2507"
    llm_max_tokens: int = 4096  # budget de la réponse (réflexion comprise pour les modèles qui réfléchissent)
    llm_no_think: bool = False  # true : désactive la réflexion des modèles Qwen3 (« /no_think »), plus rapide
    llm_timeout: int = 300
    # Paramètres supplémentaires envoyés au serveur de modèles, en JSON (ex. {"reasoning_effort": "low"})
    llm_extra_json: str = ""
    # Certificat à approuver pour les serveurs de modèles en HTTPS auto-signé (ex. ia-station.crt)
    models_ca_file: str = ""

    @property
    def llm_extra(self) -> dict:
        import json

        return json.loads(self.llm_extra_json) if self.llm_extra_json.strip() else {}
    embed_base_url: str = "http://rtx4500:8001/v1"
    embed_api_key: str = "local"
    embed_model: str = "Qwen/Qwen3-Embedding-4B"
    # Consigne placée devant les QUESTIONS seulement (recommandée par Qwen3-Embedding ; vide pour nomic, bge-m3)
    embed_query_prefix: str = ""
    embed_timeout: int = 600  # secondes ; un service d'embeddings sur processeur peut être lent
    embed_batch: int = 16  # passages envoyés par requête d'embeddings
    # Modèle de vision pour l'OCR des pages scannées (vide = OCR désactivé, pages ignorées).
    vlm_base_url: str = "http://rtx5090:8000/v1"
    vlm_api_key: str = "local"
    vlm_model: str = ""
    # Usages du modèle de vision : ocr (pages scannées), plans (description des plans AutoCAD),
    # videos (images des vidéos). Ex. « ocr » pour ne lire que les scans.
    vlm_uses: str = "ocr,plans,videos"
    vlm_max_tokens: int = 4096
    # Taille maximale d'une image envoyée au modèle de vision (pixels). Au-delà, la page est réduite
    # et/ou découpée en tuiles (au plus PBKB_VLM_MAX_IMAGE_TILES). 0 = pas de limite.
    vlm_max_image_pixels: int = 9_000_000
    vlm_max_image_tiles: int = 4
    vlm_extra_json: str = ""  # comme PBKB_LLM_EXTRA_JSON (vide = mêmes paramètres que le modèle de réponse)

    @property
    def vlm_extra(self) -> dict:
        import json

        return json.loads(self.vlm_extra_json) if self.vlm_extra_json.strip() else self.llm_extra

    def vlm_for(self, use: str) -> bool:
        return use in {u.strip() for u in self.vlm_uses.split(",")}

    # Modèle de vision propre aux images des vidéos (vide = celui de PBKB_VLM_MODEL). Un modèle léger
    # (ex. Qwen3-VL-8B) suffit pour décrire une image et va bien plus vite que le modèle d'OCR.
    # Le renseigner active la description des images des vidéos, même si « videos » manque dans PBKB_VLM_USES.
    video_vlm_base_url: str = ""  # vide = PBKB_VLM_BASE_URL
    video_vlm_api_key: str = ""  # vide = PBKB_VLM_API_KEY
    video_vlm_model: str = ""
    video_vlm_max_tokens: int = 1500

    # Transcription audio/vidéo (Whisper ou Voxtral via vLLM ; vide = transcription désactivée)
    asr_base_url: str = "http://rtx5090:8002/v1"
    asr_api_key: str = "local"
    asr_model: str = ""
    asr_language: str = "fr"
    audio_segment_seconds: int = 600

    # --- Phase 2 : AutoCAD et vidéos -----------------------------------
    # Commande de conversion DWG → DXF ({input}, {output}, {outdir}, {indir}, {name} remplacés).
    dwg_converter_cmd: str = "dwg2dxf --as r2018 -y -o {output} {input}"
    cad_render_dpi: int = 150
    video_frame_every: int = 30  # une image analysée toutes les N secondes au plus
    video_max_frames: int = 40
    max_file_mb: int = 8000  # au-delà, le fichier est ignoré (signalé dans le rapport)

    # --- Phase 3 : fiabilité ---------------------------------------------
    # Fiches Markdown validées (couche « cerveau », éditables dans Obsidian), séparées par des virgules
    fiche_dirs: str = "/Base de connaissances/_Cerveau"
    facts_enabled: bool = True  # relevé des valeurs, vote majoritaire, contradictions (nuit)
    facts_db: str = "data/facts.db"
    # Gros modèle de réflexion pour le relevé des valeurs (nuit) ; vide = modèle de réponse
    reason_base_url: str = ""
    reason_api_key: str = "local"
    reason_model: str = ""
    # Second modèle de vision pour le vote (vide = vote avec un seul modèle + zooms)
    vlm2_base_url: str = ""
    vlm2_api_key: str = "local"
    vlm2_model: str = ""
    vote_zoom: bool = True
    vote_max_image_pages: int = 30
    # Relecture ciblée des valeurs en désaccord, les nuits suivantes (0 = jamais relues)
    vote_reread_max_tries: int = 3
    vote_reread_max_values: int = 40  # valeurs relues au plus par nuit
    # Questions complexes → Claude (Anthropic), sur extraits filtrés ; clé dans ANTHROPIC_API_KEY
    claude_enabled: bool = False
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "high"
    claude_excluded_paths: str = "/Base de connaissances/Sécurité"
    claude_excluded_groups: str = "kb-securite"
    # Résumé du matin
    summary_dir: str = "data/resumes"
    # Salon Matrix de supervision où le bot signale ses erreurs (vide = journal seulement)
    alert_room: str = ""
    summary_room: str = ""  # salon Matrix (ex. !abc:matrix.pbcannes.org ou #base-connaissances:matrix.pbcannes.org)
    summary_groups: str = ""  # ne montrer que les documents de ces groupes (vide = tout)
    summary_nextcloud_dir: str = ""  # dépôt du résumé dans Nextcloud (ex. /Base de connaissances/_Cerveau/_Résumés)
    # Retours des utilisateurs d'Open WebUI (👍/👎) : `pbkb retours`
    openwebui_url: str = ""  # ex. https://ia.pbcannes.org
    openwebui_api_key: str = ""  # clé d'API d'un administrateur d'Open WebUI (lecture des évaluations)
    feedback_model: str = ""  # ne garder que les modèles dont l'identifiant contient ce texte (vide = tous)
    feedback_dir: str = "data/retours"  # rapports (les 26 derniers sont gardés)
    feedback_nextcloud_dir: str = ""  # dépôt du rapport dans Nextcloud (dossier réservé aux administrateurs)

    # Mémoire par utilisateur : une note Markdown par personne dans l'espace du compte de service,
    # partagée avec elle seule (lisible dans Nextcloud ou Obsidian). Jamais d'extrait de document.
    memory_enabled: bool = False
    memory_dir: str = "/Mémoires Atlas"
    memory_groups: str = ""  # groupes qui en bénéficient (vide = tout le monde)
    memory_ttl_minutes: int = 30  # « conversation en cours » oubliée après ce délai d'inactivité
    memory_editable: bool = True  # la personne peut modifier sa note
    # Mémoire à long terme apprise de ses messages (jamais des documents ni des réponses), rappel hybride
    memory_auto: bool = True
    memory_collection: str = "pbkb_memoire"  # collection Qdrant des souvenirs, filtrée par personne
    memory_recall_k: int = 6  # souvenirs rappelés au plus par question

    @staticmethod
    def _list(v: str) -> list[str]:
        return [x.strip() for x in v.split(",") if x.strip()]

    # --- Index ----------------------------------------------------------
    qdrant_url: str = "http://qdrant:6333"
    qdrant_collection: str = "palmbeach_kb"
    # Délai (s) des requêtes à Qdrant. La bibliothèque abandonne à 5 s par défaut, trop court la nuit :
    # pendant l'indexation, une recherche peut prendre 5 à 6 s (« ResponseHandlingException: timed out »).
    qdrant_timeout: int = 30
    chunk_size: int = 1200
    chunk_overlap: int = 200
    top_k: int = 8
    # Recherche par mots exacts (sigles, mots courts, nom de fichier et dossier) en plus de la recherche
    # par le sens, avec les synonymes de ce fichier (facultatif, modifiable à chaud).
    keyword_search: bool = True
    synonyms_file: str = "config/synonymes.yaml"
    # Recherches complémentaires : le modèle reformule la question (synonymes, sous-sujets) et chaque
    # reformulation est cherchée aussi ; les résultats sont fusionnés. 0 = une seule recherche.
    reformulations: int = 3
    multi_top_k: int = 12  # extraits gardés après fusion (au lieu de top_k)
    # Mode « pistes » (questions de l'Assistant IA, ou « Atlas, pistes : … ») : en plus de la réponse
    # exacte, au plus ce nombre d'éléments approchants, sourcés et signalés « à vérifier ».
    pistes_max: int = 5
    # En dessous de ce nombre de caractères, une page PDF est considérée comme scannée.
    min_native_chars: int = 40
    ocr_dpi: int = 300
    # Texte OCR gardé par page (empreinte de l'image + modèle) : une réindexation ne relit pas les scans,
    # ce qui évite de payer deux fois un OCR en ligne. Vide = pas de cache.
    ocr_cache_dir: str = "data/ocr_cache"

    # --- Droits ---------------------------------------------------------
    acl_file: str = "config/acl.yaml"
    mcp_tokens_file: str = "config/mcp_tokens.yaml"
    public_base_url: str = "https://kb.example.com"  # URL publique du service (pour MCP)
    # Autres adresses par lesquelles on joint le serveur MCP (ex. « 192.168.4.20:* » pour Open WebUI
    # sur le réseau local), séparées par des virgules. Vide = nom public et machine locale seulement.
    mcp_allowed_hosts: str = ""
    # Taille totale (caractères) des extraits renvoyés par l'outil MCP search_documents. Les clients
    # (Open WebUI, Hermes) empilent les résultats de plusieurs appels dans le prompt : au-delà, le modèle
    # local (32k jetons) refuse la requête. ~16 000 caractères ≈ 5 000 jetons par appel.
    # En-tête portant l'e-mail de la personne pour les jetons « délégués » (delegue: true dans
    # mcp_tokens.yaml) : Open WebUI l'envoie avec ENABLE_FORWARD_USER_INFO_HEADERS=true. Les droits
    # sont alors ceux de son compte Nextcloud, comme dans Atlas, et non ceux du jeton.
    mcp_user_header: str = "X-OpenWebUI-User-Email"
    # Jetons Authentik (OpenID Connect) acceptés par le serveur MCP : Open WebUI connecté par Authentik
    # transmet le jeton d'accès de la personne (authentification « OAuth » de l'outil). Émetteur exact
    # (ex. http://192.168.100.236:9000/application/o/open-webui/) et audience (Client ID). Vide = désactivé.
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""          # vide = <émetteur>jwks/ (Authentik)
    oidc_email_claim: str = "email"
    mcp_max_chars: int = 16000
    mcp_max_results: int = 12

    # --- Nuit d'indexation ----------------------------------------------
    # Même créneau que « ia-nuit » sur IA-Station : les deux cartes y sont réservées à l'indexation,
    # sans service de discussion. À raccourcir quand le chargement initial est terminé.
    night_start: str = "00:30"
    night_end: str = "06:30"
    # Au début du créneau, IA-Station charge son modèle de nuit : attente qu'il réponde (minutes).
    night_ready_minutes: int = 45
    # Après un échec (IA-Station ou Nextcloud injoignable…), nouvel essai au bout de ce délai,
    # tant que le créneau est ouvert.
    night_retry_minutes: int = 10
    # Requêtes envoyées en même temps au modèle de vision (pages scannées, vues de plans, images de
    # vidéos) : les deux cartes ne sont pleines qu'avec beaucoup de requêtes simultanées.
    gpu_workers: int = 16
    # Pages traitées en même temps pour le relevé des valeurs et le vote (modèle de relevé + vision).
    facts_workers: int = 4
    timezone: str = "Europe/Paris"

    @property
    def roots(self) -> list[str]:
        return [r.strip() for r in self.nextcloud_roots.split(",") if r.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
