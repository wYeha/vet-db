"""Remove only the retired preparations catalog from a local SQLite index.

Usage: python ingest/remove_pharma.py --db data/index.db --backup data/index.before-pharma.db
The backup path is mandatory and must not exist. No S3 access is performed.
All other tables (including their rowids), indexes, views and triggers are
fingerprinted and checked inside the deletion transaction. No VACUUM is run.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3


CATALOG_TABLES = ("preparations_fts", "preparations")
CATALOG_SHADOWS = {
    f"preparations_fts_{suffix}"
    for suffix in ("data", "idx", "content", "docsize", "config")
}


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _encode(value):
    if isinstance(value, bytes):
        return {"blob": value.hex()}
    return value


def fingerprint(db, *, include_catalog=False):
    """Stable logical SHA-256 per table plus its associated schema objects.

    This covers tables of any name, so ontology/vector metadata and FTS shadow
    tables are checked even when an index has optional extensions installed.
    """
    ignored = set() if include_catalog else set(CATALOG_TABLES) | CATALOG_SHADOWS
    objects = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()
    schema = [tuple(row) for row in objects if row[2] not in ignored]
    tables = {}
    for kind, name, _, _ in schema:
        if kind != "table":
            continue
        # Preserve implicit rowids too: page/source IDs must never be reassigned.
        try:
            rows = db.execute(f"SELECT rowid, * FROM {_quote(name)}")
        except sqlite3.OperationalError:
            rows = db.execute(f"SELECT * FROM {_quote(name)}")
        hashes = []
        for row in rows:
            encoded = json.dumps(
                [_encode(v) for v in row], ensure_ascii=True,
                separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")
            hashes.append(hashlib.sha256(encoded).digest())
        digest = hashlib.sha256()
        for row_hash in sorted(hashes):
            digest.update(row_hash)
        tables[name] = {"rows": len(hashes), "sha256": digest.hexdigest()}
    return {"schema": schema, "tables": tables}


def remove_pharma(db_path, backup_path):
    db_path = Path(db_path).resolve(strict=True)
    backup_path = Path(backup_path).resolve()
    if db_path == backup_path:
        raise ValueError("Backup must be a separate, new file")
    if not db_path.is_file():
        raise ValueError("--db must be an existing SQLite file")

    # Exclusive creation prevents overwriting an earlier backup or the source
    # through an existing symlink/hardlink. SQLite backup also includes WAL data.
    with backup_path.open("xb"):
        pass
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(backup_path)) as backup:
            source.backup(backup)
            if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Backup integrity check failed; nothing removed")
            backup_fingerprint = fingerprint(backup, include_catalog=True)

    db = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)
    try:
        db.execute("BEGIN IMMEDIATE")
        # Refuse to delete if another writer changed the index after the backup.
        if fingerprint(db, include_catalog=True) != backup_fingerprint:
            raise RuntimeError("Index changed after backup; nothing removed")
        before = fingerprint(db)
        removed = []
        for table in CATALOG_TABLES:
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
            ).fetchone():
                db.execute(f"DROP TABLE {_quote(table)}")
                removed.append(table)
        after = fingerprint(db)
        if after != before:
            raise RuntimeError("Non-catalog fingerprint changed; deletion rolled back")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("Index integrity check failed; deletion rolled back")
        db.commit()
        return {
            "db": str(db_path), "backup": str(backup_path), "removed": removed,
            "preserved": after["tables"],
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--backup", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = remove_pharma(args.db, args.backup)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Migration aborted: {exc}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
