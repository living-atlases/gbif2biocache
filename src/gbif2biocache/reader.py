"""Reading a GBIF Parquet export (format 1.2.0, flat columns) with DuckDB.

An export of one dataset is a folder with `occurrence/` and `verbatim/`, each with Parquet
files, joined by `gbifID`. Records are streamed in batches; a file is never read whole into
memory.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import duckdb

DEFAULT_BATCH = 2000


class NotAnExport(ValueError):
    pass


def tables(export_dir: str | Path) -> tuple[str, str | None]:
    """The Parquet globs of `occurrence` and `verbatim` in an export folder."""
    root = Path(export_dir)
    occurrence = root / "occurrence"
    if not any(occurrence.glob("*.parquet")):
        raise NotAnExport(
            f"{root} has no occurrence/*.parquet: it is not a GBIF export in the 1.2.0 layout"
        )
    verbatim = root / "verbatim"
    has_verbatim = any(verbatim.glob("*.parquet"))
    return str(occurrence / "*.parquet"), str(verbatim / "*.parquet") if has_verbatim else None


def columns(parquet_glob: str) -> list[tuple[str, str]]:
    """Name and DuckDB type of each column."""
    con = duckdb.connect()
    try:
        rows = con.execute(
            "describe select * from read_parquet(?, union_by_name = true)", [parquet_glob]
        ).fetchall()
    finally:
        con.close()
    return [(row[0], row[1]) for row in rows]


def read_records(
    occurrence_glob: str,
    verbatim_glob: str | None = None,
    batch: int = DEFAULT_BATCH,
    limit: int | None = None,
) -> Iterator[tuple[dict, dict | None]]:
    """Each record as (occurrence row, verbatim row or None), both as dicts by column name."""
    names = {name for name, _ in columns(occurrence_glob)}
    if "gbifID" not in names:
        raise NotAnExport(
            f"{occurrence_glob} has no gbifID column: only the flat 1.2.0 format is supported"
        )
    con = duckdb.connect()
    try:
        params: list = [occurrence_glob]
        if verbatim_glob:
            sql = (
                "select o, v from read_parquet(?, union_by_name = true) o "
                "left join read_parquet(?, union_by_name = true) v on o.gbifID = v.gbifID"
            )
            params.append(verbatim_glob)
        else:
            sql = "select o, null from read_parquet(?, union_by_name = true) o"
        # A fixed order: the same export always gives the same documents in the same order,
        # so a limit or a sample means the same records on every run.
        sql += " order by o.gbifID"
        if limit is not None:
            sql += f" limit {int(limit)}"
        cursor = con.execute(sql, params)
        while True:
            rows = cursor.fetchmany(batch)
            if not rows:
                break
            for occ, verb in rows:
                yield occ, verb
    finally:
        con.close()
