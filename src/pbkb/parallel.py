"""Appels parallèles aux modèles (OCR, vision, relevé) : la nuit, les deux cartes d'IA-Station ne
sont occupées que si beaucoup de requêtes leur arrivent en même temps."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, TypeVar

T = TypeVar("T")
R = TypeVar("R")


class Failed:
    """Résultat d'un appel en échec (l'exception est gardée pour le journal)."""

    def __init__(self, error: BaseException):
        self.error = error


def pmap(fn: Callable[[T], R], items: Iterable[T], workers: int = 1) -> list[R | Failed]:
    """fn sur chaque élément, `workers` à la fois, résultats dans l'ordre des éléments.
    Une exception ne s'arrête pas aux autres : elle est rendue sous forme de Failed."""
    items = list(items)

    def safe(x):
        try:
            return fn(x)
        except Exception as e:  # noqa: BLE001 — rendu à l'appelant, qui décide
            return Failed(e)

    if workers <= 1 or len(items) <= 1:
        return [safe(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items)), thread_name_prefix="pbkb-gpu") as pool:
        return list(pool.map(safe, items))
