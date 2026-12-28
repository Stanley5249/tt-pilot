# Agent instructions

People inspect hardware in [Perfetto](docs/perfetto.md) and study experiments through commands, queries and results. Keep both paths usable without a dashboard or a skill. Use the same names and measurement definitions in Python, SQL, files, CLI and GUI.

- Use the [Tenstorrent skill](https://github.com/Stanley5249/tt-skills/blob/main/skills/tenstorrent/SKILL.md) for hardware access, recovery and device performance. Check flights for private data before sharing.
- Before changing execution, collection or views, read the [architecture](docs/architecture.md) and identify the constraints at risk. Preserve raw measurements and per-flight history. Never expire evidence implicitly.
- Follow [Contributing](CONTRIBUTING.md) for SQL, browser interactions and workload checks. Prefer removing a special case to adding another interface. During 0.x, drop obsolete aliases and fallbacks when replacing a design.
- Signal saved processes through [Process.signal](src/tt_pilot/process.py). A PID can be reused. Reserve `os.kill` and `os.killpg` for unreaped children.
