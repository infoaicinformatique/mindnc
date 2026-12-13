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
