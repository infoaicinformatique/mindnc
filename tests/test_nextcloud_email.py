import httpx

from pbkb.config import Settings
from pbkb.nextcloud import NextcloudClient


def _client(users: dict[str, dict], calls: list):
    def handler(req: httpx.Request):
        calls.append(req.url.path)
        if req.url.path.endswith("/cloud/users"):
            q = req.url.params["search"]
            found = [u for u, d in users.items() if q in d["email"].lower() or q in d.get("displayname", "").lower()
                     or q in u]
            return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 100}, "data": {"users": found}}})
        if req.url.path.endswith("/cloud/users/details"):
            data = {"users": {u: {"id": u, **d} for u, d in users.items()} if int(req.url.params["offset"]) == 0 else {}}
            return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 100}, "data": data}})
        uid = req.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 100}, "data": users[uid]}})
    s = Settings(_env_file=None, nextcloud_url="https://nc.test", nextcloud_user="svc", nextcloud_app_password="x")
    return NextcloudClient(s, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_user_by_email_exact_et_cache():
    calls = []
    nc = _client({
        "ada": {"email": "Ada@pbcannes.org", "groups": ["Technique", "Finance"]},
        "ada2": {"email": "ada@ailleurs.fr", "displayname": "ada@pbcannes.org (homonyme)", "groups": []},
    }, calls)
    assert nc.user_by_email(" ADA@pbcannes.org ") == "ada"
    assert nc.user_groups("ada") == ["Technique", "Finance"]   # déjà en cache : pas de nouvel appel
    n = len(calls)
    assert nc.user_by_email("ada@pbcannes.org") == "ada" and len(calls) == n


def test_user_by_email_inconnu_ou_ambigu():
    nc = _client({"a": {"email": "x@pbcannes.org", "groups": []},
                  "b": {"email": "x@pbcannes.org", "groups": []}}, [])
    assert nc.user_by_email("x@pbcannes.org") is None       # deux comptes : on ne choisit pas
    assert nc.user_by_email("personne@pbcannes.org") is None
    assert nc.user_by_email("pas-un-email") is None


def _client_ldap(users: dict[str, dict], calls: list, page_seen: list):
    """Nextcloud dont la recherche ne porte pas sur l'e-mail (LDAP / sous-admin)."""
    def handler(req: httpx.Request):
        calls.append(req.url.path)
        path = req.url.path
        if path.endswith("/cloud/users"):
            return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 100}, "data": {"users": []}}})
        if path.endswith("/cloud/users/details"):
            off, lim = int(req.url.params["offset"]), int(req.url.params["limit"])
            page_seen.append(off)
            ids = sorted(users)[off:off + lim]
            return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 100}, "data": {
                "users": {u: {"id": u, **users[u]} for u in ids}}}})
        return httpx.Response(404)
    s = Settings(_env_file=None, nextcloud_url="https://nc.test", nextcloud_user="svc", nextcloud_app_password="x")
    return NextcloudClient(s, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_user_by_email_repli_sur_la_liste_detaillee():
    calls, pages = [], []
    users = {f"GUID-{i:03d}": {"email": f"u{i}@pbcannes.org", "groups": ["NextcloudUsers"]} for i in range(3)}
    users["43E7BDE6"] = {"email": "Info@AIC-informatique.net", "groups": ["Technique", "Finance"]}
    nc = _client_ldap(users, calls, pages)
    assert nc._email_index(0.0, 300, page=2) and pages == [0, 2, 4]   # pagination jusqu'à la dernière page
    nc._email_index_cache = None
    assert nc.user_by_email("info@aic-informatique.net") == "43E7BDE6"
    assert nc.user_groups("43E7BDE6") == ["Technique", "Finance"]     # groupes lus au passage
    n = len(calls)
    assert nc.user_by_email("u1@pbcannes.org") == "GUID-001" and len(calls) == n + 1  # index en cache


def test_user_by_email_repli_ambigu():
    users = {"a": {"email": "x@pbcannes.org", "groups": []}, "b": {"email": "X@pbcannes.org", "groups": []}}
    nc = _client_ldap(users, [], [])
    assert nc.user_by_email("x@pbcannes.org") is None
