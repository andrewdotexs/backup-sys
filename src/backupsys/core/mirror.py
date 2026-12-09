"""Modalità specchio: cosa togliere dalla copia corrente perché non esiste più sul PC.

Regole di sicurezza:
- si toglie solo ciò che si trova in ``current/`` e non corrisponde a nessun file o cartella letti dal PC;
- MAI nulla sotto un percorso "protetto" (cartella o file non leggibili, collegamenti non seguiti,
  sorgente non accessibile): non sapere cosa c'è non equivale a "è stato cancellato";
- se una cartella intera non esiste più, si sposta la cartella (un solo rename, niente cartelle vuote);
- lo spostamento va in ``removed/<data>/`` (vedi ``SafeWriter.remove_from_current``), non è una cancellazione.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from backupsys.core.fsutil import IS_WINDOWS, display_path, long_path
from backupsys.core.layout import PARTIAL_SUFFIX, JobLayout
from backupsys.core.planner import dest_path_for
from backupsys.core.scanner import ScanResult


def _key(s: str) -> str:
    return s.lower() if IS_WINDOWS else s


def _norm(p: str) -> str:
    # senza il prefisso \\?\ (os.walk su long_path lo aggiunge su Windows): altrimenti i confronti falliscono
    return os.path.normcase(os.path.normpath(display_path(p)))


@dataclass
class MirrorPlan:
    targets: list[Path] = field(default_factory=list)  # file/cartelle più in alto da togliere
    files: int = 0  # file coinvolti (compresi quelli dentro le cartelle)
    renamed_old_names: int = 0  # di cui vecchi nomi di file rinominati/spostati (il dato resta in current/)

    @property
    def deletions(self) -> int:
        """File davvero spariti dal PC (non semplici spostamenti)."""
        return self.files - self.renamed_old_names


def plan_mirror(
    layout: JobLayout, scanned: ScanResult, encrypted: bool, rename_sources: set[str] | None = None
) -> MirrorPlan:
    """``rename_sources``: percorsi (normcase) dei file in current/ riconosciuti come vecchi nomi di file spostati."""
    plan = MirrorPlan()
    current = Path(layout.current)
    if not current.is_dir():
        return plan
    keep_files = {_norm(dest_path_for(layout, f, encrypted)) for f in scanned.files}
    pc_dirs = {_key(d) for d in scanned.dirs}
    protected = [_key(p) for p in scanned.protected]
    renamed = rename_sources or set()

    def is_protected(rel: str) -> bool:
        k = _key(rel)
        return any(k == p or k.startswith(p + "/") for p in protected)

    def contains_protected(rel: str) -> bool:
        k = _key(rel) + "/"
        return any(p.startswith(k) for p in protected)

    def count(path: str) -> None:
        if _norm(path) in renamed:
            plan.renamed_old_names += 1
        plan.files += 1

    stack: list[tuple[str, str]] = [(str(current), "")]
    while stack:
        d, drel = stack.pop()
        try:
            with os.scandir(long_path(d)) as it:
                entries = list(it)
        except OSError:
            continue  # cartella del backup non leggibile: non si tocca
        for e in entries:
            if e.name.endswith(PARTIAL_SUFFIX):
                continue
            rel = f"{drel}/{e.name}" if drel else e.name
            path = os.path.join(d, e.name)
            if is_protected(rel):
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if _key(rel) in pc_dirs or contains_protected(rel):
                    stack.append((path, rel))
                    continue
                plan.targets.append(Path(path))
                for root, _dirs, files in os.walk(long_path(path)):
                    for fn in files:
                        if not fn.endswith(PARTIAL_SUFFIX):
                            count(os.path.join(root, fn))
            elif _norm(path) not in keep_files:
                plan.targets.append(Path(path))
                count(path)
    plan.targets.sort()
    return plan
