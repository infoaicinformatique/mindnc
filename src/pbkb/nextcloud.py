"""Accès Nextcloud : parcours WebDAV, téléchargement, groupes d'un utilisateur (API OCS)."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, unquote

import httpx

from .config import Settings

DAV = "{DAV:}"
OC = "{http://owncloud.org/ns}"

PROPFIND_BODY = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop>
    <d:resourcetype/><d:getetag/><d:getcontenttype/><d:getcontentlength/>
    <d:getlastmodified/><oc:fileid/>
  </d:prop>
</d:propfind>"""


@dataclass(frozen=True)
class RemoteFile:
    path: str  # chemin relatif à la racine du compte de service, ex. "/Base/Plans/salle.pdf"
    file_id: str
    etag: str
    content_type: str
    size: int

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


class NextcloudClient:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.s = settings
        self.base = settings.nextcloud_url.rstrip("/")
        self.dav_root = f"/remote.php/dav/files/{quote(settings.nextcloud_user)}"
        self.http = client or httpx.Client(
            auth=(settings.nextcloud_login or settings.nextcloud_user, settings.nextcloud_app_password),
            verify=settings.verify_tls,
            timeout=60,
        )
        admin_user = settings.nextcloud_admin_user or settings.nextcloud_login or settings.nextcloud_user
        admin_pw = settings.nextcloud_admin_app_password or settings.nextcloud_app_password
        self._admin_auth = (admin_user, admin_pw)
        self._group_cache: dict[str, tuple[float, list[str]]] = {}
        self._email_cache: dict[str, tuple[float, str | None]] = {}
        self._email_index_cache: tuple[float, dict[str, list[str]]] | None = None

    # ------------------------------------------------------------------ WebDAV
    def _dav_url(self, path: str) -> str:
        return self.base + self.dav_root + quote(path)

    def _propfind(self, path: str) -> list[tuple[str, bool, RemoteFile | None]]:
        r = self.http.request(
            "PROPFIND",
            self._dav_url(path),
            content=PROPFIND_BODY,
            headers={"Depth": "1", "Content-Type": "application/xml"},
        )
        r.raise_for_status()
        out = []
        root = ET.fromstring(r.content)
        for resp in root.findall(f"{DAV}response"):
            href = unquote(resp.findtext(f"{DAV}href", ""))
            rel = href.split(self.dav_root, 1)[-1] if self.dav_root in href else href
            prop = resp.find(f"{DAV}propstat/{DAV}prop")
            if prop is None:
                continue
            is_dir = prop.find(f"{DAV}resourcetype/{DAV}collection") is not None
            rel = rel.rstrip("/") or "/"
            if is_dir:
                out.append((rel, True, None))
                continue
            out.append(
                (
                    rel,
                    False,
                    RemoteFile(
                        path=rel,
                        file_id=prop.findtext(f"{OC}fileid", "") or rel,
                        etag=(prop.findtext(f"{DAV}getetag", "") or "").strip('"'),
                        content_type=prop.findtext(f"{DAV}getcontenttype", "") or "",
                        size=int(prop.findtext(f"{DAV}getcontentlength", "0") or 0),
                    ),
                )
            )
        return out

    def walk(self, root: str) -> list[RemoteFile]:
        """Parcours récursif (Depth: 1 à chaque niveau ; Depth: infinity est souvent désactivé)."""
        root = "/" + root.strip("/")
        files: list[RemoteFile] = []
        todo = [root]
        seen: set[str] = set()
        while todo:
            cur = todo.pop()
            if cur in seen:
                continue
            seen.add(cur)
            for rel, is_dir, f in self._propfind(cur):
                if is_dir:
                    if rel != cur:
                        todo.append(rel)
                elif f is not None:
                    files.append(f)
        return files

    def download(self, path: str) -> bytes:
        r = self.http.get(self._dav_url(path))
        r.raise_for_status()
        return r.content

    def download_to(self, path: str, dest) -> None:
        """Téléchargement en flux vers un fichier local (vidéos volumineuses)."""
        with self.http.stream("GET", self._dav_url(path), timeout=httpx.Timeout(60, read=600)) as r:
            r.raise_for_status()
            with open(dest, "wb") as fh:
                for block in r.iter_bytes(1 << 20):
                    fh.write(block)

    def upload(self, path: str, data: bytes) -> None:
        """Dépose un fichier (le compte de service doit avoir le droit d'écriture sur ce dossier)."""
        r = self.http.put(self._dav_url(path), content=data)
        r.raise_for_status()

    def read_text(self, path: str) -> str | None:
        """Contenu texte d'un fichier, ou None s'il n'existe pas."""
        r = self.http.get(self._dav_url(path))
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content.decode("utf-8", errors="replace")

    def mkdir(self, path: str) -> None:
        """Crée un dossier dans l'espace du compte de service (sans erreur s'il existe déjà)."""
        r = self.http.request("MKCOL", self._dav_url(path))
        if r.status_code not in (201, 405):  # 405 : existe déjà
            r.raise_for_status()

    def share_with_user(self, path: str, uid: str, permissions: int = 1) -> None:
        """Partage un fichier du compte de service avec un seul utilisateur (1 = lecture, 3 = lecture + modification)."""
        r = self.http.post(
            f"{self.base}/ocs/v2.php/apps/files_sharing/api/v1/shares",
            params={"format": "json"},
            data={"path": path, "shareType": 0, "shareWith": uid, "permissions": permissions},
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
        )
        r.raise_for_status()
        meta = r.json()["ocs"]["meta"]
        if meta.get("statuscode") not in (100, 200):
            raise RuntimeError(f"partage refusé : {meta}")

    def link(self, file_id: str) -> str:
        return f"{self.base}/f/{file_id}"

    # --------------------------------------------------------------------- OCS
    def _ocs(self, path: str, **params):
        r = self.http.get(f"{self.base}/ocs/v1.php/cloud/{path}", params={"format": "json", **params},
                          headers={"OCS-APIRequest": "true", "Accept": "application/json"}, auth=self._admin_auth)
        r.raise_for_status()
        data = r.json()["ocs"]
        if data["meta"].get("statuscode") not in (100, 200):
            raise RuntimeError(f"OCS: {data['meta']}")
        return data["data"] or {}

    def _email_index(self, now: float, ttl: float, page: int = 500) -> dict[str, list[str]]:
        """E-mail -> comptes, pour tous les comptes visibles par le compte admin/sous-admin
        (/cloud/users/details, par pages). Mis en cache `ttl` secondes ; les groupes lus au passage
        alimentent aussi le cache des groupes."""
        if self._email_index_cache and now - self._email_index_cache[0] < ttl:
            return self._email_index_cache[1]
        index: dict[str, list[str]] = {}
        offset = 0
        while True:
            users = self._ocs("users/details", search="", limit=page, offset=offset).get("users") or {}
            items = users.items() if isinstance(users, dict) else []
            for uid, d in items:
                d = d or {}
                mail = str(d.get("email") or "").strip().lower()
                if mail:
                    index.setdefault(mail, []).append(str(d.get("id") or uid))
                self._group_cache[str(d.get("id") or uid)] = (now, list(d.get("groups") or []))
            if len(users) < page:
                break
            offset += page
        self._email_index_cache = (now, index)
        return index

    def phone_index(self, page: int = 500) -> dict[str, list[str]]:
        """Numéro de téléphone (chiffres, indicatif compris : 33612345678) -> comptes, pour tous les
        comptes visibles par le compte admin/sous-admin (champ « phone » de la fiche Nextcloud,
        alimenté par l'annuaire AD si l'attribut téléphone y est relié). Sans cache."""
        from .whatsapp import normalize_phone

        index: dict[str, list[str]] = {}
        offset = 0
        while True:
            users = self._ocs("users/details", search="", limit=page, offset=offset).get("users") or {}
            items = users.items() if isinstance(users, dict) else []
            for uid, d in items:
                d = d or {}
                phone = normalize_phone(str(d.get("phone") or ""))
                if phone:
                    index.setdefault(phone, []).append(str(d.get("id") or uid))
            if len(users) < page:
                break
            offset += page
        return index

    def user_by_email(self, email: str, ttl: float = 300) -> str | None:
        """Identifiant du compte Nextcloud dont l'adresse e-mail est exactement `email` (sans tenir
        compte de la casse), ou None : aucun compte, ou plusieurs comptes avec cette adresse.
        Mis en cache quelques minutes, réponses négatives comprises.

        La recherche Nextcloud (?search=) ne porte pas toujours sur l'e-mail (comptes LDAP : selon
        les « attributs de recherche » ; sous-admin : noms affichés des membres de ses groupes).
        Sans résultat, on parcourt donc la liste détaillée des comptes visibles."""
        key = email.strip().lower()
        if not key or "@" not in key:
            return None
        now = time.monotonic()
        hit = self._email_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        found = []
        # La recherche porte aussi sur le nom affiché : on vérifie l'adresse sur la fiche de chaque compte.
        for uid in list(self._ocs("users", search=key, limit=10).get("users") or []):
            d = self._ocs(f"users/{quote(uid)}")
            if str(d.get("email") or "").strip().lower() == key:
                found.append(uid)
                self._group_cache[uid] = (now, list(d.get("groups") or []))
        if not found:
            found = self._email_index(now, ttl).get(key, [])
        uid = found[0] if len(found) == 1 else None
        self._email_cache[key] = (now, uid)
        return uid

    def user_groups(self, uid: str, ttl: float = 300) -> list[str]:
        """Groupes Nextcloud (donc LDAP) d'un utilisateur. Mis en cache quelques minutes."""
        now = time.monotonic()
        hit = self._group_cache.get(uid)
        if hit and now - hit[0] < ttl:
            return hit[1]
        # La fiche du compte (/cloud/users/{uid}) liste tous les groupes de l'utilisateur.
        # /cloud/users/{uid}/groups ne montre à un sous-admin que les groupes qu'il administre :
        # le compte de service n'aurait alors à administrer que le groupe de tous les utilisateurs.
        r = self.http.get(
            f"{self.base}/ocs/v1.php/cloud/users/{quote(uid)}",
            params={"format": "json"},
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
            auth=self._admin_auth,
        )
        r.raise_for_status()
        data = r.json()["ocs"]
        if data["meta"].get("statuscode") not in (100, 200):
            raise RuntimeError(f"OCS: {data['meta']}")
        groups = list((data["data"] or {}).get("groups") or [])
        self._group_cache[uid] = (now, groups)
        return groups
