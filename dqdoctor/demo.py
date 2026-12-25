from __future__ import annotations

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from dqdoctor.datasources import Connection as _Connection

_DATA_DIR = Path(__file__).resolve().parent / "data"
SEED_SQL_PATH = _DATA_DIR / "seed.sql"
DIRTY_SEED_PATH = _DATA_DIR / "dirty_seed.sql"


def create_demo_db(db_path: str | Path | None = None) -> Path:
    return _build(Path(db_path or "demo.duckdb"), SEED_SQL_PATH)


def create_dirty_db(db_path: str | Path | None = None) -> Path:
    return _build(Path(db_path or "dirty.duckdb"), DIRTY_SEED_PATH)


def _build(db_path: Path, seed_path: Path) -> Path:
    """Fully build the new database before touching the existing one."""
    seed = seed_path.read_text(encoding="utf-8")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=db_path.parent) as temp:
        staged = Path(temp) / "demo.duckdb"
        with duckdb.connect(str(staged)) as con:
            con.execute(seed)
            con.execute("CHECKPOINT")
        if db_path.exists():
            backup = Path(temp) / "previous.bak"
            shutil.copy2(db_path, backup)
            backup.replace(db_path.with_name(db_path.name + ".bak"))
        staged.replace(db_path)
    return db_path


def list_tables(db_path: str | Path) -> list[str]:
    from dqdoctor.queries import list_tables as _list

    ds_path = Path(db_path)
    if not ds_path.exists():
        raise FileNotFoundError(f"DuckDB database not found: {ds_path}")
    con = _Connection(
        __import__("duckdb").connect(str(ds_path), read_only=True), "duckdb"
    )
    try:
        return _list(con)
    finally:
        con.close()
