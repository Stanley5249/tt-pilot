"""What a reader can recover from local history."""

import io
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import duckdb
import pytest
from conftest import Process, collect

from tt_pilot import cli
from tt_pilot.evidence import open_recording
from tt_pilot.history import Connection, open_history
from tt_pilot.recording import state


def test_history_keeps_input_and_failure_without_recording_itself(
    process: Process, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    process.open_chip()
    flight = collect(process)
    monkeypatch.setenv("CODEX_THREAD_ID", "example")
    raw = "  select i from range(100) t(i)\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    assert cli.main(["query", "latest", "-", "--rows", "1"]) == 0
    assert cli.main(["query", "latest", "health"]) == 0
    assert cli.main(["query", "latest", "missing_view"]) == 2
    capsys.readouterr()
    assert cli.main(["query", "history", "show tables"]) == 0
    assert "comparisons" in capsys.readouterr().out
    for _ in range(2):
        assert (
            cli.main(
                [
                    "query",
                    "history",
                    "select count(*) n from history where kind='command'",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out) == [{"n": 3}]
    with open_history() as db:
        assert db.execute(
            "select distinct source, agent from history where kind='command'"
        ).fetchall() == [("CLI", "Codex")]
        assert db.execute(
            "select request, flight, row_count, result(id)->99 from history where sql = ?",
            [raw.strip()],
        ).fetchall() == [(raw, str(flight.path), 100, "[99]")]
        assert db.execute(
            "select request, error is null from history where sql in ('FROM health','FROM missing_view') order by id"
        ).fetchall() == [("health", True), ("missing_view", False)]


def test_partial_fetch_and_parameters(process: Process):
    process.open_chip()
    collect(process)
    with open_recording() as db, db.cursor() as cursor:
        sql = "select $n::integer as number, random() as sample from range(2)"
        first = cursor.execute(sql, {"n": 3}).fetchone()
        assert first
        cursor.complete()
        relation = cursor.sql("select 42")
        assert relation is not None
        assert relation.fetchall() == [(42,)]
        with pytest.raises(duckdb.Error):
            db.execute("select error(?)", ["bad"])
    with open_history() as log:
        [(saved, params, columns, count)] = log.execute(
            "select result(id), parameters, result_columns, row_count from history where sql=?",
            [sql],
        ).fetchall()
        assert json.loads(saved)[0] == list(first)
        assert count == 1
        assert json.loads(columns) == [["number", "INTEGER"], ["sample", "DOUBLE"]]
        assert (
            log.execute("select error from history where error is not null")
            .fetchall()[0][0]
            .endswith("bad")
        )
    with open_recording() as db:
        assert db.execute(sql, json.loads(params)).fetchall()[0][0] == first[0]


def _read(file: Path) -> None:
    with Connection(duckdb.connect(config={"threads": 1})) as db:
        db.execute("from read_parquet(?)", [str(file)]).fetchall()


def test_concurrent_external_reads(tmp_path: Path):
    file = tmp_path / "source.parquet"
    with duckdb.connect() as db:
        db.execute("copy (from range(10000)) to ? (format parquet)", [str(file)])
    with ProcessPoolExecutor(
        max_workers=3, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        list(pool.map(_read, [file] * 6, timeout=30))
    with open_history() as log:
        assert log.execute(
            "select count(distinct command_id),sum(row_count),min(json_array_length(result(id))) from history"
        ).fetchall() == [(6, 60000, 10000)]
    assert (state() / "history/history.sqlite").stat().st_size < 60000 * 8


def test_history_failure_does_not_hide_the_query(caplog: pytest.LogCaptureFixture):
    state().mkdir(parents=True, exist_ok=True)
    (state() / "history").touch()
    with Connection(duckdb.connect()) as db:
        assert db.execute("select 42").fetchall() == [(42,)]
        with pytest.raises(duckdb.Error, match="missing"):
            db.execute("from missing")
    assert "Could not save" in caplog.text


def test_batch_and_relation_keep_the_returned_rows():
    with Connection(duckdb.connect()) as db:
        db.execute("create table t as select 1 as i")
        assert db.table("t").fetchall() == [(1,)]
        assert db.executemany("select ?", [[1], [2]]).fetchone() == (2,)
        assert db.fetchall() == []
    with open_history() as log:
        assert log.execute(
            "select result(id) from history where row_count is not null order by id"
        ).fetchall() == [
            ("[[1]]",),
            ("[[2]]",),
        ]


def test_sql_and_view_shorthand():
    with duckdb.connect() as db:
        db.execute("create view numbers as select 1 as n")
        assert cli.fetch(db, "numbers where n=1") == [{"n": 1}]
        assert cli.fetch(db, "values (1)") == [{"col0": 1}]
        assert cli.fetch(db, "explain select 1")[0]["explain_key"] == "physical_plan"


def test_lazy_filter_and_duplicate_names():
    with Connection(duckdb.connect()) as db:
        query = "select * from range(10000) t(i)"
        relation = db.sql(query)
        assert relation is not None
        assert relation.filter("i<2").fetchall() == [(0,), (1,)]
        db.execute("select 1 as x, 2 as x")
        assert [item[0] for item in db.description] == ["x", "x"]
        assert db.fetchall() == [(1, 2)]
        assert cli.fetch(db, "select 1 as x, 2 as x") == [{"x": 1, "x_1": 2}]
        with pytest.raises(duckdb.Error, match="missing"):
            relation.filter("missing")

    with open_history() as log:
        assert log.execute(
            "select method,query_ok from history where error is not null"
        ).fetchall() == [("filter", False)]
        assert log.execute(
            "select result(id) from history where sql ilike '%range%' and row_count is not null"
        ).fetchall() == [("[[0],[1]]",)]


def test_fetched_rows_accumulate_once():
    with Connection(duckdb.connect()) as db:
        db.execute("select * from range(5)")
        assert db.fetchone() == (0,)
        assert db.fetchmany(2) == [(1,), (2,)]
        with open_history() as log:
            assert log.execute(
                "select row_count,fully_read,result(id) from history"
            ).fetchone() == (3, False, "[[0],[1],[2]]")
        assert db.fetchall() == [(3,), (4,)]
        assert db.fetchall() == []
    with open_history() as log:
        assert log.execute("select row_count,fully_read,result(id) from history").fetchall() == [
            (5, True, "[[0],[1],[2],[3],[4]]")
        ]
