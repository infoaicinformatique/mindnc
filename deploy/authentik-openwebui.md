# Open WebUI connecté par Authentik (droits par personne, sans secret partagé)

Open WebUI transmet au serveur MCP le **jeton d'accès Authentik** de la personne connectée.
pbkb vérifie ce jeton avec les clés publiques d'Authentik (signature, émetteur, audience, expiration),
puis applique les groupes Nextcloud du compte qui a l'e-mail du jeton, comme Atlas dans le chat.
Le jeton délégué `openwebui` (en-tête `X-OpenWebUI-User-Email`) reste utilisable pendant la transition.

## 1. Authentik (http://192.168.100.236:9000)

Applications › Fournisseurs › Créer › **Fournisseur OAuth2/OpenID** :
- Nom : `open-webui` ; flux d'autorisation : `default-provider-authorization-implicit-consent`.
- Type de client : **Confidentiel**. Notez le **Client ID** et le **Client Secret**.
- URI de redirection (stricte) : `<URL d'Open WebUI>/oauth/oidc/callback`.
- **Clé de signature : obligatoire** (ex. `authentik Self-signed Certificate`) : jetons signés RS256,
  vérifiables par pbkb. Sans clé, Authentik signe en HS256 avec le secret client, refusé par pbkb.
- Paramètres avancés : portées `openid`, `email`, `profile`, `offline_access` ;
  validité du jeton d'accès : `hours=1` ; mode sujet : « basé sur l'e-mail » ou par défaut, au choix.

Applications › Applications › Créer : nom `Open WebUI`, slug **`open-webui`**, fournisseur `open-webui`.
Onglet « Liaisons de stratégie / groupe » : lier le groupe **IA-Utilisateurs** (seuls ses membres
pourront se connecter, comme le filtre LDAP actuel).

Vérification (doit afficher l'émetteur exact, à reprendre tel quel côté pbkb) :
```
curl -s http://192.168.100.236:9000/application/o/open-webui/.well-known/openid-configuration | python3 -m json.tool | grep -E '"issuer"|jwks_uri'
```

## 2. Open WebUI (IA-Station, ~/owui.env)

```
ENABLE_OAUTH_SIGNUP=true
OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true        # les comptes LDAP existants sont repris par l'e-mail
OAUTH_PROVIDER_NAME=Palm Beach
OPENID_PROVIDER_URL=http://192.168.100.236:9000/application/o/open-webui/.well-known/openid-configuration
OAUTH_CLIENT_ID=<Client ID>
OAUTH_CLIENT_SECRET=<Client Secret>
OAUTH_SCOPES=openid email profile offline_access
OPENID_REDIRECT_URI=<URL d'Open WebUI>/oauth/oidc/callback
WEBUI_SECRET_KEY=<valeur fixe>             # sinon les jetons enregistrés sont perdus au redémarrage
```
`ENABLE_LDAP` peut rester actif pendant la transition : seules les personnes connectées par
Authentik auront un jeton à transmettre. Redémarrer le conteneur.

Administration › Réglages › Intégrations › outil `palmbeach-kb` : authentification **OAuth**
(jeton de la session OAuth de l'utilisateur) au lieu de Bearer.

## 3. pbkb (AIServer, .env)

```
PBKB_OIDC_ISSUER=http://192.168.100.236:9000/application/o/open-webui/
PBKB_OIDC_AUDIENCE=<Client ID>
```
Puis `docker compose up -d --build api`. Le conteneur `api` doit joindre
`http://192.168.100.236:9000/application/o/open-webui/jwks/` :
```
docker compose exec -T api python -c "import httpx; print(httpx.get('http://192.168.100.236:9000/application/o/open-webui/jwks/').status_code)"
```

## 4. Test

Se connecter à Open WebUI par le bouton « Palm Beach », poser une question, puis :
```
docker compose logs --since 5m api | grep -E "OIDC|Nextcloud unique" | tail
```
Rien ne doit s'afficher. « jeton OIDC refusé : … » indique la cause (audience, émetteur, signature, expiration).
Quand tout le monde passe par Authentik : retirer le jeton délégué `openwebui` de
`config/mcp_tokens.yaml` et `ENABLE_FORWARD_USER_INFO_HEADERS` d'Open WebUI.
