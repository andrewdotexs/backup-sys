"""Scansione delle cartelle sorgente con esclusioni stile glob."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache

from backupsys.core.fsutil import IS_WINDOWS, display_path, long_path, real_folder, source_key
from backupsys.core.layout import MARKER_NAME, ROOT_DIR


@dataclass(frozen=True, slots=True)
class SourceFile:
    key: str  # chiave della sorgente (es. "C/Users/andrea/Documenti")
    rel: str  # percorso relativo alla sorgente, separatore "/"
    abs_path: str
    size: int
    mtime_ns: int

    @property
    def backup_rel(self) -> str:
        """Percorso relativo dentro ``current/``."""
        return f"{self.key}/{self.rel}"


@dataclass
class ScanResult:
    files: list[SourceFile] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)  # (percorso, messaggio)
    excluded: int = 0
    unreadable_sources: list[str] = field(default_factory=list)  # cartelle sorgente non leggibili del tutto
    #: cartelle presenti sul PC (percorsi relativi a current/, es. "C/Users/flavi/Documenti")
    dirs: set[str] = field(default_factory=set)
    #: percorsi (relativi a current/) da non toccare mai in modalità specchio: cartelle o file non letti,
    #: collegamenti non seguiti, sorgenti non leggibili. Vale anche per tutto ciò che sta sotto.
    protected: set[str] = field(default_factory=set)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    p = pattern.replace("\\", "/").strip()
    if "/" not in p:
        p = "**/" + p  # senza "/" il pattern vale per il nome in qualsiasi cartella
    out = []
    i = 0
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif p.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    flags = re.IGNORECASE if IS_WINDOWS else 0
    return re.compile("^" + "".join(out) + "$", flags)


_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def is_absolute_exclude(pattern: str) -> bool:
    """Un'esclusione è un percorso esatto se è assoluto (``C:\\...``, ``\\\\server\\...``, ``/...`` su POSIX)."""
    p = pattern.strip()
    return bool(_ABS_RE.match(p)) or (not IS_WINDOWS and p.startswith("/"))


def norm_abs(path: str) -> str:
    """Forma canonica di un percorso assoluto per il confronto (senza ``\\\\?\\``, maiuscole ignorate su Windows)."""
    return os.path.normcase(os.path.normpath(display_path(path)))


class Excluder:
    """Esclusioni del job: schemi glob relativi alla sorgente (``*.tmp``, ``**/cache/**``) oppure percorsi
    assoluti esatti di file o cartelle (``C:\\Users\\flavi\\posta.pst``), come quelli aggiunti dal pulsante
    «Escludi» nello storico."""

    def __init__(self, patterns: list[str]) -> None:
        self.paths = {norm_abs(p.strip()) for p in patterns if p.strip() and is_absolute_exclude(p)}
        self.patterns = [_compile(p) for p in patterns if p.strip() and not is_absolute_exclude(p)]

    def path_excluded(self, abs_path: str) -> bool:
        return bool(self.paths) and norm_abs(abs_path) in self.paths

    def file_excluded(self, rel: str) -> bool:
        return any(p.match(rel) for p in self.patterns)

    def dir_excluded(self, rel: str) -> bool:
        probe = rel + "/"
        return any(p.match(rel) or p.match(probe) for p in self.patterns)


def _is_link(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)
    return bool(is_junction and is_junction())


def scan_source(source: str, excluder: Excluder, follow_symlinks: bool, result: ScanResult) -> None:
    key = source_key(source)  # la chiave resta quella del percorso configurato
    real = real_folder(source)
    root = long_path(real)
    if not os.path.isdir(root):
        result.errors.append((source, "Cartella sorgente non trovata o non accessibile"))
        result.unreadable_sources.append(source)
        result.protected.add(key)
        return
    parts = key.split("/")
    result.dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))  # la sorgente e i suoi antenati
    stack: list[tuple[str, str]] = [(root, "")]
    while stack:
        dir_abs, dir_rel = stack.pop()
        try:
            it = os.scandir(dir_abs)
        except OSError as e:
            msg = f"Impossibile leggere la cartella: {e.strerror or e}"
            if not dir_rel:
                result.unreadable_sources.append(source)
            result.protected.add(f"{key}/{dir_rel}" if dir_rel else key)
            result.errors.append((display_path(dir_abs), msg))
            continue
        with it:
            for entry in it:
                rel = f"{dir_rel}/{entry.name}" if dir_rel else entry.name
                try:
                    if not follow_symlinks and _is_link(entry):
                        result.protected.add(f"{key}/{rel}")
                        continue
                    if excluder.path_excluded(entry.path):
                        result.excluded += 1
                        continue
                    if entry.is_dir(follow_symlinks=follow_symlinks):
                        if entry.name == ROOT_DIR and os.path.exists(os.path.join(entry.path, MARKER_NAME)):
                            continue  # non fare il backup di un disco di backup dentro la sorgente
                        if excluder.dir_excluded(rel):
                            result.excluded += 1
                            continue
                        result.dirs.add(f"{key}/{rel}")
                        stack.append((entry.path, rel))
                    elif entry.is_file(follow_symlinks=follow_symlinks):
                        if entry.name.endswith(".bsys-partial") or excluder.file_excluded(rel):
                            result.excluded += 1
                            continue
                        st = entry.stat(follow_symlinks=follow_symlinks)
                        result.files.append(SourceFile(key, rel, entry.path, st.st_size, st.st_mtime_ns))
                except OSError as e:
                    result.protected.add(f"{key}/{rel}")
                    result.errors.append((display_path(entry.path), f"Errore di accesso: {e.strerror or e}"))


def scan(sources: list[str], excludes: list[str], follow_symlinks: bool = False) -> ScanResult:
    result = ScanResult()
    excluder = Excluder(excludes)
    for s in sources:
        scan_source(s, excluder, follow_symlinks, result)
    result.files.sort(key=lambda f: f.backup_rel)
    return result


def iter_files(result: ScanResult) -> Iterator[SourceFile]:
    yield from result.files
