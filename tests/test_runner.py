"""The warm runner, without a card. Tests of the interpreter need ttnn and torch, so they run in a workload's environment."""

import json
import os
import shlex
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import new_flight

from tt_pilot import card, cli, deadline, hang, kernels, warm
from tt_pilot.collect import Collector
from tt_pilot.cores import leave_step_core, step_core
from tt_pilot.flight import Flight
from tt_pilot.interpreter import Interpreter
from tt_pilot.process import Process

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
    root = tree(tmp_path, k_cpp='#include "a.hpp"\n', a_hpp='#include"b.hpp"\n', b_hpp="1")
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


# -- the warm worker and deadlines --------------------------------------------------------------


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
    old = warm.identity("ops")
    monkeypatch.setenv("TT_PILOT_REPORT", "a")  # what a run sets for itself
    assert warm.changed(old, warm.identity("ops")) == ""
    monkeypatch.setenv("HF_TOKEN", "new")
    monkeypatch.setattr(warm, "PACKAGE", Path("/another/tt_pilot"))
    (tmp_path / "python").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    names = "Python, tt-pilot, --record, HF_TOKEN"
    assert warm.changed(old, warm.identity("waits")) == names


@pytest.mark.parametrize(
    ("command", "words"),
    [
        (["python", "bench.py", "-v"], ["bench.py", "-v"]),
        (["python", "-m", "bench", "--", "-v"], ["-m", "bench", "--", "-v"]),
        (["bench.py"], ["bench.py"]),
        (["python", "-u", "bench.py"], []),
        (["python"], []),
        (["python", "-c"], []),
        (["sh", "bench.py"], []),
    ],
)
def test_the_worker_takes_what_python_would_run(command: list[str], words: list[str]):
    assert warm.script(command) == words


@pytest.mark.parametrize("has_ttnn", [True, False])
def test_run_uses_the_worker_when_the_python_has_ttnn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, has_ttnn: bool
):
    heard: list[object] = []

    def run(
        collector: Collector, argv: list[str], _limit: float, env: dict[str, str], _files: object
    ) -> warm.Ran:
        heard.extend([collector.flight.state, argv, env["PYTHONPATH"]])
        return warm.Ran(3)

    (tmp_path / "src").mkdir()
    code = "import os; raise SystemExit(3 if os.environ['PYTHONPATH'] else 1)"
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(warm, "run", run)
    monkeypatch.setattr(warm, "fits", lambda: has_ttnn)
    assert cli.main(["run", "--tree", str(tmp_path / "none"), "python", "-c", code]) == 2
    assert not Flight.folders()
    tree = ["--tree", str(tmp_path)]
    assert cli.main(["run", "--note", "why", *tree, "python", "-c", code]) == 3
    assert heard == (["running", ["-c", code], str(tmp_path / "src")] if has_ttnn else [])
    flight = Flight.find()
    assert (flight.exit_code, flight.record, flight.note) == (
        3,
        "ops" if has_ttnn else "off",
        "why",
    )
    assert flight.command == ["run", *tree, "python", "-c", code]
    heard.clear()
    assert cli.main(["run", "--cold", *tree, "python", "-c", code]) == 3
    assert not heard


def test_stop_ends_the_worker_and_resets_a_card_that_it_left_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    code = "import signal, sys, time; signal.signal(signal.SIGTERM, lambda *_: sys.exit()); print(1, flush=True); time.sleep(60)"
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE) as child:
        assert child.stdout
        child.stdout.readline()
        spool = tmp_path / "spool"
        spool.mkdir()
        worker = Process.find(child.pid)
        assert worker
        about = {"process": asdict(worker), "spool": str(spool)}
        (card.run_folder() / "worker.json").write_text(json.dumps(about))
        (card.run_folder() / "open").touch()
        resets: list[int] = []
        monkeypatch.setattr(warm, "reset", lambda: resets.append(1))
        warm.stop()
    assert child.returncode == 0
    assert not spool.exists()
    assert resets == [1]


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--timeout", "0", "bench.py"],
        ["run", "--record", "1", "bench.py"],
        ["compare", "--timeout", "-1", "--", "bench.py"],
        ["compare", "--rounds", "-1", "--", "bench.py"],
        ["ls", "-n", "-1"],
    ],
)
def test_options_out_of_range_end_before_the_flight(argv: list[str]):
    # Before `-d` submits a service, which would only fail later in its log.
    with pytest.raises(SystemExit) as end:
        cli.main(argv)
    assert end.value.code == 2
    assert not Flight.folders()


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
    copy = tmp_path / "tt-pilot/kernels/0123/kernel copy.cpp"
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


def test_unknown_debug_line_does_not_point_to_the_end_of_the_kernel(tmp_path: Path):
    source = tmp_path / "kernel.cpp"
    source.write_bytes(b"// \xff\nwait();\n")
    assert hang._line(source, 0) == ""
    assert hang._line(source, 2) == "wait();"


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
    start = [sys.executable, "-S", "-E", "-P", "-c", warm.START.replace("main()", check)]
    done = subprocess.run(
        [*start, str(warm.PACKAGE.parent), "socket"], capture_output=True, text=True, check=True
    )
    path, argv, file = json.loads(done.stdout)
    assert str(warm.PACKAGE.parent) not in path
    assert argv == ["-c", "socket"]
    assert Path(file).parent == warm.PACKAGE


def answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **reply: object
) -> list[dict[str, Any]]:
    """Stand in for the warm worker, which writes its records into a folder of its own."""
    mine, peer = socket.socketpair()

    def reach(_record: str) -> tuple[socket.socket, str]:
        return mine, "no worker was running"

    monkeypatch.setattr(warm, "_reach", reach)
    monkeypatch.setattr(warm, "about", lambda: {"spool": str(tmp_path / "spool")})
    (tmp_path / "spool").mkdir(exist_ok=True)
    heard: list[dict[str, Any]] = []

    def serve() -> None:
        with peer:
            heard.append(json.loads(peer.makefile("rb").readline()))
            for line in ({"begin": reply.pop("begin", 1)}, reply):
                peer.sendall(json.dumps(line).encode() + b"\n" if line else b"")

    threading.Thread(target=serve).start()
    return heard


def test_a_command_records_where_the_worker_that_takes_it_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    heard = answer(monkeypatch, tmp_path, code=0, seconds=0)
    flight = new_flight()
    with Collector(flight) as collector:
        ran = warm.run(collector, ["-c", "pass"])
    assert (ran.code, ran.restarts, ran.mesh_reused) == (0, ["no worker was running"], None)
    assert heard[0]["env"]["TT_METAL_FLIGHT_RECORDER"] == str(tmp_path / "spool")
    assert heard[0]["flight"] == str(flight.path)
    assert (tmp_path / "spool").exists()  # it is the worker's


@pytest.mark.parametrize("fresh", [True, False])
def test_worker_death_keeps_only_current_hang(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    *,
    fresh: bool,
):
    report = card.run_folder() / "hang" / hang.REPORT
    report.parent.mkdir()
    report.write_text('{"summary":"CB 5 full"}')
    (report.parent / "triage.csv").write_text("details")
    answer(monkeypatch, tmp_path, begin=report.stat().st_mtime + (0 if fresh else 1))
    flight = new_flight()
    with Collector(flight) as collector:
        assert warm.run(collector, ["bench"]).code == 70
    flight.finish(70)
    assert ("CB 5 full" in capfd.readouterr().err) == fresh
    assert (flight.path / "hang" / "triage.csv").exists() == fresh
    assert flight.state == ("hung" if fresh else "failed")
