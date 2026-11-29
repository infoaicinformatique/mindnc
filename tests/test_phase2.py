import subprocess
import sys
from pathlib import Path

import ezdxf
import pytest

from pbkb.acl import Acl
from pbkb.cad import ConversionError, dwg_to_dxf, extract_dxf
from pbkb.ingest import Processors, State, kind_of, run_ingest
from pbkb.media import extract_media, group_sentences, keyframes, Sentence, ts

from conftest import FakeEmbedder, FakeLLM, FakeNextcloud, make_pdf


# ------------------------------------------------------------------ fixtures

def make_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = 4  # mm
    doc.layers.add("COTES")
    doc.layers.add("RESEAU")
    msp = doc.modelspace()
    msp.add_text("Salon Croisette", dxfattribs={"layer": "0"}).set_placement((0, 0))
    msp.add_mtext("Baie de brassage B2\\PNiveau -1", dxfattribs={"layer": "RESEAU"})
    msp.add_linear_dim(base=(0, 5), p1=(0, 0), p2=(4200, 0), dxfattribs={"layer": "COTES"}).render()
    msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(0, 2850), angle=90, text="<> HSP",
                       dxfattribs={"layer": "COTES"}).render()
    blk = doc.blocks.new("PRISE_RJ45")
    blk.add_circle((0, 0), 50)
    blk.add_attdef("REF", (0, 60))
    blk.add_attdef("IP", (0, 120))
    for i, (ref, ip) in enumerate([("P01", "10.0.12.5"), ("P02", "10.0.12.6"), ("P03", "")]):
        ins = msp.add_blockref("PRISE_RJ45", (1000 * i, 1000), dxfattribs={"layer": "RESEAU"})
        ins.add_auto_attribs({"REF": ref, "IP": ip})
    paper = doc.layouts.new("A1")
    paper.add_text("Cartouche : Palm Beach — Plan réseau — indice C")
    doc.saveas(path)
    return path


def make_video(path: Path, seconds: int = 40) -> Path:
    half = seconds // 2
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=red:s=320x240:d={half}",
        "-f", "lavfi", "-i", f"color=c=blue:s=320x240:d={half}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


class FakeASR:
    """Rend une phrase par tronçon, horodatée relativement au tronçon."""
    def __init__(self):
        self.calls = 0

    def __call__(self, audio: bytes, name: str) -> dict:
        assert audio[:4] == b"RIFF"
        self.calls += 1
        return {"text": "x", "segments": [{"start": 1.0, "end": 4.0, "text": f"phrase du tronçon {self.calls}"}]}


# ---------------------------------------------------------------------- CAD

def test_extract_dxf_values_blocks_layers(tmp_path):
    seen = []
    pages = extract_dxf(make_dxf(tmp_path / "plan.dxf"),
                        vision=lambda png, prompt: seen.append(png[:4]) or "Plan réseau, baie B2 au nord.")
    model = pages[0]
    assert model.method == "dxf" and model.loc == "espace objet"
    assert "unités : mm" in model.text and "Calques :" in model.text and "RESEAU" in model.text
    assert "[COTES] 4200 mm" in model.text
    assert "2850 HSP mm (mesure réelle 2850 mm)" in model.text
    assert "PRISE_RJ45 × 3" in model.text and "REF=P01, IP=10.0.12.5" in model.text
    assert "Salon Croisette" in model.text and "Baie de brassage B2 Niveau -1" in model.text
    paper = next(p for p in pages if p.loc == "présentation A1")
    assert "indice C" in paper.text
    visions = [p for p in pages if p.method == "vision"]
    assert len(visions) == 2 and visions[0].loc == "espace objet, vue" and seen == [b"\x89PNG"] * 2


def test_dwg_conversion_command(tmp_path):
    src = make_dxf(tmp_path / "ref.dxf")
    fake = tmp_path / "fake_conv.py"
    fake.write_text(f"import shutil,sys; shutil.copy({str(src)!r}, sys.argv[2])")
    dwg = tmp_path / "in" / "plan salle.dwg"
    dwg.parent.mkdir()
    dwg.write_bytes(b"AC1032fake")
    out = dwg_to_dxf(dwg, tmp_path / "in", f"{sys.executable} {fake} {{input}} {{output}}")
    assert out.name == "plan salle.dxf" and "PRISE_RJ45" in out.read_text(errors="ignore")
    with pytest.raises(ConversionError, match="introuvable"):
        dwg_to_dxf(dwg, tmp_path, "commande-inexistante {input} {output}")
    with pytest.raises(ConversionError, match="échec"):
        dwg_to_dxf(dwg, tmp_path / "vide", f"{sys.executable} -c pass {{input}}")


# -------------------------------------------------------------------- vidéo

def test_timestamps_and_grouping():
    assert ts(0) == "00:00" and ts(135) == "02:15" and ts(3725) == "1:02:05"
    groups = group_sentences([Sentence(0, 20, "a"), Sentence(20, 50, "b"), Sentence(50, 70, "c")], window=60)
    assert groups == [(0, 50, "a b"), (50, 70, "c")]


def test_keyframes_dedupe(tmp_path):
    video = make_video(tmp_path / "v.mp4", 40)
    (tmp_path / "f").mkdir()
    frames = keyframes(video, tmp_path / "f", every=10, max_frames=10)
    assert [round(t) for t, _ in frames] == [5, 25]  # 4 images, 2 couleurs → 2 retenues


def test_extract_media_video_and_audio(tmp_path):
    video = make_video(tmp_path / "visite TGBT.mp4", 40)
    asr = FakeASR()
    prompts = []
    pages = extract_media(video, asr, lambda png, p: prompts.append(p) or "Armoire électrique Legrand",
                          segment_seconds=15, frame_every=10, max_frames=10)
    tr = [p for p in pages if p.method == "transcript"]
    assert asr.calls == 3  # 40 s en tronçons de 15 s
    # 3 phrases (1–4 s de chaque tronçon de 15 s) → un passage de 00:01 à 00:34 (30 + 4 s)
    assert len(tr) == 1 and tr[0].loc == "00:01–00:34"
    assert "phrase du tronçon 1 phrase du tronçon 2 phrase du tronçon 3" in tr[0].text
    vis = [p for p in pages if p.method == "vision"]
    assert [p.loc for p in vis] == ["image à 00:05", "image à 00:25"] and "à 00:05" in prompts[0]

    audio = tmp_path / "note.wav"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=5",
                    str(audio)], check=True)
    pages = extract_media(audio, FakeASR(), lambda png, p: pytest.fail("pas d'image dans un audio"))
    assert [p.method for p in pages] == ["transcript"]


# ------------------------------------------------------- indexation complète

def test_ingest_dispatch_order_caps_and_answer(tmp_path, store, acl):
    nc = FakeNextcloud({
        "/KB/Vidéos/visite.mp4": ("e", make_video(tmp_path / "v.mp4", 20).read_bytes()),
        "/KB/Plans/reseau.dxf": ("e", make_dxf(tmp_path / "p.dxf").read_bytes()),
        "/KB/Docs/notice.pdf": ("e", make_pdf(["Notice de la baie B2, garantie 5 ans"])),
        "/KB/Docs/notes.docx": ("e", b"ignored"),
    })
    assert kind_of("/a/B.DWG") == "cad" and kind_of("/a/b.MOV") == "media" and kind_of("/a/b.docx") is None
    order = []
    proc = Processors(chunk_size=600, overlap=50, min_native_chars=10,
                      vision=lambda png, p: order.append("vision") or "description")
    real = nc.download_to
    nc.download_to = lambda path, dest: (order.append(path), real(path, dest))
    st = State(tmp_path / "s.json")
    r = run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)
    assert r.errors == [] and r.indexed == 3 and dict(r.by_kind) == {"pdf": 1, "cad": 1, "media": 1}
    paths = [o for o in order if o != "vision"]
    assert paths == ["/KB/Docs/notice.pdf", "/KB/Plans/reseau.dxf", "/KB/Vidéos/visite.mp4"]

    # La transcription devient disponible : seule la vidéo est retraitée
    proc.transcribe = FakeASR()
    r = run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc)
    assert (r.indexed, r.unchanged, dict(r.by_kind)) == (1, 2, {"media": 1})

    llm = FakeLLM()
    from pbkb.answer import answer
    a = answer("cote PRISE_RJ45 RESEAU 4200", ["kb-tous"], store, FakeEmbedder(), llm)
    assert "reseau.dxf, espace objet" in llm.calls[-1][1]["content"]
    assert "Cotes (valeurs du dessin)" in llm.calls[-1][1]["content"]


def test_ingest_deadline_inside_video(tmp_path, store, acl):
    import time
    nc = FakeNextcloud({"/KB/v.mp4": ("e", make_video(tmp_path / "v.mp4", 20).read_bytes())})
    calls = []

    def slow_asr(audio, name):
        calls.append(name)
        return {"segments": [{"start": 0, "end": 1, "text": "x"}]}

    proc = Processors(transcribe=slow_asr, segment_seconds=5)
    st = State(tmp_path / "s.json")
    r = run_ingest(nc, store, FakeEmbedder(), acl, st, ["/KB"], proc, deadline=time.time() + 0.0)
    assert r.stopped_by_deadline and r.indexed == 0 and st.files == {}


def test_too_big_skipped(tmp_path, store, acl):
    nc = FakeNextcloud({"/KB/a.pdf": ("e", make_pdf(["x" * 50]))})
    r = run_ingest(nc, store, FakeEmbedder(), acl, State(tmp_path / "s.json"), ["/KB"], Processors(max_file_mb=0))
    assert r.too_big == 1 and r.indexed == 0
