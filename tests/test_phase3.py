import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from pbkb.answer import ClaudeOptions, answer
from pbkb.calc import CalcError, apply_calc_blocks, run_block
from pbkb.claude import ClaudeClient, filter_hits, redact, should_escalate
from pbkb.extract import Page
from pbkb.facts import (Fact, FactStore, attr_key, entity_key, facts_from_dxf_text, parse_json_facts, tiles,
                        value_key, vote)
from pbkb.fiches import draft_fiche, fiche_facts, fiche_pages, parse_fiche
from pbkb.ingest import Processors, State, run_ingest
from pbkb.reliability import FactEngine
from pbkb.store import Hit
from pbkb.summary import build_summary, write_summary

from conftest import FakeEmbedder, FakeNextcloud, make_pdf

FICHE = """---
type: équipement
nom: Switch baie B2
alias: [SW-B2]
statut: validé
valeurs:
  adresse IP: 10.0.12.5
  emplacement: Local technique niveau -1
sources: [reseau.dxf]
validé_par: jdupont
mise_à_jour: 2026-11-29
---
Redémarrage : voir procédure.
"""


# ------------------------------------------------------------- normalisation et vote

def test_normalisation():
    assert value_key("2,85 m") == value_key("2850 mm") == value_key("285 cm") == "2850 mm"
    assert value_key("010.000.012.005") == value_key(" 10.0.12.5 ") == "10.0.12.5"
    assert value_key("4,20") == value_key("4.2")
    assert attr_key("Adresse IP") == attr_key("@IP") == "ip"
    assert attr_key("HSP") == "hauteur sous plafond" and attr_key("Réf.") == "reference"
    assert entity_key("Switch  Baie-B2") == entity_key("switch baie b2") == "switch-baie-b2"


def F(e, a, v):
    return Fact(e, a, v)


def test_vote_rules():
    agree = vote({"vision": [F("SW-B2", "IP", "10.0.12.5")], "zoom": [F("sw-b2", "adresse IP", "10.0.12.5")],
                  "lecture": [F("SW-B2", "ip", "10.0.12.8")]})
    assert len(agree) == 1 and agree[0].status == "confirmée" and agree[0].value == "10.0.12.5"
    assert agree[0].readers == ["vision", "zoom"] and agree[0].alternatives == ["10.0.12.8"]

    tie = vote({"vision": [F("SW-B2", "IP", "10.0.12.5")], "zoom": [F("SW-B2", "IP", "10.0.12.6")]})
    assert tie[0].status == "désaccord"
    assert vote({"vision": [F("SW-B2", "IP", "10.0.12.5")]})[0].status == "à confirmer"
    units = vote({"vision": [F("Salon", "HSP", "2,85 m")], "zoom": [F("Salon", "hauteur sous plafond", "2850 mm")]})
    assert units[0].status == "confirmée"
    exact = vote({"dxf": [F("P01", "IP", "10.0.12.5")], "vision": [F("P01", "IP", "10.0.12.8")],
                  "zoom": [F("P01", "IP", "10.0.12.8")]})
    assert exact[0].value == "10.0.12.5" and exact[0].status == "désaccord"  # le DXF prime, l'écart est signalé
    assert vote({"dxf": [F("P01", "IP", "10.0.12.5")]})[0].status == "exacte"


def test_parse_json_facts_robust():
    raw = '<think>hmm</think>Voici : [{"entite": "SW-B2", "attribut": "IP", "valeur": "10.0.12.5"}, {"entite": ""}] fin'
    facts = parse_json_facts(raw, "texte")
    assert [(f.entity, f.value, f.reader) for f in facts] == [("SW-B2", "10.0.12.5", "texte")]
    assert parse_json_facts("pas de json", "x") == [] and parse_json_facts("[oops", "x") == []


def test_dxf_attribute_facts(tmp_path):
    from pbkb.cad import extract_dxf
    from test_phase2 import make_dxf
    text = extract_dxf(make_dxf(tmp_path / "p.dxf"))[0].text
    facts = facts_from_dxf_text(text)
    assert ("P01", "IP", "10.0.12.5", "dxf") in [(f.entity, f.attribute, f.value, f.reader) for f in facts]
    assert all(f.entity != "P03" for f in facts)  # P03 n'a pas d'IP


def test_tiles_zoom():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(buf, "PNG")
    t = tiles(buf.getvalue())
    sizes = [Image.open(io.BytesIO(x)).size for x in t]
    assert len(t) == 4 and all(w > 100 and h > 50 for w, h in sizes)  # zones agrandies ×2 avec chevauchement


# --------------------------------------------------------------------------- calcul

def test_calc_block():
    out = run_block("longueur = 12,40   # [1]\nlargeur = 8.20  # [2]\nsurface = longueur * largeur\n"
                    "par_personne = round(surface / 3, 2)")
    assert "- longueur = 12,4 [1]" in out and "- largeur = 8,2 [2]" in out
    assert "surface = longueur * largeur = **101,68**" in out and "**33,89**" in out
    with pytest.raises(CalcError):
        run_block("x = __import__('os').system('ls')")
    with pytest.raises(CalcError):
        run_block("x = y + 1")
    with pytest.raises(CalcError):
        run_block("x = 1 / 0")
    text = apply_calc_blocks("Surface :\n```calc\na = 2  # [1]\nb = a * 1000\n```\nfin")
    assert "**2 000**" in text and "```" not in text and text.endswith("fin")
    assert "Calcul impossible" in apply_calc_blocks("```calc\nz = w\n```")


# ------------------------------------------------------------- Claude : filtrage

def test_redact_and_filter():
    t, n = redact("Mot de passe : Azerty123! ; code alarme 4242 ; clé wifi: maison2026 ; IP 10.0.12.5 ; "
                  "clé sk-ant-api03-abcdefghijklmnopqrstuvwxyz ; MDP=toto")
    assert n == 5 and "Azerty123" not in t and "4242" not in t and "maison2026" not in t and "toto" not in t
    assert "sk-ant" not in t and "10.0.12.5" in t and "Mot de passe : [MASQUÉ]" in t
    hits = [Hit(1, "mdp: secret1", "/KB/Plans/a.pdf", "a.pdf", 1, "", "native", groups=["kb-tous"]),
            Hit(1, "code", "/KB/Sécurité/b.pdf", "b.pdf", 1, "", "native", groups=["kb-securite"]),
            Hit(1, "zone", "/KB/Autre/c.pdf", "c.pdf", 1, "", "native", groups=["kb-securite", "admin"])]
    f = filter_hits(hits, ["/KB/Sécurité"], ["kb-securite"])
    assert [h.name for h in f.hits] == ["a.pdf"] and f.excluded == 2 and f.redactions == 1
    assert "secret1" not in f.hits[0].text
    assert should_escalate("Compare les deux plans de la cuisine") and should_escalate("!claude hauteur")
    assert not should_escalate("Quelle est l'adresse IP du switch B2 ?")


def test_claude_client_params_and_refusal(tmp_path):
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(stop_reason=kw.pop("_stop", "end_turn"),
                               content=[SimpleNamespace(type="thinking", text=""), SimpleNamespace(type="text", text="ok [1]")])

    fake = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    c = ClaudeClient(client=fake, audit_file=str(tmp_path / "audit.jsonl"))
    assert c.ask("sys", "question") == "ok [1]"
    kw = calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["fallbacks"] == "default"
    assert kw["betas"] == ["server-side-fallback-2026-07-01"] and kw["output_config"] == {"effort": "high"}
    assert "thinking" not in kw and "temperature" not in kw

    def refuse(**kw):
        return SimpleNamespace(stop_reason="refusal", content=[])
    c.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=refuse)))
    with pytest.raises(RuntimeError, match="refusé"):
        c.ask("s", "q")


# --------------------------------------------------------------------------- fiches

def test_fiche_parse_pages_facts():
    f = parse_fiche(FICHE, "défaut")
    assert f.validated and f.nom == "Switch baie B2" and f.alias == ["SW-B2"]
    p = fiche_pages(f)[0]
    assert p.method == "fiche" and "Fiche VALIDÉE" in p.text and "adresse IP : 10.0.12.5" in p.text
    facts = fiche_facts(f)
    assert {(v.entity, v.value) for v in facts} >= {("Switch baie B2", "10.0.12.5"), ("SW-B2", "10.0.12.5")}
    assert all(v.status == "officielle" for v in facts)
    brouillon = parse_fiche(FICHE.replace("statut: validé", "statut: brouillon"))
    assert fiche_facts(brouillon) == [] and fiche_pages(brouillon)[0].method == "brouillon"
    assert parse_fiche("Juste du texte", "Nom").nom == "Nom"


# ------------------------------------------------------- chaîne complète (nuit)

class FakeReasoner:
    """« Relève » les valeurs écrites « <ENTITE> IP <valeur> » / « <ENTITE> emplacement <valeur> »."""
    def __call__(self, messages):
        text = messages[-1]["content"]
        items = [{"entite": e, "attribut": a, "valeur": v}
                 for e, a, v in re.findall(r"(SW-\w+|Salon \w+) (IP|emplacement|HSP) ([\w.,-]+)", text)]
        return json.dumps(items)


def vision_says(value):
    def describe(png, prompt):
        assert png[:4] == b"\x89PNG"
        return json.dumps([{"entite": "SW-C3", "attribut": "IP", "valeur": value}])
    return describe


def test_engine_votes_contradictions_and_answer(tmp_path, store, acl):
    acl.rules = sorted([("/KB", ["kb-tous"]), ("/KB/Sécurité", ["kb-securite"])], key=lambda r: -len(r[0]))
    nc = FakeNextcloud({
        "/KB/_Cerveau/SW-B2.md": ("e", FICHE.encode()),
        "/KB/Plans/reseau-2024.pdf": ("e", make_pdf(["Plan reseau 2024 : SW-B2 IP 10.0.12.5 et SW-C3 IP 10.0.13.1"])),
        "/KB/Plans/reseau-2026.pdf": ("e", make_pdf(["Plan reseau 2026 : SW-B2 IP 10.0.12.9 ; Salon Croisette HSP 4,20"])),
        "/KB/Scans/baie.pdf": ("e", make_pdf([""])),  # page scannée → OCR + vote
    })
    facts = FactStore(tmp_path / "facts.db")
    engine = FactEngine(facts, FakeReasoner(), vision=vision_says("10.0.13.1"), vision2=vision_says("10.0.13.7"))
    proc = Processors(ocr=lambda png: "Etiquette baie : SW-C3 IP 10.0.13.1", vision=vision_says("10.0.13.1"),
                      chunk_size=600, overlap=50, min_native_chars=10, dpi=50,
                      fiche_dirs=["/KB/_Cerveau"], facts=engine)
    st = State(tmp_path / "s.json")
    rep = run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)
    assert rep.errors == [] and rep.by_kind["fiche"] == 1 and rep.new_contradictions == 1

    # Vote sur la page scannée : lecture OCR + vision + 4 zooms d'accord, second modèle en désaccord → confirmée
    scan = [r for r in facts.db.execute("SELECT * FROM facts WHERE path = '/KB/Scans/baie.pdf'")]
    assert len(scan) == 1 and scan[0]["status"] == "confirmée" and "vision2" not in scan[0]["readers"]
    assert json.loads(scan[0]["alternatives"]) == ["10.0.13.7"]

    # Contradiction : la fiche dit .5, le plan 2026 dit .9 → écart avec la fiche
    c = facts.contradictions()
    assert len(c) == 1 and c[0]["kind"] == "écart avec la fiche" and c[0]["entity"] in ("SW-B2", "Switch baie B2")
    detail = json.loads(c[0]["detail"])
    assert {d["valeur"] for d in detail} == {"10.0.12.5", "10.0.12.9"}
    assert any(d["officielle"] for d in detail if d["valeur"] == "10.0.12.5")

    # Réponse : fiche en premier, statut des valeurs et contradiction transmis au modèle
    seen = []

    class LLM:
        def chat(self, messages, **kw):
            seen.append(messages)
            return ("L'adresse officielle est 10.0.12.5 [1] (valeur officielle). ⚠️ Écart : 10.0.12.9 [2].\n"
                    "```calc\nhsp = 4.20  # [3]\nhsp_cm = hsp * 100\n```")

    a = answer("adresse IP du SW-B2", ["kb-tous"], store, FakeEmbedder(), LLM(), facts=facts)
    prompt = seen[-1][1]["content"]
    assert prompt.index("SW-B2.md, fiche (FICHE VALIDÉE)") < prompt.index("reseau-2026.pdf")
    assert "Statut des valeurs" in prompt and "Écart avec la fiche connue" in prompt
    assert "**420**" in a.text and "SW-B2.md, fiche (fiche validée)" in a.text

    # Le résumé du matin liste la contradiction une seule fois
    s1 = build_summary(facts, rep.summary(), rep.resolved_contradictions)
    assert "1 nouvelle(s) contradiction(s)" in s1 and "10.0.12.9" in s1 and "fiche validée" in s1
    path = write_summary(s1, tmp_path / "resumes")
    assert path.exists() and (tmp_path / "resumes" / "a_publier.md").exists()
    facts.mark_reported()
    s2 = build_summary(facts, "rien", 0)
    assert "Aucune nouvelle contradiction" in s2 and "1 contradiction(s) déjà signalée(s)" in s2
    assert "Switch baie B2" not in build_summary(facts, "x", 0, allowed_groups={"autre"})

    # L'équipe corrige le plan 2026 → contradiction résolue la nuit suivante
    nc.files["/KB/Plans/reseau-2026.pdf"] = ("e2", make_pdf(["Plan reseau 2026 : SW-B2 IP 10.0.12.5"]))
    rep = run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)
    assert (rep.indexed, rep.resolved_contradictions) == (1, 1) and facts.contradictions() == []

    # Brouillon de fiche pour un équipement sans fiche
    draft = draft_fiche("SW-C3", facts)
    meta = parse_fiche(draft)
    assert meta.statut == "brouillon" and meta.valeurs == {"IP": "10.0.13.1"}


def test_claude_escalation_flow(tmp_path, store, acl):
    nc = FakeNextcloud({
        "/KB/Plans/cuisine.pdf": ("e", make_pdf(["Cuisine : hotte 12 kW, mot de passe GTB : Hotte2026"])),
        "/KB/Sécurité/alarme.pdf": ("e", make_pdf(["Cuisine : code alarme 9876, zone hotte"])),
    })
    run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"],
               Processors(chunk_size=600, min_native_chars=10))
    sent, notes = [], []

    class FakeClaude(ClaudeClient):
        def __init__(self):
            super().__init__(client=object(), audit_file=str(tmp_path / "audit.jsonl"))

        def ask(self, system, user):
            sent.append(user)
            return "Analyse : la hotte fait 12 kW [1]."

    class LLM:
        def __init__(self, reply):
            self.reply, self.calls = reply, 0

        def chat(self, messages, **kw):
            self.calls += 1
            return self.reply

    opts = ClaudeOptions(FakeClaude(), ["/KB/Sécurité"], ["kb-securite"])
    groups = sorted(["kb-tous", "kb-securite", "__admin__"])
    # 1) mot déclencheur → Claude directement, sur extraits filtrés
    llm = LLM("local")
    a = answer("Analyse la ventilation de la cuisine", groups, store, FakeEmbedder(), llm, facts=None,
               claude=opts, uid="jdupont", notify=notes.append)
    assert a.engine == "claude" and llm.calls == 0 and "Claude" in notes[0]
    assert "Hotte2026" not in sent[0] and "[MASQUÉ]" in sent[0] and "9876" not in sent[0] and "alarme.pdf" not in sent[0]
    assert "1 extrait(s) sensible(s) non transmis" in a.text and "cuisine.pdf" in a.text
    audit = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[0])
    assert audit["utilisateur"] == "jdupont" and audit["extraits_exclus"] == 1 and audit["masquages"] == 1
    assert "Hotte2026" not in (tmp_path / "audit.jsonl").read_text()

    # 2) le modèle local demande l'escalade
    a = answer("Puissance de la hotte ?", groups, store, FakeEmbedder(), LLM("[[COMPLEXE]]"), claude=opts)
    assert a.engine == "claude"
    # 3) Claude indisponible → réponse locale
    opts.client.ask = lambda s, u: (_ for _ in ()).throw(RuntimeError("panne"))
    a = answer("Compare les hottes", groups, store, FakeEmbedder(), LLM("12 kW [1]"), claude=opts)
    assert a.engine == "local" and "Claude est indisponible" in a.text
    # 4) seulement des documents sensibles → jamais envoyés
    a = answer("Analyse l'alarme", ["kb-securite"], store, FakeEmbedder(), LLM("zone [1]"), claude=opts)
    assert a.engine == "local" and "sensibles" in a.text
    # 5) sans Claude configuré, le jeton d'escalade n'apparaît jamais
    a = answer("Puissance ?", groups, store, FakeEmbedder(), LLM("[[COMPLEXE]]"))
    assert "[[COMPLEXE]]" not in a.text


def test_contradictions_limited_to_visible_sources(tmp_path):
    """Une contradiction entre un document public et un document restreint ne révèle rien du second."""
    from pbkb.answer import status_block
    from pbkb.facts import Voted

    facts = FactStore(tmp_path / "facts.db")
    v = lambda val: Voted("Salon Croisette", "HSP", val, "confirmée", ["texte"], [])  # noqa: E731
    facts.replace_file("f1", "/KB/Plans/a.pdf", "a.pdf", ["kb-tous", "__admin__"], [("p. 1", v("4,20"))])
    facts.replace_file("f2", "/KB/Plans/b.pdf", "b.pdf", ["kb-tous", "__admin__"], [("p. 1", v("4,20"))])
    facts.replace_file("f3", "/KB/Sécurité/s.pdf", "secret.pdf", ["kb-securite", "__admin__"], [("p. 2", v("3,10"))])
    facts.refresh_contradictions()
    c = facts.contradictions()[0]
    assert facts.visible_contradiction(c, None) is not None  # sans restriction (admin du résumé)
    assert facts.visible_contradiction(c, {"kb-tous"}) is None  # vue publique : plus de contradiction
    both = facts.visible_contradiction(c, {"kb-tous", "kb-securite"})
    assert both is not None and "secret.pdf" in both["detail"]

    hits = [Hit(1, "HSP 4,20", "/KB/Plans/a.pdf", "a.pdf", 1, "p. 1", "native", file_id="f1", groups=["kb-tous"])]
    public = status_block(hits, facts, groups=["kb-tous"])
    assert "3,10" not in public and "secret.pdf" not in public
    assert "secret.pdf" in status_block(hits, facts, groups=["kb-tous", "kb-securite"])

    assert "secret.pdf" not in build_summary(facts, "x", 0, allowed_groups={"kb-tous"})
    assert "secret.pdf" in build_summary(facts, "x", 0)


# ------------------------------------------------- relecture ciblée des désaccords

def reread_vision(extract_value, targeted_value):
    """Relevé complet → `extract_value` (None = rien) ; question ciblée → `targeted_value`."""
    calls = []

    def describe(png, prompt):
        assert png[:4] == b"\x89PNG"
        if "Lis sur l'image la valeur" in prompt:
            calls.append(prompt)
            assert "SW-C3" in prompt and "10.0.13.1" in prompt and "10.0.13.7" in prompt
            if targeted_value is None:
                return '{"valeur": "", "lisible": false}'
            return json.dumps({"valeur": targeted_value, "lisible": True})
        return json.dumps([{"entite": "SW-C3", "attribut": "IP", "valeur": extract_value}] if extract_value else [])
    describe.calls = calls
    return describe


def _night(nc, store, acl, st, proc):
    return run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)


def _scan_setup(tmp_path, acl, vision, vision2, tries=3, zoom=False, extra=None):
    acl.rules = [("/KB", ["kb-tous"])]
    files = {"/KB/Scans/baie.pdf": ("e", make_pdf([""]))}
    files.update(extra or {})
    nc = FakeNextcloud(files)
    facts = FactStore(tmp_path / "facts.db")
    engine = FactEngine(facts, FakeReasoner(), vision=vision, vision2=vision2, zoom=zoom, reread_max_tries=tries)
    proc = Processors(ocr=lambda png: "Etiquette baie : SW-C3 IP 10.0.13.1", vision=vision, chunk_size=600,
                      overlap=50, min_native_chars=10, dpi=50, fiche_dirs=["/KB/_Cerveau"], facts=engine)
    return nc, facts, proc, State(tmp_path / "s.json")


def _scan_row(facts):
    return facts.db.execute("SELECT * FROM facts WHERE path = '/KB/Scans/baie.pdf'").fetchone()


def test_reread_settles_disagreement_next_night(tmp_path, store, acl):
    # Nuit 1 : OCR dit .1, vision dit .7 → égalité → désaccord ; pas de relecture la même nuit
    v1, v2 = reread_vision("10.0.13.7", "10.0.13.1"), reread_vision(None, "10.0.13.1")
    nc, facts, proc, st = _scan_setup(tmp_path, acl, v1, v2)
    rep = _night(nc, store, acl, st, proc)
    row = _scan_row(facts)
    assert row["status"] == "désaccord" and row["retries"] == 0 and v1.calls == []
    assert rep.reread_settled == rep.reread_pending == 0

    # Nuit 2 : fichier inchangé, question ciblée → les deux modèles lisent .1 → tranchée
    rep = _night(nc, store, acl, st, proc)
    row = _scan_row(facts)
    assert (rep.unchanged, rep.reread_settled, rep.reread_pending) == (1, 1, 0)
    assert row["status"] == "confirmée" and row["value"] == "10.0.13.1" and row["retries"] == 1
    assert set(row["readers"].split(",")) == {"relecture", "relecture2"}
    assert json.loads(row["alternatives"]) == ["10.0.13.7"]
    assert "tranchée" in rep.summary() and facts.disagreements() == []

    # Nuit 3 : plus rien à relire
    n = len(v1.calls)
    rep = _night(nc, store, acl, st, proc)
    assert rep.reread_settled == 0 and len(v1.calls) == n


def test_reread_gives_up_after_max_tries(tmp_path, store, acl):
    # Les relectures ne s'accordent pas (.1 contre .7) : relue 2 nuits, puis laissée à trancher
    v1, v2 = reread_vision("10.0.13.7", "10.0.13.1"), reread_vision(None, "10.0.13.7")
    nc, facts, proc, st = _scan_setup(tmp_path, acl, v1, v2, tries=2)
    _night(nc, store, acl, st, proc)
    for expected in (1, 2):
        rep = _night(nc, store, acl, st, proc)
        assert rep.reread_pending == 1 and _scan_row(facts)["retries"] == expected
    rep = _night(nc, store, acl, st, proc)
    assert rep.reread_pending == 0 and _scan_row(facts)["status"] == "désaccord"
    s = build_summary(facts, rep.summary(), 0)
    assert "relue 2 fois sans majorité" in s and "à trancher dans une fiche" in s


def test_reread_illegible_counts_and_zoom_unanimity(tmp_path, store, acl):
    # Image entière illisible, zooms unanimes sur .1, second modèle .1 → tranchée par zoom + vision2
    v1 = reread_vision("10.0.13.7", None)
    zoom_calls = []

    def vision(png, prompt):
        if "Lis sur l'image la valeur" in prompt:
            zoom_calls.append(1)
            # 1er appel = image entière (illisible), puis les 9 zones : seule la 5e est lisible
            if len(zoom_calls) == 6:
                return '{"valeur": "10.0.13.1", "lisible": true}'
            return '{"valeur": "", "lisible": false}'
        return v1(png, prompt)

    nc, facts, proc, st = _scan_setup(tmp_path, acl, vision, reread_vision(None, "10.0.13.1"))
    _night(nc, store, acl, st, proc)  # sans zooms : désaccord .1 / .7
    assert _scan_row(facts)["status"] == "désaccord"
    proc.facts.zoom = True
    zoom_calls.clear()
    rep = _night(nc, store, acl, st, proc)
    row = _scan_row(facts)
    assert len(zoom_calls) == 10 and rep.reread_settled == 1
    assert row["status"] == "confirmée" and set(row["readers"].split(",")) == {"relecture-zoom", "relecture2"}


def test_reread_skipped_when_fiche_settles_it(tmp_path, store, acl):
    fiche = FICHE.replace("Switch baie B2", "Switch baie C3").replace("SW-B2", "SW-C3").replace("10.0.12.5", "10.0.13.1")
    v1 = reread_vision("10.0.13.7", "10.0.13.1")
    nc, facts, proc, st = _scan_setup(tmp_path, acl, v1, reread_vision(None, "10.0.13.1"),
                                      extra={"/KB/_Cerveau/SW-C3.md": ("e", fiche.encode())})
    _night(nc, store, acl, st, proc)
    rep = _night(nc, store, acl, st, proc)
    assert rep.reread_settled == rep.reread_pending == 0 and v1.calls == []


def test_factstore_migrates_old_database(tmp_path):
    import sqlite3

    db = sqlite3.connect(tmp_path / "old.db")
    db.executescript("CREATE TABLE facts (id INTEGER PRIMARY KEY, file_id TEXT, path TEXT, name TEXT, loc TEXT,"
                     " entity TEXT, ekey TEXT, attribute TEXT, akey TEXT, value TEXT, vkey TEXT, status TEXT,"
                     " readers TEXT, alternatives TEXT, official INTEGER DEFAULT 0, groups TEXT, created TEXT);"
                     "INSERT INTO facts (file_id, status, official, ekey, akey) VALUES ('f', 'désaccord', 0, 'a', 'b');")
    db.commit()
    db.close()
    facts = FactStore(tmp_path / "old.db")
    assert len(facts.disagreements_to_reread(3)) == 1 and facts.disagreements_to_reread(0) == []


# ------------------------------------------------------------------- banc d'essai

def test_banc_essai_report_truth_and_template(tmp_path):
    from pbkb.banc import load_truth, report, run_bench, score, write_truth_template
    from test_phase2 import make_dxf

    # Un PDF natif, un scan en désaccord tranché par la relecture, un plan DXF, un fichier abîmé
    (tmp_path / "f").mkdir()
    native = tmp_path / "f" / "reseau.pdf"
    native.write_bytes(make_pdf(["Plan reseau : SW-B2 IP 10.0.12.5 ; SW-D4 IP 10.0.14.2"]))
    scan = tmp_path / "f" / "baie.pdf"
    scan.write_bytes(make_pdf([""]))
    dxf = make_dxf(tmp_path / "f" / "plan.dxf")
    broken = tmp_path / "f" / "casse.pdf"
    broken.write_bytes(b"pas un pdf")

    facts = FactStore(tmp_path / "banc.db")
    v1, v2 = reread_vision("10.0.13.7", "10.0.13.1"), reread_vision(None, "10.0.13.1")
    engine = FactEngine(facts, FakeReasoner(), vision=v1, vision2=v2, zoom=False)
    proc = Processors(ocr=lambda png: "Etiquette baie : SW-C3 IP 10.0.13.1", vision=None, min_native_chars=10,
                      dpi=50, cad_dpi=40, facts=engine)
    files = [("/KB/reseau.pdf", native), ("/KB/Scans/baie.pdf", scan), ("/KB/plan.dxf", dxf),
             ("/KB/casse.pdf", broken)]
    results = run_bench(files, proc, facts, progress=lambda m: None)
    assert [bool(r.error) for r in results] == [False, False, False, True]
    assert results[1].reread == {"tranchée": 1} and results[1].methods == {"ocr": 1}
    row = facts.db.execute("SELECT * FROM facts WHERE name = 'baie.pdf'").fetchone()
    assert row["status"] == "confirmée" and row["value"] == "10.0.13.1"

    # Modèle de vérité à compléter, puis vérité : SW-D4 est en réalité .14.3, SW-X9 manque
    write_truth_template(facts, tmp_path / "verite.csv")
    lines = (tmp_path / "verite.csv").read_text(encoding="utf-8-sig").splitlines()
    assert lines[0] == "fichier;equipement;attribut;valeur;statut;page;valeur_juste"
    fixed = [l + "10.0.14.3" if "SW-D4" in l else l for l in lines] + ["reseau.pdf;SW-X9;IP;10.0.19.9;;;"]
    (tmp_path / "verite.csv").write_text("\n".join(fixed), encoding="utf-8")
    sc = score(facts, load_truth(tmp_path / "verite.csv"))
    assert sum(sc.checked.values()) == 5 and sum(sc.right.values()) == 4  # 2 valeurs exactes du DXF
    assert [w[1] for w in sc.wrong] == ["SW-D4"] and [m[1] for m in sc.missed] == ["SW-X9"]

    text = report(results, facts, {"relevé (nuit)": "fake", "OCR/vision": "fake"}, sc, True)
    assert "1 tranchée(s), 0 toujours en désaccord" in text
    assert "Valeurs annoncées fiables (exacte, confirmée) justes : 3/3" in text
    assert "relevé « 10.0.14.2 » (relevée), attendu « 10.0.14.3 »" in text and "SW-X9" in text
    assert "casse.pdf" in text


# --------------------------------------------------------------- parallélisme de nuit

def test_pages_scannees_lues_en_parallele_dans_l_ordre():
    import threading
    import time as _time

    from pbkb.extract import extract_pdf

    active, peak, lock = [0], [0], threading.Lock()

    def ocr(png):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        _time.sleep(0.05)
        with lock:
            active[0] -= 1
        return f"page de {len(png)} octets"

    data = make_pdf(["", "Texte natif assez long pour la page deux", "", "", ""])
    pages = extract_pdf(data, ocr, 10, 30, workers=4)
    assert [p.method for p in pages] == ["ocr", "native", "ocr", "ocr", "ocr"]
    assert all(p.text.startswith("page de") for p in pages if p.method == "ocr")
    assert peak[0] >= 2  # plusieurs requêtes en même temps vers le modèle

    def broken(png):
        raise RuntimeError("modèle indisponible")
    with pytest.raises(RuntimeError):
        extract_pdf(data, broken, 10, 30, workers=4)


def test_releve_en_parallele_meme_resultat(tmp_path):
    pages = [Page(i, f"Plan {i} : SW-B{i} IP 10.0.12.{i} et SW-C{i} IP 10.0.13.{i}", "native") for i in range(1, 9)]
    seq = FactEngine(FactStore(tmp_path / "a.db"), FakeReasoner())
    par = FactEngine(FactStore(tmp_path / "b.db"), FakeReasoner(), workers=4)
    assert seq.process_file("f", "/p.pdf", "p.pdf", ["g"], pages) == par.process_file("f", "/p.pdf", "p.pdf", ["g"], pages)
    rows = lambda fs: [(r["loc"], r["entity"], r["value"]) for r in fs.db.execute("SELECT * FROM facts ORDER BY id")]  # noqa: E731
    assert rows(seq.store) == rows(par.store) and len(rows(par.store)) == 16


def test_arret_a_l_heure_de_fin_compte_les_fichiers_restants(tmp_path, store, acl):
    acl.rules = [("/KB", ["kb-tous"])]
    nc = FakeNextcloud({f"/KB/doc{i}.pdf": ("e", make_pdf([f"Document {i} avec assez de texte"])) for i in range(5)})
    t = {"n": 0}
    import pbkb.ingest as ing

    proc = Processors(chunk_size=600, overlap=50, min_native_chars=10)
    real = ing.extract_file

    def counting(kind, local, p, check):
        t["n"] += 1
        return real(kind, local, p, check)
    ing.extract_file = counting
    try:
        # échéance atteinte après deux fichiers
        rep = run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"], proc,
                         deadline=None)
        assert rep.indexed == 5 and rep.remaining == 0
        nc.files = {k: ("e2", v[1]) for k, v in nc.files.items()}
        import time as _time
        calls = {"n": 0}
        real_time = _time.time

        def fake_time():
            calls["n"] += 1
            return 0 if t["n"] < 7 else 10**10
        ing.time.time = fake_time
        rep = run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"], proc, deadline=1)
    finally:
        ing.extract_file = real
        ing.time.time = real_time
    assert rep.stopped_by_deadline and rep.indexed == 2 and rep.remaining == 3
    assert "3 fichier(s) restant(s), environ 2 nuit(s)" in rep.summary()


def test_redact_ignores_ordinary_words_after_keywords():
    from pbkb.claude import redact

    # faux positif vu le 13/12 dans une réponse d'Atlas
    assert redact("Je ne trouve pas d'information identifiant une baie nommée B2") == (
        "Je ne trouve pas d'information identifiant une baie nommée B2", 0)
    assert redact("le mot de passe de la GTB")[1] == 0
    assert redact("le pin parasol")[1] == 0
    for t in ("mot de passe Zebra", "mdp Azerty123!", "PIN 1234", "identifiants admin/admin", "code alarme 4242"):
        out, n = redact(t)
        assert n == 1 and "[MASQUÉ]" in out, t
