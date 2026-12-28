"""Comparisons of edited sources, with a stand-in for the warm worker."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import Op, collect, empty_process, workload

from tt_pilot import card, cli, compare, warm
from tt_pilot.collect import Collector
from tt_pilot.compare import Variant, make, named, snapshot
from tt_pilot.database import ask
from tt_pilot.flight import Flight


def tree(root: Path, **files: str) -> Path:
    for name, text in files.items():
        file = root / name.replace("__", "/").replace("_hpp", ".hpp")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    return root


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return tree(tmp_path / "base", src__p__m_hpp="depth = 3;\nwide = 3;\n")


# -- variants --------------------------------------------------------------------------------------


def test_edits_change_the_copy_alone(checkout: Path, tmp_path: Path):
    [variant] = named([["p/m.hpp:depth = 3=>depth = 5"]])
    diff = make(variant, checkout, tmp_path / "copy")
    assert variant.name == "depth = 5"
    assert (tmp_path / "copy/src/p/m.hpp").read_text() == "depth = 5;\nwide = 3;\n"
    assert (checkout / "src/p/m.hpp").read_text().startswith("depth = 3")
    assert "+depth = 5;" in diff


def test_the_difference_leaves_out_what_the_copy_leaves_out(checkout: Path, tmp_path: Path):
    tree(checkout, src__tt_pilot__cli_hpp="old;\n")
    for cache in (checkout / "src/p/__pycache__", checkout / "src/__pycache__"):
        cache.mkdir()
        (cache / "m.cpython-312.pyc").write_bytes(b"\0\1")
    base = snapshot(checkout, tmp_path / "snapshot")
    assert not (base / "src/tt_pilot").exists()
    assert not list(base.rglob("*.pyc"))
    assert make(Variant("repeat"), base, tmp_path / "same") == ""

    other = tree(tmp_path / "other", src__p__new_hpp="__pycache__\n")
    diff = make(Variant("other", (str(other),)), base, tmp_path / "copy")
    assert [x for x in diff.splitlines() if x.startswith("diff ")] == [
        "diff --git src/p/m.hpp src/p/m.hpp",
        "diff --git src/p/new.hpp src/p/new.hpp",
    ]
    assert "deleted file mode" in diff
    assert "-depth = 3;" in diff
    assert "+__pycache__" in diff


def test_a_patch_file_is_an_edit(checkout: Path, tmp_path: Path):
    patch = tmp_path / "x.patch"
    patch.write_text(
        "--- a/src/p/m.hpp\n+++ b/src/p/m.hpp\n@@ -1,2 +1,2 @@\n depth = 3;\n-wide = 3;\n+wide = 4;\n"
    )
    make(Variant("x", (str(patch),)), checkout, tmp_path / "copy")
    assert "wide = 4" in (tmp_path / "copy/src/p/m.hpp").read_text()


def test_checkout_then_inline_edit(checkout: Path, tmp_path: Path):
    other = tree(tmp_path / "other", src__p__m_hpp="depth = 5;\n")
    replacement = "1 + " * 100 + "2"
    edit = f"m.hpp:5=>{replacement}"
    diff = make(Variant("long", (str(other), edit)), checkout, tmp_path / "copy")
    assert f"+depth = {replacement};" in diff
    with pytest.raises(LookupError, match="checkout"):
        make(Variant("lost", ("m.hpp:wide=>narrow", str(other))), checkout, tmp_path / "lost")


@pytest.mark.parametrize(
    "edit", ["m.hpp:3=>4", "m.hpp:absent=>4", "none.hpp:depth=>x", "m.hpp", "m.hpp:=>4"]
)
def test_an_edit_that_does_not_fit_is_an_error(edit: str, checkout: Path, tmp_path: Path):
    with pytest.raises(LookupError):
        make(Variant("x", (edit,)), checkout, tmp_path / "copy")


# -- comparisons -----------------------------------------------------------------------------------


@pytest.fixture
def bench(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A benchmark whose step takes as many ms as ``depth``."""

    def run(
        collector: Collector,
        _argv: object,
        limit: float,
        env: dict[str, str],
        files: tuple[int, ...],
    ) -> warm.Ran:
        assert limit > 0
        assert os.environ["TT_PILOT_FLIGHT"] == str(collector.flight.path)
        text = (Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "p/m.hpp").read_text()
        os.write(files[1], b"noise\nkernel.cpp:3: error: no such depth\nmore\n")
        depth = text.split("depth = ")[1].split(";")[0]
        if not depth.isdecimal():
            return warm.Ran(1)
        steps = 49 if "wide = 9" in text else 50
        case = {"name": "x", "ms": [float(depth)] * steps, "output": ["wide = 3" in text, 1.0]}
        Path(env["TT_PILOT_REPORT"]).write_text(json.dumps(case) + "\n")
        return warm.Ran(0, mesh_reused=True, weights_loaded=0)

    monkeypatch.setattr(warm, "run", run)
    monkeypatch.setattr(warm, "fits", lambda: True)
    monkeypatch.chdir(checkout)
    return checkout


def go(*argv: str) -> int:
    return cli.main(["compare", *argv, "--", "bench.py"])


def edits(*texts: str) -> list[str]:
    return [word for text in texts for word in ("--edit", f"m.hpp:{text}")]


@pytest.mark.usefixtures("bench")
def test_a_comparison_reports_every_variant(capsys: pytest.CaptureFixture[str]):
    changes = edits(
        "depth = 3=>depth = 4", "depth = 3=>depth = bad", "wide = 3=>wide = 4", "wide = 3=>wide = 9"
    )
    assert go("--rounds", "2", "--json", *changes) == 1  # a variant failed
    found = {row["variant"]: row for row in json.loads(capsys.readouterr().out)}
    slower, other = found["depth = 4"], found["wide = 4"]
    assert [slower[k] for k in ("kind", "name", "base_us", "change_us", "spread_us", "output")] == ["report", "x", 3000, 1000, 0, "same"]  # fmt: skip
    assert (other["change_us"], other["output"]) == (0, "different")
    # Every run is a flight with its own output and measurements. The copies of the sources go.
    flight = Flight.find()
    runs = [f for f in reversed(Flight.all()) if f.parent == flight.number]
    # The base runs once to warm up and around every round, and the second round goes the other way.
    assert [f.variant for f in runs] == [
        "base", "base", "depth = 4", "depth = bad", "wide = 4", "wide = 9", "base", "wide = 4", "depth = 4", "base",
    ]  # fmt: skip
    results = {f.variant: (f.state, f.result) for f in runs}
    assert results["depth = bad"] == ("failed", "exit code 1: kernel.cpp:3: error: no such depth")
    assert "reported the steps {'x': 49}" in results["wide = 9"][1]
    assert "noise" in runs[0].output.read_text()
    [diff] = ask([flight], "SELECT diff FROM variants WHERE variant = 'depth = 4'")["rows"]
    assert "+depth = 4;" in diff[0]
    assert not (flight.path / "sources").exists()
    assert "depth = 4 x: +1.000 ms (+33.3%), spread 0.000 ms, output same" in flight.result
    assert cli.main(["ls"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2  # the runs do not hide other flights
    assert cli.main(["ls", "--parent", "1"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 11


def test_the_checkout_can_change_while_a_comparison_waits(bench: Path):
    flight = Flight.create(["compare"])
    compare.prepare(flight, bench, named([["m.hpp:depth = 3=>depth = 4"]]))
    (bench / "src/p/m.hpp").write_text("depth = 6;\n")
    with card.turn(flight):
        assert compare.go(flight, ["bench.py"], 1, None)
        flight.exit_code = 0
    assert [f.result for f in compare.trials(flight)["depth = 4"]] == ["x 4.000 ms"]


@pytest.mark.usefixtures("bench")
@pytest.mark.parametrize("options", [edits("absent=>new"), edits("3=>4"), []])
def test_bad_comparison_setup_leaves_no_flight(options: list[str]):
    assert go(*options) == 2
    assert not Flight.folders()  # so it did not wait for the card first


def test_variants_have_names_of_their_own():
    groups = [
        ["a:x=>base"],
        ["b:x=>4"],
        ["c:x=>4", "d:y=>5"],
        ["e:x=>4"],
        ["fast.patch"],
        ["f:x=>"],
    ]
    assert [v.name for v in named(groups)] == ["base (2)", "4", "4, 5", "4 (2)", "fast", "f:x=>"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "empty"),
        ("{}", "line 1"),
        ('{"ms":[]}', "line 1"),
        ('{"ms":[1]}\n{"ms":[true]}', "line 2"),
        ('{"ms":[-1]}', "line 1"),
        ('{"ms":[1]}\n{"ms":[2]}', "two cases ''"),
    ],
)
def test_a_bad_report_explains_the_failure(tmp_path: Path, text: str, message: str):
    file = tmp_path / "report.jsonl"
    with pytest.raises(LookupError, match="TT_PILOT_REPORT"):
        compare.steps_of(file)
    file.write_text(text)
    with pytest.raises(LookupError, match=message):
        compare.steps_of(file)


def test_a_failed_base_ends_the_comparison(bench: Path):
    (bench / "src/p/m.hpp").write_text("depth = bad;\n")
    assert go(*edits("bad=>4")) == 2
    assert [(f.number, f.state) for f in Flight.all()] == [(2, "failed"), (1, "failed")]


@pytest.mark.parametrize(
    ("base", "new", "output"),
    [
        (None, [1], None),
        ([1.0, 2.0], [1.0, 2.0], "same"),
        ([1.0], [1.0, 2.0], "different"),
        ("a\u2028b", "a\u2028b", "same"),
    ],
)
def test_outputs_are_compared(base: object, new: object, output: str | None):
    flights = []
    for value in (base, new):
        flight = Flight.create(["bench"])
        case = {"ms": [1.0]} | ({} if value is None else {"output": value})
        (flight.tables / "report.jsonl").write_text(json.dumps(case, ensure_ascii=False) + "\n")
        flight.finish(0)
        flights.append(flight)
    found = compare.compare({"base": flights[:1], "new": flights[1:]})
    assert [dict(zip(found["columns"], row, strict=True))["output"] for row in found["rows"]] == [
        output
    ]


def test_an_unread_op_is_not_a_removed_one(tmp_path: Path):
    """Two equal flights show the spread, one lacks an op, and one lost the records of that op."""
    found = []
    for name, cycles, kept in (
        ("a", 500, 2),
        ("b", 600, 2),
        ("removed", 500, 1),
        ("unread", 500, 1),
    ):
        process = empty_process(tmp_path / name)
        ops = [Op(1, 10_000, cycles), Op(2, 20_000, 500)]
        workload(process, ops[:kept])
        composed, lost = (12, 10) if name == "unread" else (2 * kept, 0)
        process.row(
            "telemetry", time_ns=10**9, composed=composed, read=composed - lost, overwritten=lost
        )
        found.append(collect(process))

    def changes(new: Flight) -> dict[str, Any]:
        answer = compare.compare({"base": found[:2], "new": [new]})
        return {row[2]: (row[5], row[7]) for row in answer["rows"]}

    assert changes(found[2])["Op1"] == pytest.approx((-0.05, 0.1))
    assert changes(found[2])["Op2"][0] == pytest.approx(-(0.5 + (9.5 + 9.4) / 2))
    assert changes(found[3])["Op2"][0] is None
