"""Droits par domaine : bilan d'acl.yaml, accès d'une personne, comptes de test par profil."""

from pathlib import Path

import pytest

from pbkb.acl import Acl
from pbkb import droits
from pbkb.cli import main

ROOT = Path(__file__).resolve().parents[1]
B = "/Base de connaissances"


@pytest.fixture
def acl():
    return Acl.load(ROOT / "config/acl.example.yaml")


def idx(acl, *paths, stale=()):
    out = {}
    for i, p in enumerate(paths):
        out[str(i)] = {"path": p, "groups": ["vieux"] if p in stale else acl.groups_for(p)}
    return out


def test_exemple_multi_domaines(acl):
    assert droits.access(acl, ["Finance"]) and dict(droits.access(acl, ["Finance"]))[f"{B}/Finance"]
    voit = dict(droits.access(acl, ["NextcloudUsers"]))
    assert voit[f"{B}/Commun"] and voit[f"{B}/Finance/Notes de frais"] and voit[f"{B}/RH/Livret d'accueil"]
    assert not voit[f"{B}/Finance"] and not voit[f"{B}/RH"] and not voit[f"{B}/Technique"]
    # RH/Confidentiel remplace RH : la Direction n'y a pas accès
    assert not dict(droits.access(acl, ["Direction"]))[f"{B}/RH/Confidentiel"]
    # les administrateurs voient tout
    assert all(ok for _p, ok in droits.access(acl, ["aic-informatique"]))
    # pas de règle sur la racine : un dossier déposé sans règle n'est lisible par personne
    assert droits.rule_of(acl, f"{B}/Juridique/contrat.pdf") is None


def test_bilan_signale_dossier_sans_regle_et_index_perime(acl):
    index = idx(acl, f"{B}/Finance/budget.xlsx", f"{B}/Juridique/contrat.pdf", f"{B}/Juridique/a/b.pdf",
                f"{B}/Technique/doe.pdf", f"{B}/lisezmoi.pdf", stale={f"{B}/Technique/doe.pdf"})
    a = droits.audit(acl, index, [B], known_groups={"Finance", "Technique", "NextcloudUsers"})
    assert a.uncovered == {f"{B}/Juridique": 2}
    assert a.per_rule[f"{B}/Finance"] == 1 and a.per_rule[None] == 3
    assert a.stale == 1
    assert "RH" in a.unknown_groups and "Finance" not in a.unknown_groups
    txt = droits.format_audit(acl, a)
    assert "Juridique n'a pas de règle" in txt and "1 document(s) ont encore les anciens droits" in txt
    assert "contrat" not in txt  # aucun nom de fichier


def test_regle_hors_dossiers_indexes(acl, tmp_path):
    f = tmp_path / "acl.yaml"
    f.write_text("rules:\n  - path: /Autre/Finance\n    groups: [Finance]\n", encoding="utf-8")
    a = droits.audit(Acl.load(f), {}, [B])
    assert a.outside_roots == ["/Autre/Finance"]


def test_profils(acl, tmp_path):
    f = tmp_path / "profils.yaml"
    f.write_text(f"""
profils:
  - nom: Salle
    compte: serveur
    voit: ["{B}/Commun", "{B}/RH/Livret d'accueil"]
    ne_voit_pas: ["{B}/RH", "{B}/Finance"]
  - nom: Comptable
    compte: compta@pbcannes.org
    voit: ["{B}/Finance", "{B}/RH"]
    ne_voit_pas: ["{B}/Technique"]
  - nom: Fantôme
    compte: personne
    voit: ["{B}/Commun"]
""", encoding="utf-8")
    groups = {"serveur": ["NextcloudUsers"], "compta@pbcannes.org": ["NextcloudUsers", "Finance"]}

    def resolve(c):
        if c not in groups:
            raise LookupError("introuvable")
        return ("u-" + c, groups[c])

    index = idx(acl, f"{B}/RH/Livret d'accueil/accueil.pdf", f"{B}/RH/accord.pdf", f"{B}/Finance/budget.xlsx",
                f"{B}/Finance/Notes de frais/bareme.pdf")
    res = [droits.check_profile(p, acl, resolve, index) for p in droits.load_profiles(f)]
    salle, compta, fantome = res
    # le livret est une exception voulue de `voit` ; les notes de frais (ouvertes à tous) sont un écart
    assert salle.errors == [f"ne devrait pas voir {B}/Finance, mais voit son sous-dossier {B}/Finance/Notes de frais",
                            f"l'index lui donne encore un document de {B}/Finance (droits mis à jour à la prochaine indexation)"]
    assert salle.documents == 2
    assert compta.errors == [f"devrait voir {B}/RH, mais ne le voit pas"]
    assert not fantome.ok and "introuvable" in fantome.errors[0]
    txt = droits.format_profiles(res)
    assert "0 profils conformes sur 3" in txt and "compta@pbcannes.org → u-compta@pbcannes.org" in txt

    # recherche réelle : un extrait interdit est signalé
    ok = droits.check_profile(droits.Profile("T", "serveur", [f"{B}/Commun"], [f"{B}/Technique"]), acl, resolve, {},
                              search=lambda g: [f"{B}/Technique/doe.pdf"])
    assert ok.errors == [f"la recherche lui renvoie un extrait de {B}/Technique"]


def test_index_absent(tmp_path):
    assert droits.load_index(tmp_path / "rien.json") == {}


def test_cli_aide(capsys):
    with pytest.raises(SystemExit):
        main(["droits", "--help"])
    assert "--profils" in capsys.readouterr().out
