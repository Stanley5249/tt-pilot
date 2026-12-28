"""The process that stays alive, holds the card and runs one command after another.

Every command runs as `python` would run it: in the main thread, with its own arguments, environment, folder, output
and source files. Installed packages stay imported. Modules from source trees do not, so edits always count.
"""

import contextlib
import json
import os
import select
import signal
import socket
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

from tt_pilot import CorruptError, deadline, hang
from tt_pilot.card import users

IDLE = float(os.environ.get("TT_PILOT_IDLE_SECONDS", "900"))
COMMAND = "tt-pilot.command"


class Worker:
    """Take one command after another from the socket. The client has the turn on the card, so there is one at a time."""

    def __init__(self, address: Path) -> None:
        """Listen before the slow imports, so that the first client can wait."""
        self.address = address
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        address.unlink(missing_ok=True)
        self.server.bind(str(address))
        self.server.listen()
        self.server.settimeout(1)
        self.report = address.with_name("hang") / hang.REPORT
        self.recorder: Any = None
        self.ending = False

    def serve(self) -> None:
        """Run commands until nobody sends one for a while, somebody else wants the card, or SIGTERM."""
        signal.signal(signal.SIGTERM, self._end)
        import ttnn

        from tt_pilot.device import Resident
        from tt_pilot.interpreter import Interpreter

        resident = Resident(self.address.with_name("open"))
        resident.install()
        interpreter = Interpreter()
        # A TTNN with the flight recorder gets a span around every command, so a recording tells commands apart.
        self.recorder = getattr(ttnn._ttnn, "flight_recorder", None)  # noqa: SLF001
        try:
            while client := self._next(resident.others):
                with client:
                    if not (received := _receive(client)):
                        continue
                    request, files = received
                    if change := interpreter.outdated():
                        _send(client, {"again": change})
                        break
                    if not self._run(client, request, files, resident, interpreter):
                        break
        finally:
            # New clients must start a new worker from here on.
            self.address.unlink(missing_ok=True)
            with deadline.deadline("shut"):
                resident.shut()

    def _end(self, *_: object) -> None:
        """Leave the command, if one runs, and then this process."""
        self.ending = True
        sys.exit(128 + signal.SIGTERM)

    def _next(self, others: set[int]) -> socket.socket | None:
        """Return the next client, or None when this process should close the card.

        others: processes that used the card before this one opened it, such as a monitor.
        """
        end = time.monotonic() + IDLE
        before: set[int] = set()
        while time.monotonic() < end and not self.ending:
            with contextlib.suppress(TimeoutError):
                client, _ = self.server.accept()
                client.settimeout(None)
                return client
            # Another program waits for the card. One that only looks at it is gone the second time.
            now = set(users()) - others - {os.getpid()}
            if now & before:
                break
            before = now
        return None

    @contextlib.contextmanager
    def _interruptible(self, client: socket.socket, started: float) -> Generator[None]:
        """Interrupt the block when the client is gone, or when a program hung, because later waits would time out too."""
        lock, over = threading.Lock(), False

        def watch() -> None:
            while not over:
                gone = select.select([client], [], [], 0.2)[0]  # a client says nothing more
                if not gone and not (
                    self.report.exists() and self.report.stat().st_mtime >= started
                ):
                    continue
                with lock:
                    if not over:
                        deadline.start("interrupt")
                        signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGINT)
                return

        watcher = threading.Thread(target=watch, name="tt-pilot", daemon=True)
        watcher.start()
        try:
            yield
        finally:
            with lock:
                over = True
            deadline.cancel("interrupt")
            watcher.join()

    def _run(  # one command from start to cleanup
        self,
        client: socket.socket,
        request: dict[str, Any],
        files: list[int],
        resident: Any,
        interpreter: Any,
    ) -> bool:
        """Run a command. Returns whether this process can run another one."""
        started, begin = time.time(), time.perf_counter()
        _send(client, {"begin": started})
        resident.begin()
        resident.watch(float(request["env"].get("TT_PILOT_HANG", hang.SECONDS)))
        with _terminal(files):
            began = self.recorder.now_ns() if self.recorder else 0
            code = 130  # an interrupt can come before the first line of the command
            with contextlib.suppress(KeyboardInterrupt), self._interruptible(client, started):
                code = interpreter.run(request)
            if self.recorder and self.recorder.enabled():
                text = json.dumps({"argv": request["argv"][:20], "code": code})
                self.recorder.span(COMMAND, began, self.recorder.now_ns(), text=text)
            ran = time.perf_counter()
            problem = hang.diagnostics(self.report, started, request["flight"])
            hung = bool(problem)
            if hung:
                code = code or 1
            else:
                try:
                    with deadline.deadline("cleanup"):
                        interpreter.clean()
                        resident.end()
                except CorruptError as error:
                    problem, code = str(error), 70
                except Exception as error:  # noqa: BLE001, any of them makes this process useless
                    problem = str(error).splitlines()[0]
        if problem:
            reason, separator, details = problem.partition("\n")
            problem = f"{reason}, so the next command gets a new process{separator}{details}"
            self.address.unlink(missing_ok=True)
        answer = {
            "code": code,
            "seconds": round(ran - begin, 2),
            "cleanup": round(time.perf_counter() - ran, 2),
            "mesh_reused": resident.stats.mesh_reused,
            "weights_reused": resident.stats.weights_reused,
            "weights_loaded": resident.stats.weights_loaded,
            "problem": problem,
        }
        print(request["argv"], answer, flush=True)  # in the log
        _send(client, answer)
        if hung:
            # Closing the mesh would wait for the hung cores. The next worker resets the card.
            os._exit(1)
        return not problem


def _receive(client: socket.socket) -> tuple[dict[str, Any], list[int]] | None:
    """Return a command and its input and outputs, or nothing when the client left before it sent one."""
    data, files, _, _ = socket.recv_fds(client, 1 << 20, 3)
    while not data.endswith(b"\n"):
        if not (more := client.recv(1 << 20)):
            for file in files:
                os.close(file)
            return None
        data += more
    return json.loads(data), files


def _send(client: socket.socket, message: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):  # the client may be gone
        client.sendall(json.dumps(message).encode() + b"\n")


@contextlib.contextmanager
def _terminal(files: list[int]) -> Generator[None]:
    """Use a client's input and output for all code of this process, native code too."""
    own = [os.dup(n) for n in range(3)]
    for n, file in enumerate(files):
        os.dup2(file, n)
        os.close(file)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for n, file in enumerate(own):
            os.dup2(file, n)
            os.close(file)


def main() -> None:
    """Serve at the socket that the command line names. `tt_pilot.warm.START` calls this."""
    Worker(Path(sys.argv[1])).serve()
