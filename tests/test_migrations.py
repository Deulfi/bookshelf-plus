"""Schema migrations must keep existing data (SQLite batch mode recreates tables)."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from bookshelf import db as database
from bookshelf.db import MIGRATIONS_DIR, foreign_keys_off, make_engine, run_migrations


def _upgrade_to(engine, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    with foreign_keys_off(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def test_migrating_keeps_rows_that_reference_users(tmp_path: Path) -> None:
    # 0008 recreates ``users``; with foreign keys on, its DROP TABLE cascaded to every row
    # that references a user (books, progress, reading time, ...).
    engine = make_engine(f"sqlite:///{(tmp_path / 'bookshelf.db').as_posix()}")
    _upgrade_to(engine, "0007")
    with engine.begin() as db:
        db.execute(
            text(
                "INSERT INTO users (id, username, password_hash, is_admin, created_at) "
                "VALUES (1, 'ada', 'x', 1, '2026-11-01')"
            )
        )
        db.execute(
            text(
                "INSERT INTO books (user_id, title, format, original_filename, file_path, file_size, "
                "partial_md5, filename_md5, has_cover, device_sync_at, created_at, updated_at) "
                "VALUES (1, 'Emma', 'epub', 'e.epub', 'e.epub', 1, 'a', 'b', 0, '2026-11-02', "
                "'2026-11-01', '2026-11-01')"
            )
        )
        db.execute(
            text(
                "INSERT INTO reading_progress (user_id, document, progress, percentage, "
                "device, device_id, timestamp) VALUES (1, 'a', 'x', 0.5, 'Kobo', 'k', 1)"
            )
        )

    run_migrations(engine)

    with engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM books WHERE device_sync_at IS NOT NULL")) == 1
        assert db.scalar(text("SELECT count(*) FROM reading_progress")) == 1
        # Books got a new table in 0015: deleting a user still takes their books along.
        assert db.scalar(text("SELECT seq FROM sqlite_sequence WHERE name = 'books'")) == 1
        db.execute(text("DELETE FROM users"))
        assert db.scalar(text("SELECT count(*) FROM books")) == 0
        assert db.scalar(text("PRAGMA foreign_keys")) == 1  # back on for the app's connections
    backups = list((tmp_path / "backups").glob("bookshelf-0007-*.db"))
    assert len(backups) == 1


def test_books_that_could_not_be_measured_are_measured_again(tmp_path: Path) -> None:
    # 0 meant "can't be read"; a bad table of contents was enough for that up to 0015.
    engine = make_engine(f"sqlite:///{(tmp_path / 'bookshelf.db').as_posix()}")
    _upgrade_to(engine, "0015")
    with engine.begin() as db:
        db.execute(
            text(
                "INSERT INTO users (id, username, password_hash, is_admin, created_at) "
                "VALUES (1, 'ada', 'x', 1, '2026-11-01')"
            )
        )
        for number, spine_length in enumerate((0, 12, None)):
            db.execute(
                text(
                    "INSERT INTO books (user_id, title, format, original_filename, file_path, "
                    "file_size, partial_md5, filename_md5, has_cover, spine_length, created_at, "
                    "updated_at) VALUES (1, 'Emma', 'epub', 'e.epub', 'e.epub', 1, :md5, 'b', 0, "
                    ":spine_length, '2026-11-01', '2026-11-01')"
                ),
                {"md5": str(number), "spine_length": spine_length},
            )

    run_migrations(engine)

    with engine.connect() as db:
        books = db.execute(text("SELECT spine_length, updated_at FROM books ORDER BY id")).all()
    assert books == [(None, "2026-11-01"), (12, "2026-11-01"), (None, "2026-11-01")]


def test_migrating_works_when_backups_folder_is_unusable(tmp_path: Path) -> None:
    # e.g. backups/ created by root: the copy goes next to the database, startup goes on
    engine = make_engine(f"sqlite:///{(tmp_path / 'bookshelf.db').as_posix()}")
    _upgrade_to(engine, "0007")
    (tmp_path / "backups").write_text("not a folder")

    run_migrations(engine)

    with engine.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) != "0007"
    assert len(list(tmp_path.glob("bookshelf-0007-*.db"))) == 1


def test_a_migration_that_fails_halfway_is_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(f"sqlite:///{(tmp_path / 'bookshelf.db').as_posix()}")

    def user_columns() -> set[str]:
        with engine.connect() as db:
            return {row.name for row in db.execute(text("PRAGMA table_info(users)"))}

    run_migrations(engine)
    before = database._head_revision()

    migrations, disk_full = tmp_path / "migrations", tmp_path / "disk-full"
    shutil.copytree(MIGRATIONS_DIR, migrations)
    (migrations / "versions" / "9999_next.py").write_text(
        f"""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "9999"
down_revision = "{before}"


def upgrade():
    op.add_column("users", sa.Column("extra", sa.Integer()))
    if Path({str(disk_full)!r}).exists():
        raise OSError("No space left on device")
"""
    )
    monkeypatch.setattr(database, "MIGRATIONS_DIR", migrations)
    disk_full.touch()
    for _ in range(3):  # a container is started again and again
        with pytest.raises(OSError):
            run_migrations(engine)

    assert "extra" not in user_columns()
    (backup,) = (tmp_path / "backups").iterdir()  # one copy, not one per start
    with sqlite3.connect(backup) as copy:
        assert copy.execute("SELECT version_num FROM alembic_version").fetchone() == (before,)
    copy.close()

    disk_full.unlink()
    run_migrations(engine)
    assert "extra" in user_columns()
