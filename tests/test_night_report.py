"""Bilan de la nuit d'indexation (data/derniere_nuit.json, résumé du matin, `pbkb nuit`)."""

import datetime as dt
import json
from collections import Counter
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from pbkb import night_report
from pbkb.ingest import Report

TZ = ZoneInfo("Europe/Paris")
T0 = dt.datetime(2026, 12, 13, 0, 31, tzinfo=TZ).timestamp()


def _rep(**kw):
    rep = Report(seen=1200, indexed=12, unchanged=1180, deleted=2, by_kind=Counter(pdf=10, office=2),
                 errors=["/DOE/a.pdf: ReadTimeout", "/DOE/b.pdf: ReadTimeout",
                         "/Plans/c.dwg: conversion DWG impossible"])
    for k, v in kw.items():
        setattr(rep, k, v)
    return rep


def test_bilan_complet_sans_nom_de_fichier():
    d = night_report.build(T0, T0 + 102 * 60, _rep())
    assert d["outcome"] == "ok" and d["duration_s"] == 6120 and d["errors"] == 3
    assert d["error_kinds"][0] == ["ReadTimeout", 2]
    text = night_report.render(d)
    assert "✅ terminée" in text and "1 h 42 (00:31 → 02:13)" in text
    assert "1200 vus, 12 indexés (2 Word/Excel/texte, 10 PDF), 1180 inchangés" in text
    assert "2 × ReadTimeout" in text and "2 retirés" in text
    assert "/DOE/" not in text and "/DOE/" not in json.dumps(d)  # aucun chemin
    assert "Reste" not in text


def test_bilan_arret_a_l_heure_de_fin_et_pannes_rattrapees():
    d = night_report.build(T0, T0 + 5 * 3600, _rep(stopped_by_deadline=True, remaining=50, errors=[]),
                           attempts=2, failures=["ServiceUnreachable: IA-Station injoignable"], model_ready=False)
    text = night_report.render(d)
    assert "arrêtée à l'heure de fin" in text and "2 tentatives" in text
    assert "Reste** : 50 fichier(s), environ 5 nuit(s)" in text
    assert "Erreurs** : aucune" in text
    assert "Pannes rattrapées** : IA-Station injoignable" in text
    assert "Modèle de nuit" in text


def test_bilan_nuit_en_echec():
    d = night_report.build(T0, T0 + 4 * 3600, None, attempts=3, failures=["ConnectError: refusé"] * 3)
    assert d["outcome"] == "echec"
    text = night_report.render(d)
    assert "❌ en échec" in text and "Aucune indexation n'a abouti" in text and "refusé" in text
    assert "aucune indexation n'a abouti (3 tentative(s))" in night_report.short(d)


def test_ecriture_lecture_et_historique(tmp_path):
    for i in range(3):
        night_report.write(night_report.build(T0 + i * 86400, T0 + i * 86400 + 60, _rep()), tmp_path, keep=2)
    assert sorted(p.name for p in (tmp_path / "journal").glob("nuit-*.json")) == \
        ["nuit-20261214.json", "nuit-20261215.json"]
    assert night_report.read(tmp_path)["started"] == T0 + 2 * 86400
    assert night_report.read(tmp_path / "absent") is None


def _svc(tmp_path, facts=None):
    s = SimpleNamespace(summary_groups="", summary_dir=str(tmp_path / "resumes"), summary_nextcloud_dir="",
                        _list=lambda v: [x for x in v.split(",") if x])
    return SimpleNamespace(s=s, facts=facts, nc=None)


def test_fin_de_nuit_publie_le_bilan_meme_sans_releve_des_valeurs(tmp_path):
    from pbkb.cli import finish_night

    finish_night(_svc(tmp_path), T0, [_rep()], [], 1, True, data_dir=str(tmp_path), now=lambda: T0 + 600)
    pub = (tmp_path / "resumes" / "a_publier.md").read_text(encoding="utf-8")
    assert pub.startswith("# Résumé du matin") and "🌙 Indexation de la nuit du 13/12" in pub
    assert "10 min (00:31 → 00:41)" in pub
    assert night_report.read(tmp_path)["outcome"] == "ok"


def test_fin_de_nuit_publie_aussi_un_echec(tmp_path):
    from pbkb.cli import finish_night

    finish_night(_svc(tmp_path), T0, [], ["ServiceUnreachable: IA-Station injoignable"], 4, True,
                 data_dir=str(tmp_path), now=lambda: T0 + 3600)
    pub = (tmp_path / "resumes" / "a_publier.md").read_text(encoding="utf-8")
    assert "❌ en échec" in pub and "IA-Station injoignable" in pub


def test_commande_nuit(tmp_path, capsys):
    from pbkb.cli import cmd_nuit

    assert cmd_nuit(data_dir=str(tmp_path)) == 1
    night_report.write(night_report.build(T0, T0 + 60, _rep()), tmp_path)
    assert cmd_nuit(data_dir=str(tmp_path)) == 0
    assert "Indexation de la nuit du 13/12" in capsys.readouterr().out
    night_report.write(night_report.build(T0, T0 + 60, None, failures=["x: y"]), tmp_path)
    assert cmd_nuit(data_dir=str(tmp_path)) == 2


def test_etat_de_l_index_montre_la_derniere_nuit(tmp_path):
    from pbkb.index_status import describe

    night_report.write(night_report.build(T0, T0 + 3600, _rep()), tmp_path)
    assert "Nuit du 13/12 : terminée en 1 h 00, 1200 fichiers vus, 12 indexés" in describe([], tmp_path)
