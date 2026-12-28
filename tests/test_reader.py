import pytest
from conftest import write_table

from gbif2biocache import reader


def test_tables_of_an_export(export_dir):
    occurrence, verbatim = reader.tables(export_dir)
    assert occurrence.endswith("occurrence/*.parquet")
    assert verbatim.endswith("verbatim/*.parquet")


def test_folder_that_is_not_an_export(tmp_path):
    with pytest.raises(reader.NotAnExport, match="no occurrence"):
        reader.tables(tmp_path)


def test_export_without_verbatim(tmp_path):
    write_table(tmp_path / "occurrence" / "p.parquet", "occurrence", [{"gbifID": 1}])
    occurrence, verbatim = reader.tables(tmp_path)
    assert verbatim is None
    records = list(reader.read_records(occurrence, verbatim))
    assert records[0][0]["gbifID"] == 1 and records[0][1] is None


def test_records_are_joined_by_gbif_id(export_dir):
    occurrence, verbatim = reader.tables(export_dir)
    records = {occ["gbifID"]: (occ, verb) for occ, verb in reader.read_records(occurrence, verbatim)}
    assert sorted(records) == [1001, 1002, 1003, 1004]
    occ, verb = records[1001]
    assert occ["recordedBy"] == ["NORDA"] and verb["recordedBy"] == "NORDA"
    assert occ["decimalLatitude"] == 40.4168
    # No verbatim row: the columns come back empty, not a missing record.
    assert records[1004][1] is None or records[1004][1]["gbifID"] is None


def test_batches_and_limit(export_dir):
    occurrence, verbatim = reader.tables(export_dir)
    assert len(list(reader.read_records(occurrence, verbatim, batch=1))) == 4
    assert len(list(reader.read_records(occurrence, verbatim, limit=2))) == 2


def test_columns(export_dir):
    occurrence, _ = reader.tables(export_dir)
    columns = dict(reader.columns(occurrence))
    assert columns["gbifID"] == "BIGINT"
    assert columns["recordedBy"] == "VARCHAR[]"


def test_nested_format_is_refused(tmp_path):
    import duckdb

    path = tmp_path / "occurrence" / "old.parquet"
    path.parent.mkdir()
    duckdb.connect().execute(f"copy (select 'x' as id, {{'year': 2000}} as temporal) to '{path}' (format parquet)")
    with pytest.raises(reader.NotAnExport, match="flat 1.2.0"):
        list(reader.read_records(str(path)))


def test_records_always_come_in_gbif_id_order(tmp_path):
    rows = [{"gbifID": n} for n in (5, 3, 9, 1, 7)]
    write_table(tmp_path / "occurrence" / "p.parquet", "occurrence", rows)
    write_table(tmp_path / "verbatim" / "p.parquet", "verbatim", [{"gbifID": n} for n in (9, 1, 5)])
    occurrence, verbatim = reader.tables(tmp_path)
    assert [occ["gbifID"] for occ, _ in reader.read_records(occurrence, verbatim)] == [1, 3, 5, 7, 9]
    assert [occ["gbifID"] for occ, _ in reader.read_records(occurrence, verbatim, limit=2)] == [1, 3]
