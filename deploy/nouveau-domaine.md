# Ajouter un domaine à la base (finance, RH, direction…)

La base couvre tous les sujets du Palm Beach, pas seulement la technique. Un **domaine**, c'est :

| Élément | Exemple (Finance) |
|---|---|
| un dossier, sous le dossier indexé | `/Base de connaissances/Finance` |
| un ou plusieurs groupes Nextcloud (LDAP) | `Finance`, `Direction` |
| une règle dans `config/acl.yaml` | `path: "/Base de connaissances/Finance"` → `groups: [Finance, Direction]` |

Les droits s'appliquent à la personne, partout de la même façon : Atlas (Matrix), Open WebUI
(Authentik ou jeton délégué), Hermes et tout client MCP. Rien d'autre à régler par client.

Toutes les commandes se lancent sur AIServer, dans `/opt/docker/mindnc`.

## 1. Le groupe

1. Créer (ou réutiliser) le groupe du service dans l'Active Directory, puis attendre sa
   synchronisation dans Nextcloud (ou `occ ldap:check-group <groupe> --update` sur Nextcloud).
2. Vérifier que le groupe remonte bien pour un membre :
   ```bash
   docker compose exec api pbkb droits --user prenom.nom@pbcannes.org
   ```
   La ligne « Groupes » doit contenir le nouveau groupe.
3. **Sous-admin, seulement si nécessaire.** Le compte qui lit les groupes (`svc-mindnc`) est
   sous-admin de `NextcloudUsers` et `Technique` : il voit tous les comptes de ces groupes. Si un
   membre du nouveau domaine n'est pas dans `NextcloudUsers`, la commande ci-dessus répond
   « aucun compte ». Il faut alors rendre `svc-mindnc` sous-admin du nouveau groupe
   (Nextcloud → Comptes → `svc-mindnc` → « Administrateur de groupe »).

## 2. Le dossier

Le plus simple : **créer le domaine directement dans `/Base de connaissances`**, depuis un compte
qui gère ce dossier. Le compte d'indexation `svc-lecture-ia` le voit alors tout de suite.

- Le partager dans Nextcloud avec le groupe du domaine (lecture, ou modification pour ceux qui
  alimentent le domaine). Ainsi, les liens vers les sources (`/f/…`) s'ouvrent pour les mêmes
  personnes que celles à qui la base répond.
- `svc-lecture-ia` doit rester en **lecture seule**.

Si les documents vivent déjà ailleurs, par exemple dans le dossier du service comptable :

- partager ce dossier avec `svc-lecture-ia`, en lecture seule (« Peut voir », sans repartage) ;
- puis, au choix :
  - le déplacer, dans l'espace de `svc-lecture-ia`, sous `/Base de connaissances/Finance` : rien d'autre à changer ;
  - ou ajouter son chemin à `PBKB_NEXTCLOUD_ROOTS` dans `.env`, séparé par une virgule. Il faut alors
    redémarrer `worker` et `api`, et utiliser ce chemin dans la règle.

Les chemins de `acl.yaml` sont ceux que voit `svc-lecture-ia`, pas ceux du propriétaire du dossier.

## 3. La règle

Dans `config/acl.yaml` (modèle : `config/acl.example.yaml`) :

```yaml
  - path: "/Base de connaissances/Finance"
    groups: [Finance, Direction]
  - path: "/Base de connaissances/Finance/Notes de frais"   # exception : ouvert à tous
    groups: [NextcloudUsers]
```

- La règle la plus précise **remplace** celle du parent. Elle ne s'y ajoute pas. Pour fermer un sous-dossier
  (`RH/Confidentiel`) ou l'ouvrir plus largement (`Finance/Notes de frais`), il suffit d'ajouter une règle.
- Pas de règle sur `/Base de connaissances` elle-même : un dossier ajouté sans règle n'est lisible
  par personne, sauf `admin_groups`. Il n'est donc jamais ouvert à tous par erreur.
- Le fichier est relu à chaque question. Les documents déjà indexés prennent leurs nouveaux droits
  à la prochaine indexation (nuit, ou `./indexer.sh`). Ce rattrapage ne relit pas les documents
  et ne prend que quelques secondes.

## 4. Domaine sensible : les réglages à compléter

Dans `.env`, puis `docker compose up -d api bot worker` :

- `PBKB_CLAUDE_EXCLUDED_PATHS` : ajouter le dossier (Finance, RH, Direction…). Ses extraits ne
  seront jamais envoyés à Claude, même pour une question complexe ; seuls les modèles locaux les lisent.
- `PBKB_SUMMARY_GROUPS` : le résumé du matin est publié dans un salon Matrix. Il faut le limiter
  aux groupes des membres de ce salon (par exemple `Technique`). Vide, il peut citer des valeurs de tous les domaines.

## 5. Indexer, puis contrôler

```bash
./indexer.sh                               # ou attendre la nuit
docker compose exec api pbkb droits        # bilan
```

Le bilan donne, pour chaque domaine, ses groupes et son nombre de documents indexés. Il signale :

- un dossier de domaine **sans règle à lui** : il hérite du parent ;
- les documents dont les droits **ne sont pas encore à jour** dans l'index ;
- un groupe d'`acl.yaml` qu'**aucun compte** ne porte : faute de frappe ou groupe vide ;
- une règle **hors des dossiers indexés**, donc sans effet.

## 6. Tester avec un compte de chaque profil

1. Copier `config/profils.example.yaml` en `config/profils.yaml`. Ce fichier n'est pas versionné.
2. Y mettre un vrai compte par profil : technicien, comptable, RH, personnel de salle, direction…
   Pour chacun, indiquer les domaines qu'il doit voir (`voit`) et ceux qu'il ne doit pas voir (`ne_voit_pas`).
3. Lancer :
   ```bash
   docker compose exec api pbkb droits --profils config/profils.yaml
   # avec, en plus, une vraie recherche dans l'index pour chaque profil :
   docker compose exec api pbkb droits --profils config/profils.yaml --question "budget 2027"
   ```
   ✔ = conforme. ✘ = écart, avec sa raison. Le code de sortie est 1 s'il y a un écart, ce qui
   permet de rejouer ce test après chaque modification d'`acl.yaml` ou des groupes.
4. Finir par un essai réel : la même question posée à Atlas, en message privé, puis dans Open WebUI,
   avec deux comptes de profils différents.

Aucune de ces commandes n'affiche de nom de fichier ni de contenu.
