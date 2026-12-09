"""Rotazione delle vecchie versioni (D3) — L'UNICO modulo del programma che può cancellare.

Regole (verificate dai test):
- cancella SOLO cartelle intere ``<disco>/backup-sys/<job>/versions/<timestamp>`` e (modalità specchio)
  ``<disco>/backup-sys/<job>/removed/<timestamp>``;
- MAI nulla dentro ``current/``;
- MAI versioni più giovani di ``min_age_days`` (file rimossi dal PC: ``removed_min_age_days``),
  né quelle dell'esecuzione in corso;
- si ferma appena rientra nei limiti; se non può rientrare, non cancella altro.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from backupsys.config.models import RetentionPolicy
from backupsys.core.fsutil import disk_usage, long_path
from backupsys.core.layout import CURRENT, REMOVED, ROOT_DIR, TS_RE, VERSIONS, DestLayout, parse_timestamp


class RetentionSafetyError(Exception):
    pass


@dataclass
class RetentionReport:
    deleted: list[tuple[str, int]] = field(default_factory=list)  # (cartella, byte liberati)
    versions_bytes_before: int = 0
    versions_bytes_after: int = 0
    backup_bytes_after: int = 0  # calcolato solo se è impostata una quota
    within_limits: bool = True
    message: str = ""

    @property
    def freed_bytes(self) -> int:
        return sum(b for _, b in self.deleted)


#: Sopra questa dimensione i file vengono identificati (volume + indice) per non contare due volte
#: gli hard link creati dal riconoscimento delle rinomine. Sotto, il doppio conteggio è trascurabile e
#: su Windows evitiamo una chiamata di sistema in più per ogni file.
LINK_CHECK_MIN = 1024 * 1024


def _file_identity(e: os.DirEntry[str], st: os.stat_result) -> tuple[int, int] | None:
    ino, dev = st.st_ino, st.st_dev
    if not ino:  # Windows: DirEntry.stat() non fornisce l'indice del file
        try:
            full = os.stat(e.path, follow_symlinks=False)
        except OSError:
            return None
        ino, dev = full.st_ino, full.st_dev
        if full.st_nlink <= 1:
            return None
    elif st.st_nlink <= 1:
        return None
    return (dev, ino)


def tree_size(path: Path, seen: set[tuple[int, int]] | None = None) -> int:
    """Byte occupati da ``path``; gli hard link (file grandi) sono contati una volta sola.

    ``seen`` condiviso tra più chiamate evita il doppio conteggio anche tra cartelle diverse.
    """
    seen = set() if seen is None else seen
    total = 0
    stack = [long_path(path)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                            continue
                        st = e.stat(follow_symlinks=False)
                        if st.st_size >= LINK_CHECK_MIN:
                            ident = _file_identity(e, st)
                            if ident is not None:
                                if ident in seen:
                                    continue
                                seen.add(ident)
                        total += st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _assert_deletable(folder: Path, backup_root: Path) -> None:
    """Controllo di sicurezza sul percorso RISOLTO prima di ogni cancellazione."""
    real = folder.resolve()
    root = backup_root.resolve()
    if folder.is_symlink():
        raise RetentionSafetyError(f"Rifiuto: {folder} è un link")
    if not TS_RE.match(real.name):
        raise RetentionSafetyError(f"Rifiuto: {real.name} non è una cartella di versione")
    if real.parent.name not in (VERSIONS, REMOVED):
        raise RetentionSafetyError(f"Rifiuto: {real} non è dentro versions/ o removed/")
    job_root = real.parent.parent
    if job_root.parent != root or root.name != ROOT_DIR:
        raise RetentionSafetyError(f"Rifiuto: {real} non è nella struttura backup-sys")
    if CURRENT in real.relative_to(root).parts:
        raise RetentionSafetyError(f"Rifiuto: {real} è dentro current/")


@dataclass(frozen=True)
class _Candidate:
    folder: Path
    ts: str
    when: datetime
    area: str = VERSIONS  # VERSIONS oppure REMOVED


def _candidates(layout: DestLayout) -> list[_Candidate]:
    out: list[_Candidate] = []
    for job_root in layout.job_roots():
        for area in (VERSIONS, REMOVED):
            vdir = job_root / area
            if not vdir.is_dir():
                continue
            for p in vdir.iterdir():
                if p.is_dir() and not p.is_symlink() and TS_RE.match(p.name):
                    out.append(_Candidate(p, p.name, parse_timestamp(p.name), area))
    out.sort(key=lambda c: (c.when, c.ts))
    return out


#: Spazio libero minimo che deve restare sul disco dopo la copia (margine per file system e metadati):
#: il 2% del disco, al massimo 64 MB.
SPACE_MARGIN = 64 * 1024 * 1024


def space_margin(total: int) -> int:
    return min(SPACE_MARGIN, total // 50)


def backup_size(layout: DestLayout) -> int:
    """Byte occupati da backup-sys su questo disco (copie correnti + versioni + metadati di tutti i job)."""
    return tree_size(layout.root) if layout.root.is_dir() else 0


def measure(layout: DestLayout) -> tuple[int, int]:
    """(byte totali di backup-sys, byte delle sole versioni) con un'unica lettura del disco."""
    if not layout.root.is_dir():
        return 0, 0
    total = versions = 0
    seen: set[tuple[int, int]] = set()  # hard link condivisi tra current/, versions/ e removed/: contati una volta
    with os.scandir(long_path(layout.root)) as it:
        for e in it:
            if e.is_dir(follow_symlinks=False):
                job = Path(e.path)
                # current/ per prima: un dato condiviso con versions/ o removed/ non pesa sulle versioni
                children = sorted(job.iterdir(), key=lambda c: c.name != CURRENT) if job.is_dir() else []
                for child in children:
                    size = tree_size(child, seen) if child.is_dir() else child.stat().st_size
                    total += size
                    if child.name in (VERSIONS, REMOVED):  # versioni e file rimossi dal PC
                        versions += size
            elif e.is_file(follow_symlinks=False):
                total += e.stat(follow_symlinks=False).st_size
    return total, versions


def enforce(
    layout: DestLayout,
    policy: RetentionPolicy,
    reserve_bytes: int = 0,
    protect: set[str] | None = None,
    now: datetime | None = None,
    usage: Callable[[Path], tuple[int, int, int]] | None = None,
    log: Callable[[str, int], None] | None = None,
) -> RetentionReport:
    """Ruota le versioni più vecchie finché il disco rientra nei limiti della ``policy``.

    Si ruota quando almeno una di queste condizioni è vera:
    1. le versioni superano ``max_versions_percent`` della capacità (la quota, se impostata, altrimenti il disco);
    2. con una quota impostata, backup-sys + ``reserve_bytes`` supererebbe la quota;
    3. lo spazio libero non basta per scrivere ``reserve_bytes`` (+ margine di sicurezza).

    ``reserve_bytes``: spazio che l'esecuzione imminente dovrà scrivere.
    ``usage``: funzione (totale, usato, libero) iniettabile nei test.
    """
    usage = usage or (lambda p: disk_usage(p))
    now = now or datetime.now()
    protect = protect or set()
    min_age = {
        VERSIONS: timedelta(days=policy.min_age_days),
        REMOVED: timedelta(days=policy.removed_min_age_days),
    }
    report = RetentionReport()
    quota = int(policy.max_backup_gb * 2**30) if policy.max_backup_gb else None

    cands = _candidates(layout)
    # i dati condivisi (hard link) con current/ non si liberano cancellando una versione: non vanno contati
    seen: set[tuple[int, int]] = set()
    if cands:
        for job_root in layout.job_roots():
            tree_size(job_root / CURRENT, seen)
    sizes = {c.folder: tree_size(c.folder, seen) for c in cands}
    versions_bytes = sum(sizes.values())
    backup_bytes = backup_size(layout) if quota else 0
    report.versions_bytes_before = versions_bytes

    def over_limit() -> bool:
        total, _used, free = usage(layout.dest_path)  # riletto ogni volta: riflette ciò che è stato liberato
        capacity = quota or total
        if versions_bytes > capacity * policy.max_versions_percent / 100:
            return True
        if quota and backup_bytes + reserve_bytes > quota:
            return True
        return free - reserve_bytes < space_margin(total)

    for c in cands:
        if not over_limit():
            break
        if c.ts in protect or now - c.when < min_age[c.area]:
            continue
        _assert_deletable(c.folder, layout.root)
        size = sizes[c.folder]
        shutil.rmtree(long_path(c.folder))
        versions_bytes -= size
        backup_bytes -= size
        report.deleted.append((str(c.folder), size))
        if log:
            log(str(c.folder), size)
    report.versions_bytes_after = versions_bytes
    report.backup_bytes_after = backup_bytes
    report.within_limits = not over_limit()
    if not report.within_limits:
        report.message = (
            "Limiti di spazio non rispettati: le versioni rimaste sono troppo recenti per essere ruotate "
            f"(età minima {policy.min_age_days} giorni, {policy.removed_min_age_days} per i file rimossi dal PC) "
            "oppure la copia corrente occupa troppo spazio."
        )
    return report
