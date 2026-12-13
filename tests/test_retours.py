import datetime as dt
import json

from pbkb.cli import main
from pbkb.retours import build_report, parse, select, write_report

UTC = dt.timezone.utc


def feedback(rating, ts, question="Quelle est la puissance de la CTA 3 ?", answer="La CTA 3 fait 12 kW.",
             reason="", comment="", tags=None, model="assistant-documents-palm-beach", sources=None, user="u1"):
    msgs = {
        "q1": {"id": "q1", "role": "user", "content": question, "parentId": None, "childrenIds": ["a1"]},
        "a1": {"id": "a1", "role": "assistant", "parentId": "q1", "childrenIds": [], "model": model,
               "content": '<details type="tool_calls" done="true" result="secret">…</details>\n' + answer,
               "sources": sources or []},
        "x9": {"id": "x9", "role": "user", "content": "Autre question privée sans rapport", "parentId": "a1"},
    }
    return {
        "id": f"f{ts}", "user_id": user, "type": "rating", "created_at": ts, "updated_at": ts,
        "data": {"rating": rating, "model_id": model, "reason": reason, "comment": comment, "tags": tags or [],
                 "details": {"rating": 2 if rating < 0 else 9}},
        "meta": {"chat_id": "c1", "message_id": "a1"},
        "snapshot": {"chat": {"id": "c1", "title": "Titre privé", "chat": {"history": {"messages": msgs}}}},
    }


T0 = int(dt.datetime(2026, 12, 10, 9, tzinfo=UTC).timestamp())


def test_parse_garde_le_strict_necessaire():
    r = parse(feedback(-1, T0, reason="not_factually_correct", comment="C'est 15 kW",
                       sources=[{"source": {"name": "DOE CTA.pdf"}}]))
    assert r.note == -1 and r.question.startswith("Quelle est la puissance")
    assert r.extrait == "La CTA 3 fait 12 kW."  # appel d'outil retiré
    assert r.sources == ["DOE CTA.pdf"] and r.commentaire == "C'est 15 kW" and r.note_detaillee == 2
    assert "privée" not in repr(r) and "Titre" not in repr(r)


def test_sources_depuis_liens_markdown():
    r = parse(feedback(1, T0, answer="Réponse.\n\nSources : [Plan RDC.dwg](https://nc.pbcannes.org/f/12)"))
    assert r.sources == ["Plan RDC.dwg"]


def test_select_periode_et_modele():
    exp = [feedback(1, T0), feedback(-1, T0 + 60, model="llama"), feedback(-1, T0 - 10 * 86400),
           {"type": "rating", "data": {"rating": None}}]
    since = dt.datetime(2026, 12, 6, tzinfo=UTC)
    assert len(select(exp, since)) == 2
    assert [r.note for r in select(exp, since, "palm-beach")] == [1]


def test_rapport(tmp_path):
    exp = [feedback(1, T0, reason="accurate_information"),
           feedback(-1, T0 + 60, reason="not_factually_correct", comment="Mauvaise valeur", user="u2"),
           feedback(-1, T0 + 120, question="Où est le plan du sous-sol ?", answer="Je ne sais pas.")]
    rs = select(exp)
    text = build_report(rs, dt.datetime(2026, 12, 6, tzinfo=UTC), dt.datetime(2026, 12, 13, tzinfo=UTC))
    assert "**3 avis** de 2 personne(s) : 👍 1 · 👎 2 (**33 % satisfaits**)" in text
    assert "- faux : 1" in text and "- non précisé : 1" in text
    assert "réponses 👎 sans aucun document cité : 2" in text
    assert text.index("Où est le plan du sous-sol") < text.index("Mauvaise valeur")  # plus récent d'abord
    assert "u1" not in text and "u2" not in text
    p = write_report(text, tmp_path, dt.datetime(2026, 12, 13))
    assert p.name == "retours-20261213.md"


def test_rapport_vide():
    assert "Aucun 👍/👎" in build_report([], dt.datetime(2026, 12, 6, tzinfo=UTC), dt.datetime(2026, 12, 13, tzinfo=UTC))


def test_commande_avec_fichier(tmp_path, monkeypatch, capsys):
    now = int(dt.datetime.now(UTC).timestamp())
    f = tmp_path / "export.json"
    f.write_text(json.dumps([feedback(-1, now - 3600, reason="not_helpful")]), encoding="utf-8")
    monkeypatch.setenv("PBKB_FEEDBACK_DIR", str(tmp_path / "retours"))
    from pbkb.config import get_settings
    get_settings.cache_clear()
    try:
        main(["retours", "--fichier", str(f)])
    except SystemExit as e:
        assert e.code == 0
    finally:
        get_settings.cache_clear()
    assert "pas utile : 1" in capsys.readouterr().out
    assert list((tmp_path / "retours").glob("retours-*.md"))
