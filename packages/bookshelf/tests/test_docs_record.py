"""Exercise the exact documented offline commands without a shell."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def commands(page: str) -> list[list[str]]:
    marker = "<!-- offline-record -->\n```bash\n"
    assert page.count(marker) == 1
    block, end, _ = page.split(marker)[1].partition("\n```")
    assert end
    lines = [shlex.split(line) for line in block.splitlines()]
    assert [line[:2] for line in lines] == [["bookshelf", "record"], ["bookshelf", "validate"]]
    return lines


def test_record_walkthrough(tmp_path: Path) -> None:
    """Keep the example self-contained, including the recorded output."""
    shutil.copytree(ROOT / "examples/simple", tmp_path / "examples/simple")
    # Recording derives a code reference from the feedstock's Git history.
    for command in (
        ["init"],
        ["remote", "add", "origin", "https://example.org/team/example.git"],
        ["add", "examples"],
        ["-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "sample"],
    ):
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *command],
            cwd=tmp_path,
            check=True,
        )
    page = (ROOT / "docs/development.md").read_text()
    exe = Path(sys.executable).with_name("bookshelf.exe" if os.name == "nt" else "bookshelf")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOOKSHELF_")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), XDG_CACHE_HOME=str(tmp_path))
    record, validate = commands(page)
    # A typo in the displayed flags must fail before recording anything.
    invalid = [*record[1:], "--invalid-docs-option"]
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run([str(exe), *invalid], cwd=tmp_path, env=env, check=True)
    for _, *args in (record, validate):
        subprocess.run([str(exe), *args], cwd=tmp_path, env=env, check=True)
    assert (tmp_path / "example-bundle/manifest.lock").is_file()


def test_missing_walkthrough() -> None:
    """A renamed section must never silently stop running."""
    with pytest.raises(AssertionError):
        commands("")
