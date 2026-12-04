import io

from PIL import Image

from pbkb.models import OpenAICompat, image_tiles


def _png(w, h):
    buf = io.BytesIO()
    Image.new("L", (w, h), 255).save(buf, format="PNG")
    return buf.getvalue()


def _sizes(tiles):
    return [Image.open(io.BytesIO(t)).size for t in tiles]


def test_petite_page_inchangee():
    png = _png(2480, 3508)  # A4 à 300 dpi
    assert image_tiles(png, 9_000_000) == [png]
    assert image_tiles(png, 0) == [png]


def test_a3_coupe_en_tuiles():
    tiles = image_tiles(_png(4961, 3508), 9_000_000)  # A3 à 300 dpi
    assert 2 <= len(tiles) <= 4
    assert all(w * h <= 9_000_000 for w, h in _sizes(tiles))


def test_a0_reduit_puis_coupe():
    tiles = image_tiles(_png(14043, 9933), 9_000_000, max_tiles=4)  # A0 à 300 dpi
    assert len(tiles) <= 4
    assert all(w * h <= 9_000_000 for w, h in _sizes(tiles))


def test_une_seule_image_si_max_tiles_1():
    (tile,) = image_tiles(_png(14043, 9933), 9_000_000, max_tiles=1)
    w, h = Image.open(io.BytesIO(tile)).size
    assert w * h <= 9_000_000 and abs(w / h - 14043 / 9933) < 0.01


def test_ocr_lit_chaque_tuile(monkeypatch):
    c = OpenAICompat("http://x/v1", "k", "m", max_image_pixels=9_000_000, max_image_tiles=4)
    seen = []
    monkeypatch.setattr(c, "_ocr_one", lambda png: seen.append(png) or f"texte {len(seen)}")
    text = c.ocr_image(_png(4961, 3508))
    assert len(seen) >= 2 and text.startswith("texte 1\n\ntexte 2")
