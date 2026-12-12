"""Plans AutoCAD : DWG → DXF (valeurs exactes) + rendu image (analyse visuelle).

Le DXF donne les informations « sûres » sans modèle : textes, cotes avec leur valeur mesurée,
symboles (blocs) et leurs attributs (référence, adresse IP, repère…), calques. Le rendu image
est en plus décrit par le modèle de vision, pour ce que seule la lecture du dessin révèle.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable

from .extract import Page

log = logging.getLogger("pbkb.cad")

INSUNITS = {0: "", 1: "po", 2: "pi", 4: "mm", 5: "cm", 6: "m", 14: "dm"}

VISION_PROMPT = (
    "Ce rendu provient d'un plan AutoCAD du Palm Beach (Cannes). Décris de façon factuelle ce qui "
    "y figure : type de plan, locaux et leurs noms, équipements et symboles visibles avec leur "
    "position relative, légende, cartouche (titre, indice, date). Recopie exactement les valeurs "
    "lisibles. N'invente rien ; si un élément est illisible, dis-le."
)


class ConversionError(RuntimeError):
    pass


def dwg_to_dxf(dwg: Path, out_dir: Path, command: str, timeout: int = 900) -> Path:
    """Convertit un DWG avec la commande configurée. `{input}` / `{output}` / `{outdir}` sont remplacés.

    LibreDWG : ``dwg2dxf --as r2018 -y -o {output} {input}``
    ODA File Converter : ``ODAFileConverter {indir} {outdir} ACAD2018 DXF 0 1 {name}``
    """
    out = out_dir / (dwg.stem + ".dxf")
    args = [a.format(input=str(dwg), output=str(out), outdir=str(out_dir), indir=str(dwg.parent),
                     name=dwg.name) for a in shlex.split(command)]
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise ConversionError(f"convertisseur DWG introuvable : {args[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise ConversionError(f"conversion DWG trop longue (> {timeout} s)") from e
    if not out.exists() or out.stat().st_size == 0:
        raise ConversionError(f"conversion DWG en échec (code {res.returncode}) : {res.stderr.strip()[-400:]}")
    return out


def _safe(s: str) -> str:
    """Retire les caractères impossibles à encoder (octets mal décodés dans certains DXF)."""
    return str(s).encode("utf-8", "replace").decode("utf-8")


def _clean(s: str) -> str:
    return " ".join(_safe(s).split())


def _fmt(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".")


def _load(path: Path):
    import ezdxf
    from ezdxf import recover

    try:
        return ezdxf.readfile(path)
    except Exception:  # structure invalide, encodage, attribut inconnu… : mode réparation
        doc, auditor = recover.readfile(path)
        log.warning("DXF réparé (%d erreurs) : %s", len(auditor.errors), path.name)
        return doc


def describe_layout(layout, units: str) -> str:
    texts: list[tuple[str, str]] = []
    dims: list[tuple[str, str]] = []
    blocks: Counter = Counter()
    attribs: dict[str, list[str]] = defaultdict(list)
    for e in layout:
        t = e.dxftype()
        layer = e.dxf.get("layer", "0")
        if t == "TEXT":
            if _clean(e.dxf.text):
                texts.append((layer, _clean(e.dxf.text)))
        elif t == "MTEXT":
            if _clean(e.plain_text()):
                texts.append((layer, _clean(e.plain_text())))
        elif t == "DIMENSION":
            try:
                m = e.get_measurement()
                value = _fmt(m) if isinstance(m, (int, float)) else _fmt(abs(m))
            except Exception:
                value = "?"
            override = _clean(e.dxf.get("text", ""))
            shown = override.replace("<>", value) if override and override != "<>" else value
            label = f"{shown} {units}".strip()
            if shown != value:
                label += f" (mesure réelle {value} {units})".rstrip()
            dims.append((layer, label))
        elif t == "INSERT":
            name = e.dxf.name
            if name.startswith("*"):  # blocs anonymes (cotes, hachures)
                continue
            blocks[name] += 1
            vals = [f"{a.dxf.tag}={_clean(a.dxf.text)}" for a in e.attribs if _clean(a.dxf.text)]
            if vals:
                attribs[name].append(", ".join(vals))
        elif t == "MULTILEADER":
            try:
                txt = _clean(e.context.mtext.default_content) if e.context.mtext else ""
                if txt:
                    texts.append((layer, txt))
            except Exception:
                pass

    parts = []
    if texts:
        by_layer = defaultdict(list)
        for layer, txt in texts:
            by_layer[layer].append(txt)
        parts.append("Textes :\n" + "\n".join(f"- [{l}] " + " | ".join(v) for l, v in sorted(by_layer.items())))
    if dims:
        parts.append("Cotes (valeurs du dessin) :\n" + "\n".join(f"- [{l}] {d}" for l, d in dims))
    if blocks:
        lines = []
        for name, n in blocks.most_common():
            line = f"- {name} × {n}"
            if attribs.get(name):
                line += " : " + " ; ".join(attribs[name][:50])
                if len(attribs[name]) > 50:
                    line += f" ; … ({len(attribs[name]) - 50} autres)"
            lines.append(line)
        parts.append("Symboles (blocs) et attributs :\n" + "\n".join(lines))
    return "\n\n".join(parts)


def render_png(layout, dpi: int = 150) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    from ezdxf.addons.drawing import matplotlib as draw

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "plan.png"
        draw.qsave(layout, str(out), bg="#FFFFFF", dpi=dpi, size_inches=(16.5, 11.7))  # A3 paysage
        return out.read_bytes()


def extract_dxf(path: Path, vision: Callable[[bytes, str], str] | None = None, dpi: int = 150,
                workers: int = 1) -> list[Page]:
    """Une « page » par présentation (Objet + présentations papier non vides), puis, si un modèle de
    vision est configuré, une page de description visuelle par présentation."""
    doc = _load(path)
    units = INSUNITS.get(int(doc.header.get("$INSUNITS", 0) or 0), "")
    pages: list[Page] = []
    layouts = [doc.modelspace()] + [doc.layouts.get(n) for n in doc.layouts.names_in_taborder() if n != "Model"]
    layers = sorted(_clean(l.dxf.name) for l in doc.layers if l.dxf.get("name"))
    n = 0
    rendered = []
    for lay in layouts:
        if len(lay) == 0:
            continue
        name = "espace objet" if lay.name == "Model" else f"présentation {lay.name}"
        body = describe_layout(lay, units)
        if not body:
            continue
        n += 1
        head = f"Plan AutoCAD — {name}" + (f" — unités : {units}" if units else "")
        if n == 1 and layers:
            head += "\nCalques : " + ", ".join(layers[:200])
        pages.append(Page(n, _safe(head + "\n\n" + body), "dxf", name))
        rendered.append((lay, name))
    if vision is not None:
        from .parallel import Failed, pmap

        images = []
        for lay, name in rendered:  # rendu un à un (matplotlib n'est pas multi-fils)
            try:
                images.append((name, render_png(lay, dpi)))
            except Exception:
                log.exception("rendu en échec (%s, %s)", path.name, name)
        descs = pmap(lambda im: vision(im[1], VISION_PROMPT).strip(), images, workers)
        for (name, png), desc in zip(images, descs):
            if isinstance(desc, Failed):
                log.error("vision en échec (%s, %s) : %s", path.name, name, desc.error)
                continue
            if desc:
                n += 1
                pages.append(Page(n, f"Description visuelle — {name}\n{desc}", "vision", f"{name}, vue", image=png))
    return pages


# --------------------------------------------------------------------- DWG : conversions de repli

_TEXT_KEYS = ("text_value", "text", "default_value", "tag", "prompt")


def converter_version(command: str) -> str:
    """Signature du convertisseur DWG (commande + version de LibreDWG si disponible) : quand elle
    change, les plans jugés illisibles sont retentés."""
    try:
        out = subprocess.run(["dwgread", "--version"], capture_output=True, text=True, timeout=30)
        version = (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else ""
    except (OSError, subprocess.TimeoutExpired):
        version = ""
    return f"{command} | {version}".strip(" |")


_DWG_VERSIONS = {"AC1012": "R13", "AC1014": "R14", "AC1015": "AutoCAD 2000", "AC1018": "AutoCAD 2004",
                 "AC1021": "AutoCAD 2007", "AC1024": "AutoCAD 2010", "AC1027": "AutoCAD 2013",
                 "AC1032": "AutoCAD 2018"}


def dwg_version(dwg: Path) -> str:
    """Version du format DWG lue dans les 6 premiers octets (AC1032 = AutoCAD 2018…)."""
    try:
        with open(dwg, "rb") as fh:
            magic = fh.read(6).decode("ascii", errors="replace")
    except OSError:
        return "version inconnue"
    return f"{magic} {_DWG_VERSIONS[magic]}" if magic in _DWG_VERSIONS else f"en-tête {magic!r}"


def dwg_texts(dwg: Path, timeout: int = 600, max_chars: int = 400_000) -> list[str]:
    """Textes d'un DWG lus directement par LibreDWG (dwgread -O JSON), sans passer par le DXF.

    Dernier recours pour les plans que la conversion DXF ne permet pas de relire : on perd la
    structure (présentations, cotes calculées) mais on garde les textes, étiquettes et attributs.
    """
    import json

    out = dwg.with_suffix(".json")
    try:
        res = subprocess.run(["dwgread", "-O", "JSON", "-o", str(out), str(dwg)], capture_output=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise ConversionError(f"lecture DWG directe impossible : {e}") from e
    if not out.exists() or out.stat().st_size == 0:
        detail = (res.stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
        raise ConversionError(f"lecture DWG directe en échec (code {res.returncode})" + (f" : {detail}" if detail else ""))
    raw = out.read_bytes().decode("utf-8", errors="replace")
    # LibreDWG écrit « nan » / « -nan » / « inf » pour des coordonnées invalides : ce n'est pas du JSON
    raw = re.sub(r"(?<=[:\[,\s])-?(?:nan|inf)(?=[,\]\s}])", "null", raw)
    data = json.loads(raw)
    seen, texts, total = set(), [], 0

    def walk(o) -> None:
        nonlocal total
        if total >= max_chars:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if k in _TEXT_KEYS and isinstance(v, str):
                    t = _clean(v.replace("\\P", " "))
                    if len(t) >= 2 and t not in seen:
                        seen.add(t)
                        texts.append(t)
                        total += len(t) + 1
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return texts


def extract_dwg(dwg: Path, out_dir: Path, command: str, vision: Callable[[bytes, str], str] | None = None,
                dpi: int = 150, workers: int = 1) -> list[Page]:
    """DWG → pages. Trois essais : conversion DXF normale, conversion « minimale » de LibreDWG
    (-m, plus tolérante), puis lecture directe des textes du DWG."""
    errors = []
    attempts = [command]
    args = shlex.split(command)
    if args and Path(args[0]).name == "dwg2dxf" and "-m" not in args:
        program, _, rest = command.strip().partition(" ")
        attempts.append(f"{program} -m {rest}".strip())
    for cmd in attempts:
        try:
            for old in out_dir.glob("*.dxf"):
                old.unlink()
            return extract_dxf(dwg_to_dxf(dwg, out_dir, cmd), vision, dpi, workers)
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}"[:200])
    try:
        texts = dwg_texts(dwg)
    except ConversionError as e:
        errors.append(str(e)[:300])
        texts = []
    if not texts:
        raise ConversionError(f"plan illisible ({dwg_version(dwg)}) : " + " | ".join(errors))
    log.warning("plan lu en mode texte seul (%s) : %s", errors[-1][:120], dwg.name)
    return [Page(1, _safe("Plan AutoCAD — textes du dessin (lecture simplifiée)\n\n" + "\n".join(texts)),
                 "dwg-texte", "textes du plan")]

