"""``bookshelf record``, ``bookshelf validate``, ``bookshelf publish`` and ``bookshelf discard``.

The producer surface over :mod:`bookshelf.publisher`,
so a feedstock and a CI action drive the same implementation
rather than each writing its own Python against the library.

``record`` needs the ``publish`` extra for notebook execution
and guards for it up front.
``validate`` and ``publish`` need nothing beyond the core install,
and ``validate`` opens no socket at all.

``discard`` is the other half of a publish that failed:
a draft edition is allocated before validation runs,
so an abandoned attempt leaves an edition behind until it is deleted.
"""

import importlib.util
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import typer
import yaml

from bookshelf._cli._address import Address, parse_address
from bookshelf._cli._runtime import (
    EXIT_INVALID_BUNDLE,
    EXIT_NOT_FOUND,
    EXIT_UNEXPECTED,
    EXIT_USAGE,
    CliError,
    base_url,
    command_errors,
    emit_payload,
)
from bookshelf._core.client import BookshelfClient
from bookshelf._core.errors import BookshelfError
from bookshelf._facade import Bookshelf
from bookshelf._generated import models
from bookshelf._produce.uploads import DEFAULT_UPLOAD_WORKERS
from bookshelf.publisher import (
    Bundle,
    RecordRecipe,
    RecordRefusedError,
    load_record_recipe,
    parse_parameters,
    publish_bundle,
    run_record,
)
from bookshelf.publisher.bundle import InvalidBundleError
from bookshelf.publisher.recipe import available_versions

_RECORD_REQUIREMENTS = ("nbformat", "nbconvert")
_PAGE_SIZE = 100
# run_record's summary is Python API, so the CLI renames its counts to match validate and publish.
_RECORD_KEYS = {"resources": "resource_count", "book_entries": "entry_count"}
_MAX_PAGES = 1000


def _require_publish_extra() -> None:
    """Refuse to record when the notebook capture dependencies are absent.

    ``find_spec`` rather than an import,
    so a broken dependency of the renderer surfaces as itself
    rather than as a missing extra.
    """
    missing = [name for name in _RECORD_REQUIREMENTS if importlib.util.find_spec(name) is None]
    if missing:
        raise CliError(
            f"record needs {' and '.join(missing)}, which the publish extra provides. "
            "Run 'uv sync --extra publish', or install 'bookshelf[publish]'.",
            exit_code=EXIT_USAGE,
        )


def _load_recipe(path: Path) -> RecordRecipe:
    """Load the record recipe, treating an unreadable or malformed one as a usage error."""
    try:
        return load_record_recipe(path)
    except (OSError, yaml.YAMLError, BookshelfError) as exc:
        unreadable = isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)
        remedy = (
            "Run 'bookshelf record --recipe PATH' to point at a different one."
            if unreadable
            else "Fix the recipe and run the command again."
        )
        raise CliError(
            f"cannot read the recipe at {path}: {exc}. {remedy}", exit_code=EXIT_USAGE
        ) from exc


def _resolve_version(book: str | None, legacy: str | None, loaded: RecordRecipe) -> str:
    """Resolve which version to build, naming the ones the recipe declares either way.

    ``--book`` is required rather than defaulted,
    because a default in the recipe would be a second place a version is stated.
    Both the omitted case and the unknown case list the versions,
    so the message is the answer rather than a prompt to go and read the recipe.
    """
    if book is not None and legacy is not None and book != legacy:
        raise CliError(
            f"--book {book!r} and --version {legacy!r} disagree. Pass --book alone.",
            exit_code=EXIT_USAGE,
        )
    version = book if book is not None else legacy
    if version is None:
        raise CliError(
            f"record needs --book naming the version to build. "
            f"{available_versions(loaded.versions)}",
            exit_code=EXIT_USAGE,
        )
    try:
        loaded.resolve(version)
    except BookshelfError as exc:
        raise CliError(str(exc), exit_code=EXIT_USAGE) from exc
    return version


def _resolve_build(build: Path | None, loaded: RecordRecipe, recipe: Path) -> Path:
    """Resolve which build file to execute, naming the fix for each caller mistake.

    ``run_record`` repeats these checks and raises the base ``BookshelfError`` for them,
    which the exit table maps to an unexpected failure.
    A caller's typo is not an unexpected failure,
    so the resolution happens here and ``run_record`` receives a path it has already accepted.
    """
    selected = build or loaded.build.notebook
    if selected is None:
        raise CliError(
            f"no build file given and {recipe} sets no notebook. "
            "Run 'bookshelf record BUILD', or set 'notebook:' under 'build:' in the recipe.",
            exit_code=EXIT_USAGE,
        )

    resolved = (selected if selected.is_absolute() else Path.cwd() / selected).resolve()
    if resolved.suffix.lower() != ".py":
        raise CliError(
            f"record needs a standalone Jupytext .py build file, got {resolved}. "
            "Run 'bookshelf record BUILD' naming the .py file.",
            exit_code=EXIT_USAGE,
        )
    if not resolved.is_file():
        raise CliError(
            f"build file not found: {resolved}. "
            "Run 'bookshelf record BUILD' naming a file that exists.",
            exit_code=EXIT_USAGE,
        )
    return resolved


@contextmanager
def _bundle_errors(root: Path) -> Generator[None]:
    """Map a bundle that refuses itself, and one that will not load, onto the invalid-bundle code.

    A malformed manifest is a distinct outcome from a crash,
    so a caller can branch on it.
    A directory that is not there at all is a usage error instead, because no bundle was given.
    """
    if not root.is_dir():
        raise CliError(
            f"no bundle directory at {root}. "
            "Name the directory 'bookshelf record' wrote, or run that to build one.",
            exit_code=EXIT_USAGE,
        )
    try:
        yield
    except InvalidBundleError as exc:
        raise CliError(f"{exc}. {exc.remedy}", exit_code=EXIT_INVALID_BUNDLE) from exc
    except (OSError, ValueError) as exc:
        raise CliError(
            f"cannot read a bundle at {root}: {exc}. Run 'bookshelf record' to build one.",
            exit_code=EXIT_INVALID_BUNDLE,
        ) from exc


def record(
    build: Path | None = typer.Argument(
        None,
        help="Standalone Jupytext build file. Defaults to the recipe's notebook.",
    ),
    recipe: Path = typer.Option(
        Path("bookshelf.yaml"), "--recipe", help="Sectioned Bookshelf recipe."
    ),
    bundle: Path = typer.Option(Path("bundle"), "--bundle", help="Bundle directory to write."),
    book: str | None = typer.Option(
        None,
        "--book",
        metavar="VERSION",
        help="Required. Version to build, naming a book under 'books:' in the recipe.",
    ),
    legacy_version: str | None = typer.Option(
        None, "--version", hidden=True, help="Old spelling of --book."
    ),
    parameter: list[str] = typer.Option(
        [],
        "--parameter",
        "-p",
        metavar="KEY=VALUE",
        help="Value for a top-level assignment in the build file, read as YAML. Repeatable.",
    ),
    force: bool = typer.Option(False, "--force", help="Replace an existing bundle directory."),
    json_output: bool = typer.Option(False, "--json", help="Emit the summary as JSON."),
) -> None:
    """Execute a build file and record it into a reviewable bundle."""
    with command_errors():
        _require_publish_extra()
        if bundle.exists() and not force:
            raise CliError(
                f"{bundle} already exists. "
                f"Run 'bookshelf record --force --bundle {bundle}' to replace it.",
                exit_code=EXIT_USAGE,
            )
        # Load the recipe here, even when BUILD is given.
        # run_record loads it either way, so a malformed one must fail here rather than there.
        loaded = _load_recipe(recipe)
        selected = _resolve_version(book, legacy_version, loaded)
        resolved_build = _resolve_build(build, loaded, recipe)
        try:
            summary = run_record(
                build_path=resolved_build,
                recipe_path=recipe,
                bundle_path=bundle,
                version=selected,
                parameters=parse_parameters(parameter),
            )
        except RecordRefusedError as exc:
            # A refusal is the caller's to fix, where the base error would read as a crash.
            raise CliError(str(exc), exit_code=EXIT_USAGE) from exc
        emit_payload(
            {_RECORD_KEYS.get(key, key): value for key, value in summary.items()},
            json_output=json_output,
        )


def validate(
    bundle: Path = typer.Argument(Path("bundle"), help="Bundle directory to validate."),
    json_output: bool = typer.Option(False, "--json", help="Emit the summary as JSON."),
) -> None:
    """Assert a recorded bundle is a replayable published book."""
    with command_errors():
        with _bundle_errors(bundle):
            loaded = Bundle.read_validated(bundle)
            framing = loaded.require_framing()
        summary = {
            "bundle_path": str(bundle.resolve()),
            "resource_count": len(loaded.manifest.resources),
            "entry_count": len(framing.entries),
            "placements": [
                {"name": entry.name, "tracking_id": str(entry.tracking_id), "source": entry.source}
                for entry in framing.entries
                if entry.is_placement
            ],
            "published": framing.published,
            "processing": [
                {"code_ref": code_ref, "config_hash": config_hash}
                for code_ref, config_hash in framing.processing or ()
            ],
        }
        emit_payload(summary, json_output=json_output)


def publish(
    bundle: Path = typer.Argument(Path("bundle"), help="Bundle directory to replay."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would be sent without sending it. Resolves no edition.",
    ),
    upload_workers: int = typer.Option(
        DEFAULT_UPLOAD_WORKERS,
        "--upload-workers",
        min=1,
        help="Most files to upload at once. Each is held in memory while it uploads.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit the summary as JSON."),
) -> None:
    """Replay a recorded bundle to publish it, converging on one edition."""
    # Credentials resolve through the usual chain, so there is no token flag
    # to leave a secret in a process list or a CI log.
    with command_errors():
        # Publishing asks only for the framing,
        # because a bundle recorded as a draft replays as a draft.
        with _bundle_errors(bundle):
            loaded = Bundle.read(bundle)
            framing = loaded.require_framing()

        with Bookshelf(base_url()) as client:
            outcome = publish_bundle(loaded, client, dry_run=dry_run, upload_workers=upload_workers)

        summary = {
            "outcome": outcome.kind,
            "volume": framing.volume,
            "version": framing.version,
            "edition": outcome.edition,
            "resource_count": outcome.resource_count,
            "dedupe_hits": outcome.dedupe_hits,
            "converged": outcome.converged,
        }
        emit_payload(summary, json_output=json_output)


def discard(
    address: str = typer.Argument(help="Draft edition to discard, as volume@version_eNNN."),
    json_output: bool = typer.Option(False, "--json", help="Emit the outcome as JSON."),
) -> None:
    """Delete a draft edition, so a publish that failed validation leaves no debris.

    Only a draft can be discarded.
    A published book is protected by the API, and the CLI refuses one before it asks.
    """
    with command_errors():
        parsed = parse_address(address)
        if parsed.entry is not None:
            raise CliError(
                f"discard takes a book, not an entry within one, and {address!r} names an entry. "
                f"Run 'bookshelf discard {parsed.volume}@{parsed.version}_eNNN'.",
                exit_code=EXIT_USAGE,
            )
        if parsed.version is None or parsed.edition is None:
            raise CliError(
                f"discard needs an exact edition, and {address!r} does not name one. "
                f"Run 'bookshelf show {parsed.volume}' to see the editions, then "
                f"'bookshelf discard {parsed.volume}@VERSION_eNNN'.",
                exit_code=EXIT_USAGE,
            )
        with BookshelfClient(base_url()) as client:
            book = _resolve_draft(client, parsed)
            client.delete_book(book.id)
        emit_payload(
            {"outcome": "discarded", "book_id": book.id, "address": str(parsed)},
            json_output=json_output,
        )


def _resolve_draft(client: BookshelfClient, parsed: Address) -> models.BookListItem:
    """Resolve an address to the one draft book it names, refusing a published one.

    The listing is paged,
    so an edition past the first page is walked to rather than reported as absent.
    """
    match: models.BookListItem | None = None
    for page in range(_MAX_PAGES):
        books = client.list_books(
            volume=parsed.volume,
            version=parsed.version,
            limit=_PAGE_SIZE,
            offset=page * _PAGE_SIZE,
        )
        match = next((item for item in books.items if item.edition == parsed.edition), None)
        if match is not None or not books.has_more:
            break
    else:
        raise CliError(
            f"{parsed} lookup exceeded the pagination safety cap.",
            exit_code=EXIT_UNEXPECTED,
        )
    if match is None:
        raise CliError(
            f"{parsed} does not resolve to a book. "
            f"Run 'bookshelf show {parsed.volume}' to see what is there.",
            exit_code=EXIT_NOT_FOUND,
        )
    if match.status != models.BookStatus.draft:
        raise CliError(
            f"{parsed} is {match.status}, and only a draft can be discarded. "
            "Publish a corrected edition instead.",
            exit_code=EXIT_USAGE,
        )
    return match


__all__ = ["discard", "publish", "record", "validate"]
