"""Say where the cores of a hung program wait, while they still wait.

tt-metal raises when a wait for the device sees no progress for the operation timeout. Before it raises, it runs the
command in `TT_METAL_DISPATCH_TIMEOUT_COMMAND_TO_EXECUTE`, which `run` and `record` set to this module. Here tt-triage, which
the ttnn wheel ships, reads the call stack of every core and the state of every circular buffer. The report groups the
cores that wait at the same line, and prints that line from the source that the run used.

The raw output of tt-triage stays in the folder of the report, for questions that the summary does not answer.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# Seconds without progress after which a program of the warm worker counts as hung. A run sets its own with TT_PILOT_HANG.
SECONDS = 10.0
SCRIPTS = (
    "dump_callstacks",
    "dump_circular_buffers",
    "dump_semaphores",
    "dump_running_operations",
    "check_noc_status",
)
REPORT = "report.json"
LOADED = re.compile(r"(/.*/ttnn)/_ttnn\b.*\.so$", re.MULTILINE)  # in the memory map of a process
# Files of tt-metal that a kernel includes or that start it. Every other file in a call stack is a kernel's own.
HEADERS = re.compile(r"(^|/)(tt_metal/(hw|api|impl|tt-llk|third_party)|sfpi)/|^\./[^/]+$")
RAISED = re.compile(r"\b\w+(?:Error|Exception): .+")
FRAME = re.compile(r"#\d+ (?:0x[0-9A-Fa-f]+ in )?(\S+) \(\) at (\S+) (\d+):\d+")


def command(folder: Path) -> str:
    """The value of TT_METAL_DISPATCH_TIMEOUT_COMMAND_TO_EXECUTE. tt-metal runs it with `system`."""
    # -I: the PYTHONPATH of a run may hold another tt_pilot. The path names this one, which imports no other module.
    return shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), str(folder)])


def environment(folder: Path, seconds: float) -> dict[str, str]:
    """What tt-metal reads to end a wait without progress and to report it into ``folder``. The user's own values win."""
    wanted = {
        "TT_METAL_DISPATCH_TIMEOUT_COMMAND_TO_EXECUTE": command(folder),
        "TT_METAL_OPERATION_TIMEOUT_SECONDS": str(seconds),
    }
    return {name: os.environ.get(name, value) for name, value in wanted.items()}


STORE = "tt-pilot/kernels/"


def origins(folder: Path) -> dict[str, tuple[str, str]]:
    """The copy and the source of each kernel that `tt_pilot.kernels.freeze` copied, by `_key`."""
    found: dict[str, tuple[str, str]] = {}
    file = folder / "kernels.jsonl"
    if file.exists():
        for line in file.read_text().splitlines():
            copy, source = json.loads(line)
            found[_key(copy)] = (copy, source)
    return found


def _key(path: str) -> str:
    """The part of a copy's path that names it. Debug info may hold it relative to the folder of the build."""
    return path.rpartition(STORE)[2] if STORE in path else path


@dataclass
class Wait:
    """Cores that run one kernel on one RISC-V and stand at the same line of it."""

    kernel: str
    risc: str
    where: str  # file:line in the source, or what the core does when no kernel line is known
    line: str  # the text of that line
    cores: list[str] = field(default_factory=list)


def _sections(text: str) -> dict[str, list[dict[str, str]]]:
    """The tables of `triage.py --llm-output`: a line `name.py:`, maybe notes, then CSV."""
    out: dict[str, list[dict[str, str]]] = {}
    name, lines = "", list[str]()
    for line in [*text.splitlines(), "end.py:"]:
        if re.fullmatch(r"\w+\.py:", line):
            if name:
                table = [line for line in lines if not line.startswith("  ")]
                out[name] = list(csv.DictReader(io.StringIO("\n".join(table))))
            name, lines = line[:-4], list[str]()
        elif line.strip():
            lines.append(line)
    return out


def waits(rows: list[dict[str, str]], sources: dict[str, tuple[str, str]]) -> list[Wait]:
    """Group the cores by kernel, RISC-V and the innermost line of the kernel's own source."""
    groups: dict[tuple[str, str, str], Wait] = {}
    for row in rows:
        kernel, risc = row.get("Kernel Name", ""), row.get("RiscV", "")
        if not kernel or kernel == "N/A" or risc == "erisc":
            continue
        frames = FRAME.findall(row.get("Kernel Callstack", "").replace("\\n", "\n"))
        where, text = _place(frames, sources)
        key = (kernel, risc, where)
        if key not in groups:
            groups[key] = Wait(kernel, risc, where, text)
        groups[key].cores.append(f"{row.get('Dev', '?')}:{row.get('Loc', '?')}")
    return sorted(groups.values(), key=lambda w: (w.kernel, w.risc))


def _place(
    frames: list[tuple[str, str, str]], sources: dict[str, tuple[str, str]]
) -> tuple[str, str]:
    """The first frame in a kernel's own file and the call that it waits in, else the innermost function."""
    for i, (_function, file, line) in enumerate(frames):
        if STORE not in file and HEADERS.search(file):
            continue
        copy, source = sources.get(_key(file), (file, file))
        text = _line(Path(copy), int(line))
        # The frames under a kernel's line are TT-Metal's; the outermost of them is the API that the kernel called.
        call = f" in {frames[i - 1][0].removeprefix('ckernel::')}" if i else ""
        return f"{source}:{line}{call}", text
    if frames:
        return f"outside a kernel, in {frames[0][0]}: finished, or not started", ""
    return "no call stack", ""


def _line(path: Path, number: int) -> str:
    try:
        return path.read_text().splitlines()[number - 1].strip()
    except (OSError, IndexError):
        return ""


def buffers(rows: list[dict[str, str]]) -> list[tuple[str, list[str]]]:
    """Circular buffers that hold pages, as one line per pattern with the cores that share it."""
    by_core: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        size, held = row.get("Size (pages)", "0"), row.get("Occupancy", "0")
        pushed = row.get("Pushed", "0")
        if pushed in ("", "0") and held in ("", "0"):
            continue
        core = f"{row.get('Dev', '?')}:{row.get('Loc', '?')}"
        by_core[core].append(
            f"CB {row.get('CB', '?')} holds {held} of {size} pages ({pushed} pushed, {row.get('Popped', '?')} popped)"
        )
    patterns: dict[str, list[str]] = defaultdict(list)
    for core, state in by_core.items():
        patterns["; ".join(state)].append(core)
    return sorted(patterns.items(), key=lambda p: -len(p[1]))


def _core(row: dict[str, str]) -> str:
    return f"{row.get('Dev', '?')}:{row.get('Loc', '?')}"


def semaphores(rows: list[dict[str, str]]) -> list[tuple[str, list[str]]]:
    """The values of semaphores, as one line per pattern with the cores that share it.

    A program semaphore is shown by its id, a global one, which tt-triage lists only when it changed, by address.
    """
    by_core: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        kind = row.get("Kind", "")
        name = (
            f"semaphore {row.get('Id', '?')}"
            if kind == "program"
            else f"global semaphore {row.get('Address', '?')}"
        )
        start = row.get("Initial", "")
        known = f" (set to {start})" if start not in ("", "N/A", "None") else ""
        by_core[f"{row.get('Dev', '?')}:{row.get('Loc', '?')}"].append(
            f"{name} is {row.get('Value', '?')}{known}"
        )
    patterns: dict[str, list[str]] = defaultdict(list)
    for core, state in by_core.items():
        patterns["; ".join(state)].append(core)
    return sorted(patterns.items(), key=lambda p: -len(p[1]))


def summary(  # noqa: D103, the module says what a report holds
    wait_list: list[Wait],
    buffer_list: list[tuple[str, list[str]]],
    ops: list[dict[str, str]],
    semaphore_list: list[tuple[str, list[str]]],
) -> str:
    out = [
        f"running: op {op.get('Op Id', '?')} {op.get('Op Name', '?')} on {op.get('Core Cnt', '?')} cores"
        for op in ops[:1]
    ]
    out.append("where the cores wait:")
    for w in wait_list:
        out.append(f"  {w.kernel} {w.risc}, {_count(w.cores)}: {w.where}")
        if w.line:
            out.append(f"      {w.line}")
    if buffer_list:
        out.append("circular buffers that hold pages:")
        out += [f"  {_count(cores)}: {state}" for state, cores in buffer_list[:6]]
    if semaphore_list:
        out.append("semaphores:")
        out += [f"  {_count(cores)}: {state}" for state, cores in semaphore_list[:6]]
    return "\n".join(out)


def _count(cores: list[str]) -> str:
    return (
        f"{len(cores)} core"
        + ("s" if len(cores) > 1 else "")
        + (f" ({cores[0]})" if len(cores) == 1 else "")
    )


# tt-triage first looks for every chip. A remote chip that does not answer can stop it there, so this leaves such chips
# out. tt-triage has no option for it.
LOCAL = """
import runpy, sys
from pathlib import Path
import tt_umd
class Local(tt_umd.TopologyDiscoveryOptions):
    def __init__(self):
        super().__init__()
        self.discover_remote_devices = False
tt_umd.TopologyDiscoveryOptions = Local
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
runpy.run_path(sys.argv[0], run_name="__main__")
"""
LIMIT = 90  # seconds for each attempt
# tt-triage asks the process that hung which programs it runs, so nothing can be read after that process has ended.
ENDED = (
    "no program of tt-metal runs on this host, so nothing says what the card did. "
    "Read a hang before its process ends: set TT_METAL_OPERATION_TIMEOUT_SECONDS, or start the process with tt-pilot record"
)


def workload() -> Path | None:
    """The TTNN package of the process that has the card open. It need not be in our own environment."""
    for file in Path("/proc/driver/tenstorrent").glob("*/pids"):
        for pid in file.read_text().split():
            try:
                maps = Path(f"/proc/{pid}/maps").read_text()
            except OSError:  # it ended, or it belongs to another user
                continue
            if found := LOADED.search(maps):
                return Path(found[1])
    return None


def triage(folder: Path) -> tuple[dict[str, list[dict[str, str]]], str]:
    """Run tt-triage on the hung devices and keep its output. Also return what it could not do."""
    if (ttnn := workload()) is None:
        return {}, ENDED
    script = str(ttnn.with_name("triage") / "triage.py")
    if not Path(script).is_file():
        return {}, "this TTNN has no tt-triage"
    # tt-triage refuses other versions than those beside it, and each TTNN may ask for others.
    needs = str(Path(script).with_name("requirements.txt"))
    uv = ["uv", "run", "--quiet", "--no-project", "--isolated", "--with-requirements", needs]
    # -E: the variables of the workload are for its own Python.
    python = [*uv, "--python", sys.executable, "python", "-E", "-W", "ignore"]
    problem = ""
    for name, start in (("triage", [script]), ("triage-local", ["-c", LOCAL, script])):
        text, error = _attempt([*python, *start], folder / name)
        if "dump_callstacks" in (tables := _sections(text)):
            return tables, problem and f"{problem}. Only the chips on PCIe were read"
        if "Inspector unavailable" in error:
            return {}, ENDED
        problem = problem or f"tt-triage could not read all chips: {error}"
    return {}, problem


def _attempt(start: list[str], output: Path) -> tuple[str, str]:
    """Run tt-triage once. Return its report and the last thing that it said."""
    with output.with_suffix(".csv").open("w") as out, output.with_suffix(".err").open("w") as err:
        try:
            subprocess.run(  # noqa: S603
                [*start, *[f"--run={s}" for s in SCRIPTS], "--llm-output"],
                stdout=out,
                stderr=err,
                check=False,
                timeout=LIMIT,
            )
            late = ""
        except subprocess.TimeoutExpired:
            late = f"no end after {LIMIT} s"
    text = output.with_suffix(".csv").read_text(errors="replace")
    said = [
        line.strip()
        for line in [
            *text.splitlines(),
            *output.with_suffix(".err").read_text(errors="replace").splitlines(),
        ]
        if line.strip()
    ]
    # tt-triage prints an exception at the end of a table of frames, and may print more after it.
    raised = [found[0] for line in said if (found := RAISED.search(line))]
    return text, late or next(reversed(raised or said), "no output")


def diagnostics(report: Path, started: float, flight: str) -> str:
    """Keep only this command's diagnostics before another worker reuses the directory."""
    if not report.exists() or report.stat().st_mtime < started:
        return ""
    if flight:
        report = (
            shutil.copytree(report.parent, Path(flight) / "hang", dirs_exist_ok=True) / report.name
        )
    return f"a program hung, see {report}\n{json.loads(report.read_text())['summary']}"


def write(folder: Path) -> str:
    """Write a report into the folder and return its summary."""
    folder.mkdir(parents=True, exist_ok=True)
    begin = time.perf_counter()
    tables, problem = triage(folder)
    wait_list = waits(tables.get("dump_callstacks", []), origins(folder.parent))
    # Only the cores of the hung program: dispatch and Ethernet cores keep semaphores of their own.
    ours = {core for w in wait_list for core in w.cores}
    buffer_list = buffers(tables.get("dump_circular_buffers", []))
    text = summary(
        wait_list,
        buffer_list,
        tables.get("dump_running_operations", []),
        semaphores([r for r in tables.get("dump_semaphores", []) if _core(r) in ours]),
    )
    chips = sorted({row["Dev"] for row in tables.get("dump_callstacks", []) if row.get("Dev")})
    if chips:
        text = f"chips that answered: {', '.join(chips)}\n{text}"
    if not chips and not problem:
        problem = "tt-triage returned no core stacks"
    text = "\n".join(filter(None, [problem, text if chips else ""]))
    report = {
        "seconds": round(time.perf_counter() - begin, 2),
        "problem": problem,
        "chips": chips,
        "waits": [w.__dict__ for w in wait_list],
        "buffers": [{"state": s, "cores": c} for s, c in buffer_list],
        "summary": text,
    }
    # The worker interrupts its command as soon as the report appears.
    tmp = folder / f".{REPORT}.{os.getpid()}"
    tmp.write_text(json.dumps(report, indent=1), newline="\n")
    tmp.replace(folder / REPORT)
    return text


def main() -> None:
    """Write a report into the folder that the command line names, and say where it is."""
    folder = Path(sys.argv[1])
    write(folder)
    # The command's own output may be captured, as pytest does, so the client prints the summary.
    sys.stderr.write(f"tt-pilot: a program made no progress, see {folder / REPORT}\n")
    sys.stderr.flush()


if __name__ == "__main__":
    main()
