import httpx
import yaml

from pbkb.config import Settings
from pbkb.matrixbot import UserResolver
from pbkb.nextcloud import NextcloudClient
from pbkb.whatsapp import build_map, load_lid_map, normalize_phone, render_yaml

S = "matrix.pbcannes.org"


def test_normalize_phone():
    for raw in ("06 12 34 56 78", "+33 6 12 34 56 78", "0033612345678", "+33612345678", "33612345678"):
        assert normalize_phone(raw) == "33612345678"
    assert normalize_phone("+41 79 123 45 67") == "41791234567"
    assert normalize_phone("") == "" and normalize_phone("abc") == "" and normalize_phone("12") == ""


def test_load_lid_map_formats():
    assert load_lid_map('{"122453963608279": "33612345678"}') == {"122453963608279": "33612345678"}
    assert load_lid_map('[{"lid": "1@lid", "pn": "33612345678@s.whatsapp.net:3"}]') == {"1": "33612345678"}
    assert load_lid_map("") == {} and load_lid_map('{"x": null}') == {}


def test_build_map_unique_ambigu_inconnu():
    phones = {"33612345678": ["GUID-NICO"], "33700000000": ["a", "b"]}
    lids = {"111": "33612345678", "222": "33700000000", "333": "33799999999"}
    mapping, report = build_map(lids, phones, S)
    assert mapping == {f"@whatsapp_33612345678:{S}": "GUID-NICO", f"@whatsapp_lid-111:{S}": "GUID-NICO"}
    assert report["ambigus"] == ["33700000000"]          # deux comptes : personne
    assert report["lid_sans_compte"] == ["333"]          # inconnu de l'annuaire : aucun droit


def test_resolver_lit_le_fichier_whatsapp(tmp_path):
    manual = tmp_path / "matrix_users.yaml"
    manual.write_text('"@whatsapp_lid-111:matrix.pbcannes.org": "MANUEL"\n')
    (tmp_path / "matrix_users.whatsapp.yaml").write_text(
        render_yaml({f"@whatsapp_lid-111:{S}": "AUTO", f"@whatsapp_lid-222:{S}": "AUTO2"}))
    (tmp_path / "matrix_users.synapse.yaml").write_text('{"@n.hovnanian:matrix.pbcannes.org": "GUID"}')
    r = UserResolver(S, str(manual))
    assert r.uid(f"@whatsapp_lid-111:{S}") == "MANUEL"     # l'exception manuelle reste prioritaire
    assert r.uid(f"@whatsapp_lid-222:{S}") == "AUTO2"
    assert r.uid(f"@n.hovnanian:{S}") == "GUID"
    assert yaml.safe_load(render_yaml({})) == {}


def test_phone_index_depuis_les_fiches():
    users = {"g1": {"id": "g1", "phone": "06 12 34 56 78"}, "g2": {"id": "g2", "phone": ""},
             "g3": {"id": "g3", "phone": "+33612345678"}}

    def handler(req: httpx.Request):
        data = {"users": users if int(req.url.params["offset"]) == 0 else {}}
        return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 100}, "data": data}})

    s = Settings(_env_file=None, nextcloud_url="https://nc.test", nextcloud_user="svc", nextcloud_app_password="x")
    nc = NextcloudClient(s, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert nc.phone_index() == {"33612345678": ["g1", "g3"]}
