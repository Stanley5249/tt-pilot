"""Comparisons of edited sources, with a stand-in for the warm worker."""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tt_pilot import cli, compare, warm
from tt_pilot.collect import Collector
from tt_pilot.compare import Variant, grid, make, snapshot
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
    [variant] = grid("p/m.hpp:depth = 3=>depth = {}", ["5"])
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
def bench(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """A benchmark whose step takes as many ms as ``depth``. Return the runs in their order."""
    ran: list[tuple[str, int]] = []

    def run(
        _collector: Collector,
        _argv: object,
        limit: float,
        env: dict[str, str],
        files: tuple[int, ...],
    ) -> warm.Ran:
        assert limit > 0
        text = (Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "p/m.hpp").read_text()
        ran.append((env["TT_PILOT_VARIANT"], int(env["TT_PILOT_ROUND"])))
        os.write(files[1], b"noise\nkernel.cpp:3: error: no such depth\nmore\n")
        report = Path(env["TT_PILOT_REPORT"])
        depth = text.split("depth = ")[1].split(";")[0]
        if not depth.isdecimal():
            report.write_text(depth) if depth != "bad" else None
            return warm.Ran(int(depth == "bad"))
        steps = 49 if "wide = 9" in text else 50
        case = {"name": "x", "ms": [float(depth)] * steps, "output": ["wide = 3" in text, 1.0]}
        report.write_text(json.dumps(case) + "\n")
        return warm.Ran(0, mesh_reused=True, weights_loaded=0)

    monkeypatch.setattr(warm, "run", run)
    monkeypatch.chdir(checkout)
    return ran


def go(*argv: str) -> int:
    return cli.main(["compare", *argv, "--", "bench.py"])


def table(query: str) -> list[Any]:
    return ask(Flight.find(), query, keep=False)["rows"]


def test_a_comparison_reports_every_variant(
    bench: list[tuple[str, int]], capsys: pytest.CaptureFixture[str]
):
    edits = ["--grid", "m.hpp:depth = 3=>depth = {}", "4", "2", "bad"]
    edits += ["--edit", "other", "m.hpp:wide = 3=>wide = 4", "--edit", "same"]
    edits += ["--edit", "short", "m.hpp:wide = 3=>wide = 9"]
    assert go("--rounds", "2", *edits) == 1  # a variant failed
    changes = table(
        "SELECT variant, base_ms, change_ms, median_change_ms, runs, output FROM changes"
    )
    assert changes == [
        ("other", 3, 0, 0, 2, "different"),
        ("same", 3, 0, 0, 2, "same"),
        ("depth = 4", 3, 1, 1, 2, "same"),
        ("depth = 2", 3, -1, -1, 2, "same"),
    ]
    failed = dict(table("SELECT variant, error FROM trials WHERE error <> ''"))
    assert failed["depth = bad"] == "exit code 1: kernel.cpp:3: error: no such depth"
    assert "reported the steps {'x': 49}" in failed["short"]
    # The base runs once to warm up and around every round, and the second round goes the other way.
    order = [name for name, _ in bench]
    assert order[:2] == ["base", "base"]
    assert order[2:9] == ["other", "same", "short", "depth = 4", "depth = 2", "depth = bad", "base"]
    assert order[9:] == ["depth = 2", "depth = 4", "same", "other", "base"]
    # Every sample stays, and so do the edits and the output of a run. The copies of the sources go.
    assert table("SELECT count(*), min(ms) FROM steps WHERE variant = 'depth = 4'") == [(100, 4)]
    assert "+depth = 4;" in table("SELECT diff FROM variants WHERE variant = 'depth = 4'")[0][0]
    flight = Flight.find()
    assert not (flight.path / "sources").exists()
    assert "depth = 4 x +1.000 ms (+33.3%) same" in flight.result
    capsys.readouterr()
    assert cli.main(["logs", "latest", "--trial", "3"]) == 0
    assert "no such depth" in capsys.readouterr().out


@pytest.mark.usefixtures("bench")
def test_the_checkout_can_change_while_a_comparison_waits(checkout: Path):
    flight = Flight.create(["compare"])
    compare.prepare(flight, checkout, grid("m.hpp:depth = 3=>depth = {}", ["4"]))
    (checkout / "src/p/m.hpp").write_text("depth = 6;\n")
    flight.start()
    with Collector(flight) as collector:
        assert compare.go(collector, ["bench.py"], 1, None)
    flight.finish(0)
    assert table("SELECT base_ms, change_ms FROM changes") == [(3, 1)]
    assert "-depth = 3;" in table("SELECT diff FROM variants WHERE variant <> 'base'")[0][0]


@pytest.mark.parametrize(
    "options",
    [
        ["--edit", "x", "m.hpp:absent=>new"],
        ["--grid", "m.hpp:3=>{}"],
        ["--grid", "m.hpp:depth = 3=>depth = 4", "1"],
        ["--edit", "a", "--edit", "a"],
        ["--edit", "base"],
        ["--edit", ""],
    ],
)
def test_bad_comparison_setup_leaves_no_flight(bench: list[tuple[str, int]], options: list[str]):
    assert go(*options) == 2
    assert not Flight.folders()  # so it did not wait for the card first
    assert not bench


@pytest.mark.parametrize(
    ("base", "variant", "output", "error"),
    [
        (None, [1], "unchecked", None),
        ([1], None, "unchecked", None),
        ([1.0, 2.0], [1.0, 2.0], "same", None),
        ([1.0, 2.0], [1.0, 2.5], "different", 0.2),
        ([1.0, 2.0], [1.0], "different", None),
        ([1.0, 2.0], [1.0, "two"], "different", None),
        ({"loss": 1.0, "ok": True}, {"loss": 0.5, "ok": True}, "different", 0.5),
        ({"ok": True}, {"ok": False}, "different", None),
        ("a\u2028b", "a\u2028b", "same", None),
    ],
)
def test_outputs_are_compared(base: object, variant: object, output: str, error: float | None):
    flight = Flight.create(["compare"])
    names = ("base", "v")
    lines = [{"variant": name, "diff": ""} for name in names]
    (flight.tables / "variants.jsonl").write_text("\n".join(map(json.dumps, lines)))
    runs = [{"trial": i, "variant": n, "round": 1, "warmup": False, "error": ""} for i, n in enumerate(names)]  # fmt: skip
    (flight.tables / "trials.jsonl").write_text("\n".join(map(json.dumps, runs)))
    for number, value in enumerate((base, variant)):
        file = Path(compare.report(flight, number)["TT_PILOT_REPORT"])
        case = {"ms": [1.0]} | ({} if value is None else {"output": value})
        file.write_text(json.dumps(case, ensure_ascii=False) + "\n")
    flight.finish(0)
    assert table("SELECT output, output_error FROM changes") == [(output, error)]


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


def test_a_failed_base_ends_the_comparison(bench: list[tuple[str, int]], checkout: Path):
    (checkout / "src/p/m.hpp").write_text("depth = bad;\n")
    assert go("--edit", "x") == 1
    assert bench == [("base", 0)]
    assert Flight.find().state == "failed"
