"""Modalità specchio: la copia corrente su B diventa identica ad A; ciò che sparisce va in removed/<data>."""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from backupsys.catalog import db
from backupsys.config.models import RetentionPolicy
from backupsys.core import restore, retention
from backupsys.core.layout import TS_FORMAT, DestLayout
from tests.conftest import Env


@pytest.fixture
def menv(env: Env) -> Env:
    env.job.mirror = True
    return env


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} if root.exists() else set()


def _dirs(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_dir()} if root.exists() else set()


def _removed(env: Env) -> Path:
    return env.disks[0] / "backup-sys" / env.job.slug / "removed"


def test_moved_file_disappears_from_old_place(menv: Env) -> None:
    menv.write("vecchia/relazione.docx", "contenuto " * 100)
    menv.write("altro.txt", "x")
    menv.run()
    (menv.src / "nuova").mkdir()
    os.rename(menv.src / "vecchia" / "relazione.docx", menv.src / "nuova" / "relazione.docx")
    r = menv.run()
    d = r.dests[0]
    assert r.status == db.OK and d.linked == 1 and d.copied == 0 and d.removed == 1
    assert _files(menv.current()) == {"nuova/relazione.docx", "altro.txt"}  # identico al PC
    assert "vecchia" in _dirs(menv.current())  # la cartella esiste ancora sul PC (vuota)
    old = list(_removed(menv).rglob("relazione.docx"))
    assert len(old) == 1 and old[0].read_text() == "contenuto " * 100  # recuperabile


def test_deleted_file_and_folder_are_moved_not_deleted(menv: Env) -> None:
    menv.write("tenere.txt", "t")
    menv.write("bozza.txt", "da cancellare")
    menv.write("progetto/a/b/c.txt", "profondo")
    menv.write("progetto/d.txt", "d")
    menv.run()
    (menv.src / "bozza.txt").unlink()
    shutil.rmtree(menv.src / "progetto")
    r = menv.run()
    assert r.dests[0].removed == 3
    assert _files(menv.current()) == {"tenere.txt"}
    assert _dirs(menv.current()) == set()  # nessuna cartella vuota lasciata indietro
    rem = _files(_removed(menv))
    assert any(x.endswith("bozza.txt") for x in rem) and any(x.endswith("progetto/a/b/c.txt") for x in rem)


def test_removed_file_can_be_restored(menv: Env, tmp_path: Path) -> None:
    menv.write("importante.docx", "da recuperare")
    menv.run()
    (menv.src / "importante.docx").unlink()
    menv.run()
    layout = DestLayout(menv.disks[0]).job(menv.job.slug)
    areas = restore.areas(layout)
    rem_area = next(a for a in areas if a.startswith("removed/"))
    assert restore.area_label(rem_area).startswith("Rimosso dal PC il ")
    from backupsys.core.fsutil import source_key

    rel = f"{source_key(str(menv.src))}/importante.docx"
    rep = restore.restore(layout, menv.job, rem_area, rel, tmp_path / "out", None)
    assert not rep.errors and (tmp_path / "out" / "importante.docx").read_text() == "da recuperare"


def test_mirror_off_keeps_everything(env: Env) -> None:
    env.write("a.txt", "a")
    env.run()
    (env.src / "a.txt").unlink()
    r = env.run()
    assert r.dests[0].removed == 0 and (env.current() / "a.txt").exists()


def test_unreadable_folder_is_not_treated_as_deleted(menv: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    menv.write("ok/a.txt", "a")
    menv.write("segreta/b.txt", "b")
    menv.run()
    import backupsys.core.scanner as sc

    real_scandir = os.scandir

    def deny(path):  # type: ignore[no-untyped-def]
        # solo la cartella sul PC è illeggibile; quella sul disco di backup si legge normalmente
        if str(path).endswith("segreta") and str(path).startswith(str(menv.src)):
            raise PermissionError(13, "Accesso negato")
        return real_scandir(path)

    monkeypatch.setattr(sc.os, "scandir", deny)
    r = menv.run()
    monkeypatch.setattr(sc.os, "scandir", real_scandir)
    assert r.dests[0].removed == 0
    assert (menv.current() / "segreta" / "b.txt").read_text() == "b"


def test_missing_source_keeps_its_backup(menv: Env, tmp_path: Path) -> None:
    other = tmp_path / "pc" / "Foto"
    other.mkdir(parents=True)
    (other / "f.jpg").write_text("foto")
    menv.job.sources = [str(menv.src), str(other)]
    menv.write("a.txt", "a")
    menv.run()
    other.rename(tmp_path / "pc" / "Foto-scollegata")  # disco/cartella non disponibile
    r = menv.run()
    assert r.status == db.WARNING and r.dests[0].removed == 0
    from backupsys.core.fsutil import source_key

    cur = menv.disks[0] / "backup-sys" / menv.job.slug / "current"
    assert (cur / source_key(str(other)) / "f.jpg").read_text() == "foto"


def test_mass_deletion_pauses_then_override(menv: Env) -> None:
    menv.job.guard_min_files = 10
    for i in range(20):
        menv.write(f"f{i:02d}.txt", f"dato {i}")
    menv.run()
    for i in range(8):  # 40% cancellati: sopra la soglia del 20%
        (menv.src / f"f{i:02d}.txt").unlink()
    r = menv.run()
    assert r.status == db.PAUSED and "specchio" in r.dests[0].message
    assert len(_files(menv.current())) == 20  # nulla toccato
    r = menv.run(override_guard=True, trigger="confirm")
    assert r.status == db.OK and r.dests[0].removed == 8 and len(_files(menv.current())) == 12


def test_moves_do_not_trigger_mass_deletion_pause(menv: Env) -> None:
    menv.job.guard_min_files = 10
    for i in range(20):
        menv.write(f"vecchia/f{i:02d}.txt", f"dato {i}")
    menv.run()
    os.rename(menv.src / "vecchia", menv.src / "nuova")  # tutta la cartella spostata/rinominata
    r = menv.run()
    d = r.dests[0]
    assert r.status == db.OK and d.linked == 20 and d.copied == 0 and d.removed == 20
    assert {p.split("/")[0] for p in _files(menv.current())} == {"nuova"}


def test_excluded_later_is_removed(menv: Env) -> None:
    menv.write("cache/x.bin", "x")
    menv.write("doc.txt", "d")
    menv.run()
    menv.job.excludes.append("**/cache/**")
    r = menv.run()
    assert r.dests[0].removed == 1 and _files(menv.current()) == {"doc.txt"}


def test_no_mirror_after_failed_copy(menv: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno

    menv.write("vecchio.txt", "v")
    menv.run()
    (menv.src / "vecchio.txt").unlink()
    menv.write("nuovo.txt", "n")
    import backupsys.core.safe_writer as sw

    def full(*a: object, **k: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sw.SafeWriter, "store", full)
    r = menv.run()
    assert r.dests[0].status == db.FAILED and r.dests[0].removed == 0
    assert (menv.current() / "vecchio.txt").exists()


def test_space_not_double_counted_for_moved_big_file(menv: Env) -> None:
    big = b"q" * (2 * retention.LINK_CHECK_MIN)
    menv.write("a/video.mp4", big)
    menv.run()
    (menv.src / "b").mkdir()
    os.rename(menv.src / "a" / "video.mp4", menv.src / "b" / "video.mp4")
    menv.run()
    total, versions = retention.measure(DestLayout(menv.disks[0]))
    assert versions < retention.LINK_CHECK_MIN  # il vecchio nome in removed/ condivide il dato con current/
    assert total < 2 * len(big)


def _make(disk: Path, area: str, ts: datetime, size: int) -> Path:
    v = disk / "backup-sys" / "job" / area / ts.strftime(TS_FORMAT) / "C" / "f.bin"
    v.parent.mkdir(parents=True)
    v.write_bytes(b"x" * size)
    (disk / "backup-sys" / "job" / "current").mkdir(parents=True, exist_ok=True)
    return v.parent.parent


def test_retention_keeps_removed_for_90_days(tmp_path: Path) -> None:
    now = datetime(2026, 12, 9)
    old_version = _make(tmp_path, "versions", now - timedelta(days=60), 3000)
    young_removed = _make(tmp_path, "removed", now - timedelta(days=60), 3000)
    old_removed = _make(tmp_path, "removed", now - timedelta(days=120), 3000)

    def usage(_p: Path) -> tuple[int, int, int]:
        used = retention.tree_size(tmp_path)
        return 10_000, used, 10**9

    rep = retention.enforce(
        DestLayout(tmp_path),
        RetentionPolicy(max_versions_percent=1, min_age_days=30, removed_min_age_days=90),
        now=now,
        usage=usage,
    )
    assert not old_version.exists() and not old_removed.exists()
    assert young_removed.exists()  # 60 giorni < 90: protetto
    assert not rep.within_limits


def test_catalog_migration_adds_removed_column(tmp_path: Path) -> None:
    import sqlite3

    from backupsys.catalog.db import Catalog

    path = tmp_path / "v.sqlite"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE run_dests (run_id INTEGER NOT NULL, dest_id TEXT NOT NULL, dest_name TEXT NOT NULL, "
        "status TEXT NOT NULL, copied INTEGER DEFAULT 0, versioned INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, "
        "linked INTEGER DEFAULT 0, bytes INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, "
        "pruned_versions INTEGER DEFAULT 0, pruned_bytes INTEGER DEFAULT 0, message TEXT DEFAULT '', "
        "PRIMARY KEY (run_id, dest_id))"
    )
    con.commit()
    con.close()
    cat = Catalog(path)
    cat.record_dest(1, "d", "Disco", status="ok", removed=5)
    assert cat.run_dests(1)[0]["removed"] == 5


def test_long_path_prefix_does_not_break_move_detection(menv: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regressione Windows: os.walk(long_path(...)) restituisce percorsi con \\\\?\\ e gli spostamenti
    venivano contati come cancellazioni (pausa ingiustificata). Qui il prefisso si simula."""
    import backupsys.core.mirror as mirror

    real_walk = os.walk

    def prefixed_walk(top, *a, **k):  # type: ignore[no-untyped-def]
        for root, dirs, files in real_walk(top, *a, **k):
            # su Windows il prefisso c'è già: lo si aggiunge solo dove manca (Linux)
            yield (root if root.startswith("\\\\?\\") else "\\\\?\\" + root), dirs, files

    monkeypatch.setattr(mirror.os, "walk", prefixed_walk)
    monkeypatch.setattr(mirror, "display_path", lambda p: p[4:] if p.startswith("\\\\?\\") else p)
    menv.job.guard_min_files = 10
    for i in range(20):
        menv.write(f"vecchia/f{i:02d}.txt", f"dato {i}")
    menv.run()
    os.rename(menv.src / "vecchia", menv.src / "nuova")
    r = menv.run()
    assert r.status == db.OK and r.dests[0].removed == 20
