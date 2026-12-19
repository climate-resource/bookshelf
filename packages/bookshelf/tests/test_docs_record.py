"""Run the record and validate commands the contributor docs display, exactly as displayed.

Only the block under the marker is read, and only ``bookshelf record`` and ``bookshelf validate`` run.
Each runs as an argv list without a shell, in a temporary git workspace with an isolated home.
"""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bookshelf.publisher.bundle import Bundle

REPO_ROOT = Path(__file__).resolve().parents[3]
MARKER = "<!-- docs-record-example -->"
DISPLAYED = [
    REPO_ROOT / "docs" / "development.md",
    REPO_ROOT / "examples" / "simple" / "README.md",
]
EXAMPLE = "examples/simple"

# A globally configured core.hooksPath applies to a throwaway repository too.
_NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


def displayed_commands(markdown: str) -> list[list[str]]:
    """Return the record then validate argv from the fenced block directly under the marker."""
    lines = markdown.splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip() == MARKER]
    if len(starts) != 1:
        raise ValueError(f"expected exactly one {MARKER} marker, found {len(starts)}")
    rest = lines[starts[0] + 1 :]
    if not rest or rest[0].strip() not in {"```bash", "```console", "```shell", "```"}:
        raise ValueError(f"{MARKER} must sit directly above a fenced block")
    try:
        end = next(index for index, line in enumerate(rest[1:], start=1) if line.strip() == "```")
    except StopIteration:
        raise ValueError(f"the block under {MARKER} is never closed") from None

    commands = [shlex.split(line) for line in rest[1:end] if line.strip()]
    actions = [argv[1] if len(argv) > 1 and argv[0] == "bookshelf" else None for argv in commands]
    if actions != ["record", "validate"]:
        raise ValueError(
            "the block must hold one 'bookshelf record' then one 'bookshelf validate', "
            f"got {[shlex.join(argv) for argv in commands]}"
        )
    return commands


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *_NO_HOOKS, *args], cwd=cwd, check=True, capture_output=True)  # noqa: S607


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A clone-shaped copy of the example, because recording derives its code_ref from git."""
    root = tmp_path / "checkout"
    shutil.copytree(REPO_ROOT / EXAMPLE, root / EXAMPLE, ignore=shutil.ignore_patterns("expected"))
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "remote", "add", "origin", "https://example.com/bookshelf.git")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "one")
    return root


@pytest.fixture
def isolated_env(tmp_path: Path) -> dict[str, str]:
    """The environment minus every Bookshelf setting, with home, config and cache under ``tmp_path``."""
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("BOOKSHELF_")}
    env |= {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "BOOKSHELF_CACHE_DIR": str(tmp_path / "content-cache"),
    }
    return env


def _run(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a displayed command through the installed console script, never a shell."""
    executable = shutil.which("bookshelf", path=str(Path(sys.executable).parent))
    assert executable is not None, (
        "the bookshelf console script is not installed beside this Python"
    )
    return subprocess.run(  # noqa: S603
        [executable, *argv[1:]],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def _bundle_argument(record: list[str]) -> Path:
    return Path(record[record.index("--bundle") + 1])


@pytest.mark.parametrize("document", DISPLAYED, ids=lambda path: str(path.relative_to(REPO_ROOT)))
def test_the_displayed_commands_record_and_validate_the_example(
    document: Path, workspace: Path, isolated_env: dict[str, str]
) -> None:
    record, validate = displayed_commands(document.read_text(encoding="utf-8"))

    for argv in (record, validate):
        result = _run(argv, workspace, isolated_env)
        assert result.returncode == 0, f"{shlex.join(argv)}\n{result.stdout}{result.stderr}"

    bundle = (workspace / _bundle_argument(record)).resolve()
    assert bundle.is_relative_to(workspace)
    assert Bundle.read_validated(bundle).require_framing().published


def test_an_invalid_flag_in_the_displayed_record_fails(
    workspace: Path, isolated_env: dict[str, str]
) -> None:
    record, _ = displayed_commands(DISPLAYED[0].read_text(encoding="utf-8"))
    broken = [("--no-such-flag" if arg == "--book" else arg) for arg in record]

    result = _run(broken, workspace, isolated_env)

    assert result.returncode != 0
    assert not (workspace / _bundle_argument(record)).exists()


def test_a_missing_example_fails_the_displayed_record(
    workspace: Path, isolated_env: dict[str, str]
) -> None:
    record, _ = displayed_commands(DISPLAYED[0].read_text(encoding="utf-8"))
    shutil.rmtree(workspace / EXAMPLE)

    result = _run(record, workspace, isolated_env)

    assert result.returncode != 0


_BLOCK = (
    "```bash\n"
    "bookshelf record --recipe bookshelf.yaml --book v1.0.0\n"
    "bookshelf validate bundle\n"
    "```\n"
)


def test_the_parser_reads_the_marked_block() -> None:
    assert displayed_commands(f"intro\n\n{MARKER}\n{_BLOCK}") == [
        ["bookshelf", "record", "--recipe", "bookshelf.yaml", "--book", "v1.0.0"],
        ["bookshelf", "validate", "bundle"],
    ]


@pytest.mark.parametrize(
    ("markdown", "reason"),
    [
        pytest.param(_BLOCK, "exactly one", id="missing-marker"),
        pytest.param(f"{MARKER}\n{_BLOCK}{MARKER}\n{_BLOCK}", "exactly one", id="two-markers"),
        pytest.param(f"{MARKER}\n\n{_BLOCK}", "directly above", id="detached-marker"),
        pytest.param(f"{MARKER}\n```bash\nbookshelf record\n", "never closed", id="unclosed"),
        pytest.param(
            f"{MARKER}\n```bash\nbookshelf record\nbookshelf publish bundle\n```\n",
            "one 'bookshelf record'",
            id="other-action",
        ),
        pytest.param(
            f"{MARKER}\n```bash\nrm -rf build\nbookshelf validate bundle\n```\n",
            "one 'bookshelf record'",
            id="other-program",
        ),
        pytest.param(
            f"{MARKER}\n```bash\nbookshelf record && bookshelf validate\n```\n",
            "one 'bookshelf record'",
            id="chained",
        ),
    ],
)
def test_the_parser_refuses_anything_but_one_record_then_one_validate(
    markdown: str, reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        displayed_commands(markdown)
