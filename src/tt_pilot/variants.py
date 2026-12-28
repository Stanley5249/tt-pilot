"""Make copies of a source tree that differ by one idea each."""

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class EditError(ValueError):
    """An edit that does not fit the sources."""


@dataclass(frozen=True)
class Variant:
    """A name, and the edits that make it from the base: `FILE:OLD=>NEW`, a patch file or another checkout."""

    name: str
    edits: tuple[str, ...] = ()


def grid(edit: str, values: list[str]) -> list[Variant]:
    """One variant per value, which takes the place of `{}` in the edit."""
    if not values:
        raise EditError("--grid needs at least one value after the edit")
    if "{}" not in edit:
        raise EditError(f"{edit!r} has no {{}} for the values")
    new = edit.partition("=>")[2]
    return [Variant(new.replace("{}", v), (edit.replace("{}", v),)) for v in values]


def make(variant: Variant, base: Path, target: Path) -> str:
    """Apply edits to a copy of the benchmark's base snapshot and return the diff."""
    snapshot(base, target)
    for edit in variant.edits:
        if Path(edit).is_dir():
            shutil.rmtree(target / "src")
            snapshot(Path(edit), target)
        elif Path(edit).is_file():
            patch = Path(edit).resolve()
            done = _git("apply", "--whitespace=nowarn", str(patch), folder=target)
            if done.returncode:
                raise EditError(f"{edit}: {done.stderr.strip()}")
        else:
            _replace(edit, target)
    command = ("diff", "--no-index", "--no-color", "--no-prefix", str(base / "src"))
    diff = _git(*command, str(target / "src"), folder=target)
    if diff.returncode > 1 or diff.returncode < 0:
        raise EditError(diff.stderr.strip())
    found = diff.stdout
    # Git drops the leading slash of a path. Without the folders, the paths start with `src`.
    for path in (target, base):
        found = found.replace(f"{path}/".removeprefix("/"), "")
    return found


# The tools come from the base. A variant that held its own copy would run that old copy, which may lack options.
TOOLS = ("tt_pilot",)


def snapshot(root: Path, target: Path) -> Path:
    """Freeze the workload sources without the tools or stale bytecode."""
    # Old bytecode could win against a source that changed within the same second.
    old = shutil.ignore_patterns("__pycache__", *TOOLS)
    shutil.copytree(root / "src", target / "src", ignore=old)
    return target


def _git(*args: str, folder: Path) -> subprocess.CompletedProcess[str]:
    # Without the ceiling, git would take the folder for a part of a repository around it, and skip the patch.
    env = {"GIT_CEILING_DIRECTORIES": str(folder.parent), "PATH": "/usr/bin:/bin"}
    command = ["git", *args]
    return subprocess.run(  # noqa: S603
        command, cwd=folder, env=env, capture_output=True, text=True, check=False
    )


def _replace(edit: str, target: Path) -> None:
    """Replace a text that occurs once in a file."""
    end, colon, change = edit.partition(":")
    old, arrow, new = change.partition("=>")
    if not (colon and arrow and old):
        raise EditError(f"{edit!r} is no FILE:OLD=>NEW, patch file or checkout")
    files = [p for p in (target / "src").rglob("*") if p.is_file() and f"/{p}".endswith(f"/{end}")]
    if len(files) != 1:
        raise EditError(f"{edit}: {len(files)} files end with {end}")
    text = files[0].read_text()
    if (count := text.count(old)) != 1:
        raise EditError(f"{edit}: {end} has {old!r} {count} times")
    files[0].write_text(text.replace(old, new), newline="\n")
