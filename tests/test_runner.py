"""The warm runner, without a card. Tests of the interpreter need ttnn and torch, so they run in a workload's environment."""

import json
import math
import os
import random
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from tt_pilot import cli, client, deadline, decide, hang, kernels
from tt_pilot.compare import Case, Comparison
from tt_pilot.cores import leave_step_core, step_core
from tt_pilot.history import open_history
from tt_pilot.interpreter import Interpreter
from tt_pilot.recording import flights
from tt_pilot.variants import EditError, Variant, grid, make, snapshot

# -- kernels ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def tree(root: Path, **files: str) -> Path:
    for name, text in files.items():
        file = root / name.replace("__", "/").replace("_hpp", ".hpp").replace("_cpp", ".cpp")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    return root


def test_equal_kernels_of_two_trees_share_a_path(tmp_path: Path):
    files = {
        "ops__k_cpp": '#include "../common/a.hpp"\n#include <cstdint>\n',
        "common__a_hpp": '#  include "b.hpp"\n',
        "common__b_hpp": "int b;\n",
        "common__other_hpp": "int other;\n",
    }
    one = kernels.freeze(tree(tmp_path / "one", **files) / "ops/k.cpp")
    two = kernels.freeze(tree(tmp_path / "two", **files) / "ops/k.cpp")
    assert one == two
    assert (one.parent / "../common/b.hpp").read_text() == "int b;\n"
    assert not (one.parent / "../common/other.hpp").exists()


def test_an_edit_of_an_indirect_header_gives_a_new_path(tmp_path: Path):
    root = tree(tmp_path, k_cpp='#include "a.hpp"\n', a_hpp='#include "b.hpp"\n', b_hpp="1")
    before = kernels.freeze(root / "k.cpp")
    (root / "b.hpp").write_text("2")
    after = kernels.freeze(root / "k.cpp")
    assert before != after
    assert (
        before.with_name("b.hpp").read_text(),
        after.with_name("b.hpp").read_text(),
    ) == ("1", "2")


def test_a_header_that_a_macro_names_takes_all_neighbors(tmp_path: Path):
    root = tree(tmp_path, k_cpp="#include CONFIG\n", any_hpp="int x;\n")
    assert kernels.freeze(root / "k.cpp").with_name("any.hpp").exists()


# -- variants --------------------------------------------------------------------------


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return tree(tmp_path / "base", src__p__m_hpp="depth = 3;\nwide = 3;\n")


def test_edits_change_the_copy_alone(checkout: Path, tmp_path: Path):
    [variant] = grid("p/m.hpp:depth = 3=>depth = {}", ["5"])
    diff = make(variant, checkout, tmp_path / "copy")
    assert variant.name == "depth = 5"
    assert (tmp_path / "copy/src/p/m.hpp").read_text() == "depth = 5;\nwide = 3;\n"
    assert (checkout / "src/p/m.hpp").read_text().startswith("depth = 3")
    assert "+depth = 5;" in diff


def test_the_difference_leaves_out_what_the_copy_leaves_out(checkout: Path, tmp_path: Path):
    tree(checkout, src__tt_pilot__cli_hpp="old;\n")
    caches = [checkout / "src/p/__pycache__", checkout / "src/__pycache__"]
    for cache in caches:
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


def test_variants_and_diffs_share_the_original_base(checkout: Path):
    variants = [Variant("deeper", ("m.hpp:depth = 3=>depth = 4",))]
    comparison = Comparison(checkout, fake_run, decide.Least("off"), variants=variants)
    try:
        (checkout / "src/p/m.hpp").write_text("depth = 6;\n")
        comparison.go(1)
        [tried] = comparison.tried
        assert "-depth = 3;" in tried.diff
        assert comparison.changes(tried)["x"].ms == 1
    finally:
        comparison.close()


def test_a_patch_file_is_an_edit(checkout: Path, tmp_path: Path):
    patch = tmp_path / "x.patch"
    patch.write_text(
        "--- a/src/p/m.hpp\n+++ b/src/p/m.hpp\n@@ -1,2 +1,2 @@\n depth = 3;\n-wide = 3;\n+wide = 4;\n"
    )
    make(Variant("x", (str(patch),)), checkout, tmp_path / "copy")
    assert "wide = 4" in (tmp_path / "copy/src/p/m.hpp").read_text()


@pytest.mark.parametrize(
    "edit", ["m.hpp:3=>4", "m.hpp:absent=>4", "none.hpp:depth=>x", "m.hpp", "m.hpp:=>4"]
)
def test_an_edit_that_does_not_fit_is_an_error(edit: str, checkout: Path, tmp_path: Path):
    with pytest.raises(EditError):
        make(Variant("x", (edit,)), checkout, tmp_path / "copy")


# -- decisions -------------------------------------------------------------------------


def noisy(rng: random.Random, offset: float, spread: float, runs: int) -> list[list[float]]:
    moved = [rng.gauss(offset, spread) for _ in range(runs)]
    return [[10 + m + rng.gauss(0, 0.05) for _ in range(60)] for m in moved]


@pytest.mark.parametrize("real", [-0.3, 0.0, 0.3])
def test_early_stopping_seldom_chooses_the_wrong_side(real: float):
    """With twice the usual spread, a wrong side is rare whatever the number of runs."""
    rng = random.Random(1)
    wrong = 0
    for _ in range(400):
        for runs in (1, 2, 4):
            found = decide.change(noisy(rng, 0, 0.02, runs + 1), noisy(rng, real, 0.02, runs))
            if not found.crosses(0.03):
                wrong += (found.ms > 0.03) != (real > 0.03) or (found.ms < -0.03) != (real < -0.03)
    assert wrong <= 12  # of 1200


@pytest.mark.parametrize("text", ["2%", "2", "0.2ms"])
def test_the_smallest_change_has_a_unit(text: str):
    assert decide.Least(text).ms(10) == pytest.approx(0.2)


def test_a_noisy_host_rarely_stops_early_on_a_false_change():
    """Runs of the same code that differ by 1% say little about 0.3%, however often a comparison looks."""
    rng = random.Random(1)
    wrong = 0
    for _ in range(300):
        base = noisy(rng, 0, 0.1, 5)
        variant = noisy(rng, 0, 0.1, 4)
        for n in range(1, 5):
            result = decide.change(base[: n + 1], variant[:n])
            if not result.crosses(0.03):
                wrong += abs(result.ms) > 0.03
                break
    assert wrong <= 30  # it was 52 with the factor of a known spread


def test_the_caller_sets_the_noise():
    base, variant = [[10.0] * 60] * 2, [[10.04] * 60]
    assert decide.change(base, variant, noise_percent=0.1).crosses(0.03)
    assert not decide.change(base, variant, noise_percent=0.01).crosses(0.03)


def test_slow_steps_count_unless_trimmed():
    base = [[10.0] * 60] * 2
    tail = [[10.0] * 57 + [18.0] * 3]
    result = decide.change(base, tail)
    assert result.ms == pytest.approx(0.4)
    assert result.crosses(0.03)
    assert decide.change(base, tail, trim_percent=5).ms == 0


def test_time_that_only_some_steps_lost_needs_a_second_run():
    """Another process took 2 ms from every fifth step of a run of the same code, or the change is real."""
    base = [[10.0] * 100] * 2
    lost = [12.0 if i % 5 == 0 else 10.0 for i in range(100)]
    assert decide.change(base, [lost]).crosses(0.1)
    assert not decide.change([*base, base[0]], [lost, lost]).crosses(0.1)
    assert decide.change([*base, base[0]], [lost, base[0]]).crosses(0.1)
    assert not decide.change(base, [[10.3] * 100]).crosses(0.1)  # one run is enough


def test_other_threads_leave_the_core_for_the_steps():
    if len(cores := os.sched_getaffinity(0)) < 2:
        pytest.skip("needs two cores")
    found: list[set[int]] = []

    def collector() -> None:  # a thread of its own, so the other tests keep their cores
        leave_step_core()
        found.append(os.sched_getaffinity(0))

    thread = threading.Thread(target=collector)
    thread.start()
    thread.join()
    assert found == [cores - {step_core(cores)}]


# -- comparisons -----------------------------------------------------------------------


def fake_run(env: dict[str, str], log: Path, limit: float) -> client.Ran:
    """A benchmark whose step takes as many ms as `depth`."""
    assert limit > 0
    source = Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "p/m.hpp"
    text = source.read_text()
    log.write_text("noise\nkernel.cpp:3: error: no such depth\nmore\n")
    if "bad" in text:
        return client.Ran(1)
    if "wide = 5" in text:  # only the first case works
        row = {"name": "x", "ms": [4.0] * 50, "output": False}
        Path(env["TT_PILOT_REPORT"]).write_text(json.dumps(row) + "\n")
        return client.Ran(1)
    depth = float(text.split("depth = ")[1].split(";")[0])
    steps = 49 if "wide = 9" in text else 50
    row = {"name": "x", "ms": [depth] * steps, "output": "wide = 3" in text}
    Path(env["TT_PILOT_REPORT"]).write_text(json.dumps(row) + "\n")
    return client.Ran(0, mesh_reused=True, weights_loaded=0)


def test_a_comparison_reports_every_variant(checkout: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(checkout)
    variants = [
        *grid("m.hpp:depth = 3=>depth = {}", ["4", "2", "bad"]),
        Variant("output", ("m.hpp:wide = 3=>wide = 4",)),
        Variant("nothing"),
        Variant("half", ("m.hpp:wide = 3=>wide = 5",)),
        Variant("short", ("m.hpp:wide = 3=>wide = 9",)),
    ]
    comparison = Comparison(checkout, fake_run, least=decide.Least("0.3%"), variants=variants)
    comparison.go(rounds=4)
    table, summary = comparison.results()
    assert all("verdict" not in row for row in table)
    half = [row for row in table if row["variant"] == "half"]
    assert half[0]["status"] == "failed"
    assert half[1]["mean_ms"] == 4
    rows = {row["variant"]: row for row in table}
    assert rows["depth = 4"]["change_ms"] == 1
    assert rows["depth = 4"]["margin_ms"] > 0
    assert rows["depth = 2"]["change_ms"] == -1
    assert rows["depth = bad"]["status"] == "failed"
    assert "error: no such depth" in rows["depth = bad"]["note"]
    assert rows["short"]["status"] == "failed"
    assert "[different]" in summary
    assert rows["output"]["output"] == "different"
    assert rows["depth = 4"]["output"] == "same"
    assert rows["nothing"]["note"] == "no difference from the base"
    saved = json.loads(comparison.save(checkout, ["bench.py"], 4).read_text())
    assert saved["stopped"]["half"] == "failed"
    failed = next(r for r in saved["runs"] if r["variant"] == "half")
    assert failed["exit_code"] == 1
    assert json.loads(failed["report_jsonl"])["output"] is False
    comparison.close()


@pytest.mark.parametrize(
    ("base", "variant", "tolerance", "expected"),
    [
        (None, [1], 0.0, "unchecked"),
        ([1], None, 0.0, "unchecked"),
        ([1.0, 2.0], [1.0, 2.0], 0.0, "same"),
        ([1.0, 2.0], [1.0, 2.002], 0.0, "different"),
        ([1.0, 2.0], [1.0, 2.002], 0.01, "close"),
        ([1.0, 2.0], [1.0, 2.2], 0.01, "different"),
        ([1.0, 2.0], [1.0], 0.01, "different"),
        ([1.0, 2.0], [1.0, "2.0"], 0.01, "different"),
        ([1.0, 2.0], [1.0, math.nan], 0.01, "different"),
        ([math.nan], [math.nan], 0.01, "different"),
        ([math.nan], [0.0], 0.01, "different"),
        ({"ok": True}, {"ok": 1}, 0.01, "different"),
        ([1001], [1000], 0.01, "different"),  # a tolerance never excuses another token
        ({"loss": 1.0}, {"loss": 1.001}, 0.01, "close"),
    ],
)
def test_outputs_are_compared(base: object, variant: object, tolerance: float, expected: str):
    assert Case(output=variant).against(Case(output=base), tolerance) == expected


def test_a_variant_is_compared_with_the_base_runs_around_it(checkout: Path):
    """The card becomes slower after the first round, when only one variant still runs."""
    ran: list[tuple[str, int]] = []

    def drift(env: dict[str, str], log: Path, _limit: float) -> client.Ran:
        variant, number = env["TT_PILOT_VARIANT"], int(env["TT_PILOT_ROUND"])
        log.touch()
        ran.append((variant, number))
        ms = {
            "base": 10.0 if number < 3 else 20.0,
            "early": 12.0,
            "late": 10.03 + 10 * (number > 0),
        }
        row = {"ms": [ms[variant]] * 50, "output": 0}
        Path(env["TT_PILOT_REPORT"]).write_text(json.dumps(row) + "\n")
        return client.Ran(0)

    variants = [Variant("early"), Variant("late")]
    comparison = Comparison(checkout, drift, least=decide.Least("0.3%"), variants=variants)
    comparison.go(rounds=4)
    early, late = comparison.tried
    assert (early.rounds, late.rounds) == (1, 4)
    assert comparison.changes(early)[""].ms == pytest.approx(2)
    # The rounds that program times use are the runs right before and after each of the variant's.
    assert list(comparison.base_rounds(early)) == [1, 2]
    for tried in (early, late):
        mine = [i for i, (variant, _) in enumerate(ran) if variant == tried.name]
        base = [(i, number) for i, (variant, number) in enumerate(ran) if variant == "base"]
        around = {max(x for x in base if x[0] < i)[1] for i in mine}
        around |= {min(x for x in base if x[0] > i)[1] for i in mine}
        assert set(comparison.base_rounds(tried)) == around
    comparison.close()


def test_compare_prints_what_it_could_not_compare(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def run(
        _argv: object, limit: float, env: dict[str, str], files: tuple[int, ...], _flight: Path
    ) -> client.Ran:
        with os.fdopen(os.dup(files[1])) as log:
            return fake_run(env, Path(f"/proc/self/fd/{log.fileno()}"), limit)

    asked: list[dict[str, range]] = []

    def programs(_path: Path, beside: dict[str, range]) -> tuple[list[object], list[str], str]:
        asked.append(beside)
        return [], ["depth = 4, trace 1 on chip 0: why"], "a note"

    monkeypatch.chdir(checkout)
    monkeypatch.setattr(client, "run", run)
    monkeypatch.setattr(cli, "_programs", programs)
    argv = ["compare", "--tree", str(checkout), "--grid", "m.hpp:depth = 3=>depth = {}", "4"]
    assert cli.main([*argv, "--json", "--", "bench.py"]) == 0
    console = capsys.readouterr()
    summary = json.loads(console.out)
    assert summary["withheld"] == ["depth = 4, trace 1 on chip 0: why"]
    artifact = Path(summary["artifact"])
    assert str(artifact) in console.err
    assert all("margin_ms" not in row for row in summary["variants"])  # nobody asked for --least
    assert [row["slowest_run_ms"] for row in summary["variants"]] == [3, 4]
    data = json.loads(artifact.read_text())
    assert (data["least"], data["max_rounds"]) == ("off", 1)
    assert "depth = 4" in data["diffs"]["depth = 4"]
    assert data["stopped"] == {"depth = 4": "round limit"}
    assert [run["variant"] for run in data["runs"]] == ["base", "base", "depth = 4", "base"]
    assert data["runs"][0]["warmup"]
    assert data["runs"][2]["elapsed_s"] >= 0
    assert data["runs"][2]["worker"]["mesh_reused"] is True
    assert data["runs"][2]["worker"]["weights_loaded"] == 0
    assert json.loads(data["runs"][2]["report_jsonl"])["ms"] == [4] * 50
    assert (data["trim_percent"], data["noise_percent"]) == (0, None)
    adapt = ["--least", "0.3%", "--noise-percent", "0.2"]
    assert cli.main([*argv, *adapt, "--json", "--", "bench.py"]) == 0
    adaptive = json.loads(Path(json.loads(capsys.readouterr().out)["artifact"]).read_text())
    assert (adaptive["max_rounds"], adaptive["noise_percent"]) == (4, 0.2)
    assert adaptive["stopped"] == {"depth = 4": "threshold reached"}
    with open_history() as db:
        row = db.execute(
            "select base_ms, change_ms, valid, faster_than_noise, result(id) from comparisons where margin_ms is not null"
        ).fetchall()
        assert [r[:4] for r in row] == [(3, 1, True, False)]
        assert json.loads(row[0][-1]) == adaptive
    assert cli.main([*argv, "--rounds", "2", "--", "bench.py"]) == 0
    assert "could not be compared:\n  depth = 4, trace 1 on chip 0: why" in capsys.readouterr().out
    assert asked == [{"depth = 4": range(1, 3)}] * 2 + [{"depth = 4": range(1, 4)}]
    assert cli.main([*argv, "bad", "--", "bench.py"]) == 1
    assert asked[-1] == {"depth = 4": range(1, 3)}


def test_compare_shows_worker_diagnostics(checkout: Path, capsys: pytest.CaptureFixture[str]):
    def died(_env: dict[str, str], _log: Path, _limit: float) -> client.Ran:
        return client.Ran(70, "a program hung\nCB 5 full")

    comparison = Comparison(checkout, died, decide.Least("off"))
    comparison.go(1)
    assert "CB 5 full" in capsys.readouterr().err
    comparison.close()


def test_a_benchmark_without_a_report_says_so(checkout: Path):
    def silent(_env: dict[str, str], log: Path, _limit: float) -> client.Ran:
        log.touch()
        return client.Ran(0)

    comparison = Comparison(checkout, silent, least=decide.Least("0.3%"))
    comparison.go(rounds=1)
    assert "TT_PILOT_REPORT" in comparison.base.error
    comparison.close()


def test_every_variant_needs_a_name_of_its_own(checkout: Path):
    for names in (["a", "a"], ["base"], [""]):
        variants = [Variant(name) for name in names]
        with pytest.raises(EditError, match="name of its own"):
            Comparison(checkout, fake_run, least=decide.Least("0.3%"), variants=variants)


@pytest.mark.parametrize(
    "options",
    [
        ["--try", "x", "m.hpp:absent=>new"],
        ["--grid", "m.hpp:3=>{}"],
        [],
    ],
)
def test_bad_comparison_setup_leaves_no_flight_or_copies(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    if not options:
        monkeypatch.setenv("TT_PILOT_RECORD", "invalid")
    argv = ["compare", "--tree", str(checkout), *options, "--", "b.py"]
    assert cli.main(argv) == 2
    assert not flights()  # so it did not wait for the card first
    assert not any((tmp_path / "tmp").iterdir())


# -- the interpreter -------------------------------------------------------------------


def request(tmp_path: Path, *argv: str, **env: str) -> dict[str, object]:
    return {"argv": list(argv), "cwd": str(tmp_path), "env": env}


@pytest.fixture
def interpreter(monkeypatch: pytest.MonkeyPatch) -> Iterator[Interpreter]:
    pytest.importorskip("ttnn")
    for name in ("argv", "path"):
        monkeypatch.setattr(sys, name, list(getattr(sys, name)))
    monkeypatch.setattr(os, "environ", os.environ)
    before, folder = dict(os.environ), Path.cwd()
    yield Interpreter()
    os.environ.clear()
    os.environ.update(before)
    os.chdir(folder)


def test_a_run_sees_edits_and_its_own_arguments(
    interpreter: Interpreter, tmp_path: Path, capfd: pytest.CaptureFixture[str]
):
    (tmp_path / "main.py").write_text(
        "import atexit, helper, os, sys\n"
        "atexit.register(print, 'end')\n"
        "print(helper.X, sys.argv[1:], os.environ['A'], flush=True)\nsys.exit(3)\n"
    )
    for value in ("1", "'two'"):
        (tmp_path / "helper.py").write_text(f"X = {value}\n")
        code = interpreter.run(request(tmp_path, str(tmp_path / "main.py"), "a", A=value))
        interpreter.clean()
        assert code == 3
        assert "helper" not in sys.modules
    assert capfd.readouterr().out == "1 ['a'] 1\nend\ntwo ['a'] 'two'\nend\n"


def test_errors_and_ends_give_exit_codes(interpreter: Interpreter, tmp_path: Path):
    for code, wanted in (("1 / 0", 1), ("raise SystemExit('why')", 1), ("pass", 0)):
        assert interpreter.run(request(tmp_path, "-c", code)) == wanted


def test_an_edit_of_a_class_that_a_package_keeps_needs_a_new_process(
    interpreter: Interpreter, tmp_path: Path
):
    (tmp_path / "free.py").write_text("class A: pass\n")
    (tmp_path / "held.py").write_text("class B: pass\n")
    code = "import free, held, json; json.registry = held.B"
    assert interpreter.run(request(tmp_path, "-c", code)) == 0
    interpreter.clean()
    (tmp_path / "free.py").write_text("class A: x = 1\n")
    assert not interpreter.outdated()
    (tmp_path / "held.py").write_text("class B: x = 1\n")
    assert interpreter.outdated() == str(tmp_path / "held.py")
    del vars(json)["registry"]


def test_settings_do_not_reach_the_next_run(interpreter: Interpreter, tmp_path: Path):
    code = (
        "import logging, signal, torch, ttnn\n"
        "torch.set_default_dtype(torch.float64)\ntorch.set_grad_enabled(False)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nlogging.disable()\n"
        "ttnn.from_torch = None\n"
    )
    assert interpreter.run(request(tmp_path, "-c", code)) == 0
    interpreter.clean()
    code = (
        "import logging, signal, torch, ttnn\n"
        "assert torch.zeros(1).dtype == torch.float32 and torch.is_grad_enabled()\n"
        "assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL\n"
        "assert logging.getLogger().isEnabledFor(logging.ERROR) and ttnn.from_torch\n"
    )
    assert interpreter.run(request(tmp_path, "-c", code)) == 0


def test_a_thread_that_stays_needs_a_new_process(interpreter: Interpreter, tmp_path: Path):
    code = (
        "import sys, threading\nsys.stop = threading.Event()\n"
        "threading.Thread(target=sys.stop.wait, name='poll', daemon=True).start()"
    )
    assert interpreter.run(request(tmp_path, "-c", code)) == 0
    with pytest.raises(RuntimeError, match="poll"):
        interpreter.clean()
    vars(sys).pop("stop").set()


# -- client and deadlines --------------------------------------------------------------


def test_a_question_leaves_before_the_answers_are_read():
    mine, worker = socket.socketpair()
    with mine, worker:
        answers = client.ask({"do": "status"}, mine)
        assert json.loads(worker.recv(100)) == {"do": "status"}
        worker.sendall(b'{"running": null}\n')
        assert next(answers) == {"running": None}


def test_worker_answers_share_a_read_and_ignore_a_partial_last_line():
    mine, worker = socket.socketpair()
    with mine, worker:
        answers = client.ask({"do": "run"}, mine)
        worker.recv(100)
        worker.sendall(b'{"begin": 1}\n{"code": 0}\n{"partial":')
        worker.shutdown(socket.SHUT_WR)
        assert list(answers) == [{"begin": 1}, {"code": 0}]


def test_a_deadline_waits_for_the_earliest_end(monkeypatch: pytest.MonkeyPatch):
    now = [0.0]
    armed: list[float | None] = []

    def arm(left: float | None = None, **_: object) -> None:
        armed.append(left)

    timer = SimpleNamespace(dump_traceback_later=arm, cancel_dump_traceback_later=arm)
    monkeypatch.setattr(deadline, "faulthandler", timer)
    monkeypatch.setattr(deadline, "time", SimpleNamespace(monotonic=lambda: now[0]))
    deadline.start("first")  # ends at 8
    now[0] = 5
    deadline.start("second")  # ends at 13, so the first still counts
    deadline.cancel("first")
    deadline.cancel("second")
    assert armed == [8, 3, 8, None]


def test_a_new_worker_names_what_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HF_TOKEN", "old")
    old = client.identity()
    monkeypatch.setenv("TT_PILOT_VARIANT", "a")  # what a run sets for itself
    assert client.changed(old) == ""
    monkeypatch.setenv("HF_TOKEN", "new")
    monkeypatch.setenv("TT_PILOT_RECORD", "2")
    monkeypatch.setattr(client, "PACKAGE", Path("/another/tt_pilot"))
    (tmp_path / "python").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    names = "Python executable, copy of tt-pilot, HF_TOKEN, TT_PILOT_RECORD"
    assert client.changed(old) == names
    monkeypatch.setenv("PATH", "")
    with pytest.raises(LookupError, match="pixi run"):
        client.python()


@pytest.mark.parametrize("level", ["x", "-1", "3"])
def test_an_unknown_recorder_level_ends_before_the_flight(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], level: str
):
    monkeypatch.setenv("TT_PILOT_RECORD", level)
    assert cli.main(["run", "-c", "pass"]) == 2
    assert f"TT_PILOT_RECORD can be 0 to 2, not '{level}'" in capsys.readouterr().err
    assert not flights()
    with open_history() as db:
        [(error,)] = db.execute("SELECT error FROM history WHERE kind = 'command'").fetchall()
    assert error.startswith("TT_PILOT_RECORD")


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--timeout", "0", "bench.py"],
        ["compare", "--timeout", "-1", "--", "bench.py"],
        ["compare", "--rounds", "0", "--", "bench.py"],
        ["compare", "--noise-percent", "nan", "--", "bench.py"],
        ["compare", "--noise-percent", "-1", "--", "bench.py"],
        ["log", "--rows", "-1"],
        ["record", "--disk", "-1", "--", "true"],
        ["record", "--buffer", "0", "--", "true"],
    ],
)
def test_options_out_of_range_end_before_the_flight(argv: list[str]):
    # Before `-d` submits a service, which would only fail later in its log.
    with pytest.raises(SystemExit) as end:
        cli.main(argv)
    assert end.value.code == 2
    assert not flights()


# -- hang reports ------------------------------------------------------------------


def test_timeout_command_preserves_the_recording_path(tmp_path: Path):
    folder = tmp_path / "Stanley's run (2)" / "hang"
    assert shlex.split(hang.command(folder)) == [
        sys.executable,
        "-I",
        str(Path(hang.__file__).resolve()),
        str(folder),
    ]


TRIAGE = """dump_callstacks.py:
  Device 0: eth [1-6 (e0,9)]: erisc: PC 0xFFC01558 was not in range of any provided ELF files.
Dev,Loc,RiscV,NEO,Kernel ID,Kernel Name,Subdevice,Go Message,Preload,Waypoint,PC,Kernel Callstack
0,"1-1 (0,0)",trisc0,N/A,164,k_compute,0,GO,True,X,0x196c4,"\\n#0 0x000196C4 in ckernel::reg_read () at ./ckernel.h 433:5\\n#1 ckernel::cb_wait_front () at ./cb_api.h 44:59\\n#2 kernel_main () at COPY 2:22\\n#3 run_kernel () at ./trisc.cc 1:1"
0,"2-1 (1,0)",trisc0,N/A,164,k_compute,0,GO,True,X,0x196d0,"\\n#0 0x000196D0 in llk_wait_tiles () at ./llk_io_unpack.h 80:53\\n#1 ckernel::cb_wait_front () at ./cb_api.h 44:59\\n#2 kernel_main () at COPY 2:22"
0,"1-1 (0,0)",ncrisc,N/A,162,k_reader,0,GO,True,X,0x5b20,"\\n#0 0x00005B20 in wait_for_brisc_notification () at ./ncrisc.cc 1:1"

dump_circular_buffers.py:
Dev,Loc,CB,Kind,Address,Size,Page Size,Size (pages),Pushed,Popped,Occupancy
0,"1-1 (0,0)",1,local,0x3da60,8192,2048,4,4,0,4
0,"1-1 (0,0)",2,local,0x3fa60,320,320,1,0,0,0
0,"2-1 (1,0)",1,local,0x3da60,8192,2048,4,4,0,4
"""


def test_a_hang_report_names_the_source_line(tmp_path: Path):
    copy = tmp_path / "tt-pilot/kernels/0123/copy.cpp"
    copy.parent.mkdir(parents=True)
    copy.write_text("void kernel_main() {\n    cb_wait_front(CB_TAPS, TAPS + 1);\n}\n")
    tables = hang._sections(TRIAGE.replace("COPY", str(copy)))
    sources = {hang._key(str(copy)): (str(copy), "src/k_compute.cpp")}
    waits = hang.waits(tables["dump_callstacks"], sources)
    assert [(w.kernel, w.where, w.line, len(w.cores)) for w in waits] == [
        (
            "k_compute",
            "src/k_compute.cpp:2 in cb_wait_front",
            "cb_wait_front(CB_TAPS, TAPS + 1);",
            2,
        ),
        (
            "k_reader",
            "outside a kernel, in wait_for_brisc_notification: finished, or not started",
            "",
            1,
        ),
    ]
    buffers = hang.buffers(tables["dump_circular_buffers"])
    assert buffers == [
        (
            "CB 1 holds 4 of 4 pages (4 pushed, 0 popped)",
            ["0:1-1 (0,0)", "0:2-1 (1,0)"],
        )
    ]


STACKS = """dump_callstacks.py:
Dev,Loc,RiscV,Kernel Name,Kernel Callstack
0,"1-1 (0,0)",trisc0,k,"#0 0x1 in kernel_main () at /model/k.cpp 2:2"
"""
SILENT = ("", "chip 1 does not answer")
LOST = "tt-triage could not read all chips: chip 1 does not answer"


@pytest.mark.parametrize(
    ("answers", "problem", "chips"),
    [
        ([(STACKS, "")], "", ["0"]),
        ([SILENT, (STACKS, "")], f"{LOST}. Only the chips on PCIe were read", ["0"]),
        ([SILENT, SILENT], LOST, []),
        ([("", "InspectorException: Inspector unavailable")], hang.ENDED, []),
        ([(STACKS.splitlines()[0], "")], "tt-triage returned no core stacks", []),
    ],
)
def test_a_hang_report_says_which_chips_answered(
    answers: list[tuple[str, str]],
    problem: str,
    chips: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    (tmp_path / "triage").mkdir()
    (tmp_path / "triage/triage.py").touch()

    def attempt(_start: list[str], _output: Path) -> tuple[str, str]:
        return answers.pop(0)

    monkeypatch.setattr(hang, "workload", lambda: tmp_path / "ttnn")
    monkeypatch.setattr(hang, "_attempt", attempt)
    summary = hang.write(tmp_path)  # the folder of an earlier report may be there
    report = json.loads((tmp_path / hang.REPORT).read_text())
    assert (report["problem"], report["chips"]) == (problem, chips)
    assert ("k trisc0, 1 core" in summary) == bool(chips)
    assert not answers


def test_triage_ends_with_the_exception_that_it_printed(tmp_path: Path):
    code = "print('t.py:1 run ReadError: no answer\\nKeep the process alive.')"
    text, error = hang._attempt([sys.executable, "-c", code], tmp_path / "triage")
    assert "Keep the process" in text
    assert error == "ReadError: no answer"


def test_a_hang_report_groups_semaphores():
    row = {"Dev": "0", "Kind": "program", "Id": "0", "Value": "7", "Initial": "0"}
    rows = [row | {"Loc": f"{x}-1 ({x},0)"} for x in range(3)]
    assert hang.semaphores(rows) == [("semaphore 0 is 7 (set to 0)", [hang._core(r) for r in rows])]


def test_the_worker_starts_where_tt_pilot_is_not_installed():
    """-S leaves out the installed packages, so this also shows that the worker needs none of ours."""
    check = "import tt_pilot, json; print(json.dumps([sys.path, sys.argv, tt_pilot.__file__]))"
    start = [sys.executable, "-S", "-E", "-P", "-c", client.START.replace("main()", check)]
    done = subprocess.run(
        [*start, str(client.PACKAGE.parent), "socket"], capture_output=True, text=True, check=True
    )
    path, argv, file = json.loads(done.stdout)
    assert str(client.PACKAGE.parent) not in path
    assert argv == ["-c", "socket"]
    assert Path(file).parent == client.PACKAGE


@pytest.mark.parametrize(
    "data", ["", "{}", '{"ms":[]}', '{"ms":[true]}', '{"ms":[null]}', '{"ms":[-1]}']
)
def test_invalid_steps_keep_original_report(checkout: Path, data: str):
    def run(env: dict[str, str], _log: Path, _limit: float) -> client.Ran:
        Path(env["TT_PILOT_REPORT"]).write_text(data)
        return client.Ran(0)

    comparison = Comparison(checkout, run, decide.Least("off"))
    comparison.go(1)
    assert comparison.base.error
    assert comparison.history[0]["report_jsonl"] == data
    comparison.close()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b'{"ms":[1]}\n{"ms":[2]}', "duplicate case '' on line 2"),
        (b'{"ms":[1],"output":"\xff"}', "invalid UTF-8"),
    ],
)
def test_bad_report_explains_the_failure(checkout: Path, data: bytes, message: str):
    def run(env: dict[str, str], _log: Path, _limit: float) -> client.Ran:
        Path(env["TT_PILOT_REPORT"]).write_bytes(data)
        return client.Ran(0)

    comparison = Comparison(checkout, run, decide.Least("off"))
    comparison.go(1)
    assert message in comparison.history[0]["error"]
    comparison.close()


def test_trimmed_change_uses_the_measured_base(checkout: Path):
    def run(env: dict[str, str], _log: Path, _limit: float) -> client.Ran:
        times = [10] * 20 if env["TT_PILOT_VARIANT"] == "base" else [9] * 19 + [209]
        Path(env["TT_PILOT_REPORT"]).write_text(json.dumps({"ms": times}))
        return client.Ran(0)

    comparison = Comparison(
        checkout, run, decide.Least("off"), trim_percent=5, variants=[Variant("fast")]
    )
    comparison.go(1)
    assert comparison.results()[1] == "fast -1 ms (-10.0%) [unchecked]"
    comparison.close()


@pytest.mark.parametrize("fresh", [True, False])
def test_worker_death_keeps_only_current_hang(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    *,
    fresh: bool,
):
    mine, peer = socket.socketpair()
    monkeypatch.setattr(client, "worker", lambda: (mine, ""))
    report = client.home() / "hang" / hang.REPORT
    report.parent.mkdir()
    report.write_text('{"summary":"CB 5 full"}')
    (report.parent / "triage.csv").write_text("details")

    def die():
        with peer:
            peer.recv(65536)
            peer.sendall(
                json.dumps({"begin": report.stat().st_mtime + (0 if fresh else 1)}).encode() + b"\n"
            )

    thread = threading.Thread(target=die)
    thread.start()
    assert client.run(["bench"], flight=tmp_path).code
    thread.join()
    assert ("CB 5 full" in capfd.readouterr().err) == fresh
    assert (tmp_path / "hang" / "triage.csv").exists() == fresh
