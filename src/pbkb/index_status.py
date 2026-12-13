"""État de l'index, consultable dans le chat (« état de l'index »).

L'indexation écrit sa progression dans data/ingest_status.json ; le bot la lit, avec
data/state.json (un enregistrement par document indexé), pour répondre. Le nombre de documents
est celui que la personne peut interroger (filtré par ses groupes) ; la progression globale
n'est donnée qu'en nombre de fichiers, sans aucun nom.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from collections import Counter
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Paris")
STALE_SECONDS = 15 * 60  # sans nouvelle activité depuis 15 min : indexation interrompue
KIND_LABEL = {"pdf": "PDF", "office": "Word/Excel/texte", "cad": "plans AutoCAD", "media": "vidéos/audios",
              "fiche": "fiches"}


class StatusWriter:
    """Progression de l'indexation, réécrite au fil de l'eau (écriture atomique)."""

    def __init__(self, path: str | Path, every: float = 10.0):
        self.path, self.every, self._last = Path(path), every, 0.0
        self.data: dict = {}

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)
        self._last = time.monotonic()

    def start(self, total: int) -> None:
        now = time.time()
        self.data = {"running": True, "started": now, "updated": now, "finished": None,
                     "total": total, "done": 0, "indexed": 0, "errors": 0}
        self._write()

    def step(self, indexed: int, errors: int, done: int, force: bool = False) -> None:
        self.data.update(updated=time.time(), indexed=indexed, errors=errors, done=done)
        if force or time.monotonic() - self._last >= self.every:
            self._write()

    def finish(self, stopped_by_deadline: bool = False) -> None:
        now = time.time()
        self.data.update(running=False, updated=now, finished=now, stopped_by_deadline=stopped_by_deadline)
        self._write()


def _when(ts: float) -> str:
    d = dt.datetime.fromtimestamp(ts, TZ)
    today = dt.datetime.now(TZ).date()
    day = "aujourd'hui" if d.date() == today else ("hier" if d.date() == today - dt.timedelta(days=1)
                                                   else d.strftime("le %d/%m"))
    return f"{day} à {d.strftime('%H:%M')}"


def _ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    return "à l'instant" if s < 60 else (f"il y a {s // 60} min" if s < 3600 else f"il y a {s // 3600} h {s % 3600 // 60:02d}")


def describe(groups: list[str], data_dir: str | Path = "data") -> str:
    data_dir = Path(data_dir)
    state_file, status_file = data_dir / "state.json", data_dir / "ingest_status.json"
    try:
        files = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    except (OSError, ValueError):
        files = {}
    from .acl import can_see

    visible = [f for f in files.values() if can_see(f.get("groups"), groups)]
    # interrogeables = au moins un passage indexé (les scans sans OCR et les vidéos sans transcription n'en ont pas)
    mine = [f for f in visible if int(f.get("chunks") or 0) > 0]
    empty = Counter(f.get("kind", "?") for f in visible if int(f.get("chunks") or 0) == 0)
    kinds = Counter(f.get("kind", "?") for f in mine)
    detail = ", ".join(f"{n} {KIND_LABEL.get(k, k)}" for k, n in kinds.most_common())
    lines = ["**État de la base de connaissances**", "",
             f"Documents que vous pouvez interroger : **{len(mine)}**" + (f" ({detail})" if detail else "")]
    if empty:
        lines.append("Sans texte exploitable pour l'instant : " + ", ".join(
            f"{n} {KIND_LABEL.get(k, k)}" for k, n in empty.most_common())
            + " (scans sans lecture OCR, vidéos sans transcription).")

    status = None
    try:
        status = json.loads(status_file.read_text(encoding="utf-8")) if status_file.exists() else None
    except (OSError, ValueError):
        status = None
    if status:
        total, done = status.get("total") or 0, status.get("done") or 0
        pct = f" ({done * 100 // total} %)" if total else ""
        if status.get("running") and time.time() - status.get("updated", 0) < STALE_SECONDS:
            lines.append(f"Indexation **en cours** depuis {_when(status['started'])} : {done} / {total} fichiers "
                         f"examinés{pct}, dernière activité {_ago(status['updated'])}.")
        elif status.get("running"):
            lines.append(f"Indexation **interrompue** : aucune activité depuis {_when(status['updated'])} "
                         f"({done} / {total} fichiers examinés{pct}). Elle reprendra à la prochaine indexation.")
        else:
            how = "arrêtée en fin de créneau de nuit" if status.get("stopped_by_deadline") else "terminée"
            lines.append(f"Dernière indexation **{how}** {_when(status['finished'])} : {status.get('indexed', 0)} "
                         f"fichier(s) indexé(s) ou mis à jour, {status.get('errors', 0)} en erreur.")
    elif state_file.exists():
        mtime = state_file.stat().st_mtime
        if time.time() - mtime < STALE_SECONDS:
            lines.append(f"Indexation **en cours** (dernière activité {_ago(mtime)}).")
        else:
            lines.append(f"Aucune indexation en cours. Dernière mise à jour de l'index {_when(mtime)}.")
    else:
        lines.append("L'index n'a pas encore été construit.")
    from .night_report import read, short

    night = read(data_dir)
    if night:
        lines.append(short(night))
    lines.append("Les nouveaux documents sont indexés chaque nuit.")
    return "\n".join(lines)
