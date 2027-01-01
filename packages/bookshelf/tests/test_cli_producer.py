"""Tests for ``bookshelf record``, ``bookshelf validate`` and ``bookshelf publish``."""

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from bookshelf._cli import app, producer
from bookshelf._cli._runtime import (
    EXIT_INVALID_BUNDLE,
    EXIT_NETWORK,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_USAGE,
)
from bookshelf._core.client import BookshelfClient
from bookshelf._produce.provenance import canonical_config_hash, derive_activity_id
from bookshelf.publisher.bundle import Bundle, BundleActivity, resource_filename
from bookshelf.publisher.publish import PublishOutcome
from tests import _core_payloads as payloads
from tests.conftest import BundleFactory

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
UNREACHABLE_API = "http://127.0.0.1:9"
runner = CliRunner()


VERSION = "v1.0.0"


def _recipe(path: Path, *, notebook: str | None = "build.py") -> Path:
    """Write a minimal valid record recipe, optionally without a notebook."""
    lines = ["volume:", "  name: example"]
    if notebook is not None:
        lines.extend(["build:", f"  notebook: {notebook}"])
    lines.extend(["books:", f'  - version: "{VERSION}"', "    license: MIT"])
    path.write_text("\n".join(lines) + "\n")
    return path


def _payload(output: str) -> dict[str, Any]:
    return json.loads(output)  # type: ignore[no-any-return]


def _plain(text: str) -> str:
    """Strip ANSI styling, which typer emits for its own usage errors under CI."""
    return _ANSI.sub("", text)


def test_validate_reports_the_bundle_summary(make_bundle: BundleFactory) -> None:
    bundle = make_bundle(entries=2)

    result = runner.invoke(app, ["validate", str(bundle.root), "--json"])

    assert result.exit_code == EXIT_OK
    assert _payload(result.stdout) == {
        "bundle_path": str(bundle.root.resolve()),
        "resource_count": 2,
        "entry_count": 2,
        "placements": [],
        "published": True,
        "processing": [],
    }


def test_validate_human_output_names_every_field(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()

    result = runner.invoke(app, ["validate", str(bundle.root)])

    assert result.exit_code == EXIT_OK
    for label in ("Bundle path", "Resource count", "Entry count", "Published", "Processing"):
        assert label in result.stdout


def test_validate_defaults_to_the_bundle_directory(
    tmp_path: Path, make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_bundle()
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["validate", "--json"])

    assert result.exit_code == EXIT_OK
    assert _payload(result.stdout)["bundle_path"] == str((tmp_path / "bundle").resolve())


def test_validate_reports_processing_as_named_pairs(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()
    code_ref = "https://github.com/example/lab.git@" + "a" * 40
    config_hash = canonical_config_hash({})
    bundle.set_activity(
        BundleActivity(
            activity_id=derive_activity_id(
                kind="run", code_ref=code_ref, config_hash=config_hash, parameters={}
            ),
            kind="run",
            code_ref=code_ref,
            config_hash=config_hash,
        )
    )
    bundle.require_framing().processing = [(code_ref, config_hash)]
    bundle.write()

    as_json = runner.invoke(app, ["validate", str(bundle.root), "--json"])
    as_text = runner.invoke(app, ["validate", str(bundle.root)])

    assert _payload(as_json.stdout)["processing"] == [
        {"code_ref": code_ref, "config_hash": config_hash}
    ]
    assert "['" not in as_text.stdout
    assert f"Config hash {config_hash}" in " ".join(as_text.stdout.split())


def test_validate_names_the_upgrade_for_a_newer_major(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "manifest.lock").write_text("schema_version: '4.0'\nresources: []\n")

    result = runner.invoke(app, ["validate", str(root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE
    stderr = _plain(result.stderr)
    assert "Upgrade bookshelf to read it." in stderr
    assert ".." not in stderr
    assert "bookshelf record" not in stderr


def test_validate_renders_a_refused_bundle_with_its_remedy(make_bundle: BundleFactory) -> None:
    """The bundle names the invariant, and the CLI adds the exit code and the fix."""
    bundle = make_bundle(published=False)

    result = runner.invoke(app, ["validate", str(bundle.root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE
    assert "does not record a publish operation" in _plain(result.stderr)
    assert "bookshelf record" in _plain(result.stderr)


@pytest.mark.parametrize("owner", ["book", "resource"])
def test_validate_refuses_a_citation_over_the_contract_limit(
    make_bundle: BundleFactory, owner: str
) -> None:
    bundle = make_bundle()
    citation = "x" * 2001
    if owner == "book":
        bundle.require_framing().discovery = {"citation": citation}
        subject = "book 'v1.0.0'"
    else:
        bundle.manifest.resources[0].citation = citation
        subject = "resource 'entry-0'"
    bundle.write()

    result = runner.invoke(app, ["validate", str(bundle.root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE
    message = " ".join(_plain(result.stderr).split())
    assert subject in message
    assert "citation" in message
    assert "at most 2000 characters" in message
    assert "bookshelf record" in message


def test_validate_accepts_book_and_resource_citations_at_the_limit(
    make_bundle: BundleFactory,
) -> None:
    bundle = make_bundle()
    citation = "é" * 2000
    bundle.require_framing().discovery = {"citation": citation}
    bundle.manifest.resources[0].citation = citation
    bundle.write()

    result = runner.invoke(app, ["validate", str(bundle.root)])

    assert result.exit_code == EXIT_OK


def test_validate_reports_absent_resource_bytes_as_an_invalid_bundle(
    make_bundle: BundleFactory,
) -> None:
    """A manifest record whose byte file is gone exits 7 rather than raising through."""
    bundle = make_bundle()
    resource = bundle.manifest.resources[0]
    (bundle.resources_dir / resource_filename(resource.hash, resource.type)).unlink()

    result = runner.invoke(app, ["validate", str(bundle.root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE
    assert "has no bytes in the bundle" in _plain(result.stderr)


def test_validate_reports_a_crafted_hash_as_an_invalid_bundle(make_bundle: BundleFactory) -> None:
    """The manifest read fine, so the refusal must not be rendered as an unreadable bundle."""
    bundle = make_bundle()
    bundle.manifest.resources[0].hash = "sha256:../../etc/passwd"
    bundle.write()

    result = runner.invoke(app, ["validate", str(bundle.root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE
    assert "non-canonical hash" in _plain(result.stderr)
    assert "cannot read a bundle" not in _plain(result.stderr)


@pytest.mark.parametrize("command", ["validate", "publish"])
def test_a_missing_bundle_directory_is_a_usage_error(tmp_path: Path, command: str) -> None:
    result = runner.invoke(app, [command, str(tmp_path / "absent")])

    assert result.exit_code == EXIT_USAGE
    assert "no bundle directory at" in _plain(result.stderr)


def test_record_accepts_the_old_version_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        "bookshelf._cli.producer.run_record", lambda **kwargs: seen.update(kwargs) or {}
    )
    args = _record_args(tmp_path, "--bundle", str(tmp_path / "bundle"))
    args[args.index("--book")] = "--version"

    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_OK, result.output
    assert seen["version"] == VERSION


def test_record_refuses_a_book_and_version_that_disagree(tmp_path: Path) -> None:
    args = _record_args(tmp_path, "--version", "v9.9.9")

    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_USAGE
    assert "disagree" in _plain(result.stderr)


def test_record_help_hides_the_old_version_flag() -> None:
    result = runner.invoke(app, ["record", "--help"])

    assert "--book" in _plain(result.stdout)
    assert "--version" not in _plain(result.stdout)


def test_validate_rejects_a_malformed_manifest(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "manifest.lock").write_text("schema_version: 99.0.0\n")

    result = runner.invoke(app, ["validate", str(root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE


def test_validate_opens_no_socket(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = make_bundle()
    monkeypatch.setenv("BOOKSHELF_URL", UNREACHABLE_API)

    result = runner.invoke(app, ["validate", str(bundle.root), "--json"])

    assert result.exit_code == EXIT_OK


def test_validate_runs_without_the_publish_extra(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = make_bundle()
    monkeypatch.setattr("bookshelf._cli.producer.importlib.util.find_spec", lambda _: None)

    result = runner.invoke(app, ["validate", str(bundle.root), "--json"])

    assert result.exit_code == EXIT_OK


def test_record_refuses_an_existing_bundle_without_force(tmp_path: Path) -> None:
    existing = tmp_path / "bundle"
    existing.mkdir()

    result = runner.invoke(
        app,
        ["record", "--recipe", str(tmp_path / "bookshelf.yaml"), "--bundle", str(existing)],
    )

    assert result.exit_code == EXIT_USAGE
    assert "already exists" in _plain(result.stderr)
    assert "--force" in _plain(result.stderr)


def _record_args(tmp_path: Path, *extra: str) -> list[str]:
    recipe = _recipe(tmp_path / "bookshelf.yaml")
    build = tmp_path / "build.py"
    build.write_text("x = 1\n")
    return ["record", str(build), "--recipe", str(recipe), "--book", VERSION, *extra]


def test_record_force_refuses_a_directory_that_is_not_a_bundle(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "raw.csv").write_text("a,b\n")

    result = runner.invoke(app, _record_args(tmp_path, "--bundle", str(inputs), "--force"))

    assert result.exit_code == EXIT_USAGE
    assert "not a bundle" in _plain(result.stderr)
    assert (inputs / "raw.csv").read_text() == "a,b\n"


@pytest.mark.parametrize("parameter", ["x=[1,2", "x=2024-01-01", "a-b=1", "y=1"])
def test_record_reports_an_unusable_parameter_as_usage(tmp_path: Path, parameter: str) -> None:
    result = runner.invoke(
        app, _record_args(tmp_path, "--bundle", str(tmp_path / "bundle"), "-p", parameter)
    )

    assert result.exit_code == EXIT_USAGE, result.output
    assert not (tmp_path / "bundle").exists()


def test_record_names_the_fix_when_no_build_file_resolves(tmp_path: Path) -> None:
    recipe = _recipe(tmp_path / "bookshelf.yaml", notebook=None)

    result = runner.invoke(
        app,
        [
            "record",
            "--recipe",
            str(recipe),
            "--bundle",
            str(tmp_path / "bundle"),
            "--book",
            VERSION,
        ],
    )

    assert result.exit_code == EXIT_USAGE
    assert "sets no notebook" in _plain(result.stderr)
    assert "bookshelf record BUILD" in _plain(result.stderr)


def test_record_names_the_fix_when_the_build_file_is_absent(tmp_path: Path) -> None:
    recipe = _recipe(tmp_path / "bookshelf.yaml")

    result = runner.invoke(
        app,
        [
            "record",
            str(tmp_path / "absent.py"),
            "--recipe",
            str(recipe),
            "--bundle",
            str(tmp_path / "bundle"),
            "--book",
            VERSION,
        ],
    )

    assert result.exit_code == EXIT_USAGE
    assert "build file not found" in _plain(result.stderr)


def test_record_names_the_fix_when_the_build_file_is_not_python(tmp_path: Path) -> None:
    recipe = _recipe(tmp_path / "bookshelf.yaml")
    notebook = tmp_path / "build.ipynb"
    notebook.write_text("{}")

    result = runner.invoke(
        app,
        [
            "record",
            str(notebook),
            "--recipe",
            str(recipe),
            "--bundle",
            str(tmp_path / "bundle"),
            "--book",
            VERSION,
        ],
    )

    assert result.exit_code == EXIT_USAGE
    assert "standalone Jupytext .py build file" in _plain(result.stderr)


def test_record_names_the_fix_when_the_recipe_is_missing(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "record",
            "--recipe",
            str(tmp_path / "absent.yaml"),
            "--bundle",
            str(tmp_path / "bundle"),
        ],
    )

    assert result.exit_code == EXIT_USAGE
    assert "cannot read the recipe" in _plain(result.stderr)
    assert "--recipe" in _plain(result.stderr)


def test_record_names_the_fix_when_the_recipe_is_malformed(tmp_path: Path) -> None:
    recipe = tmp_path / "bookshelf.yaml"
    recipe.write_text("volume:\n  name: example\n  surplus: 1\n")

    result = runner.invoke(
        app, ["record", "--recipe", str(recipe), "--bundle", str(tmp_path / "bundle")]
    )

    assert result.exit_code == EXIT_USAGE
    assert "volume.surplus is not a recipe key" in _plain(result.stderr)


def test_a_recipe_refused_for_its_content_is_not_blamed_on_its_path(tmp_path: Path) -> None:
    recipe = tmp_path / "bookshelf.yaml"
    recipe.write_text(
        'volume:\n  name: example\nbooks:\n  - version: "v1.0_e001"\n    license: MIT\n'
    )

    result = runner.invoke(
        app, ["record", "--recipe", str(recipe), "--bundle", str(tmp_path / "bundle")]
    )

    stderr = " ".join(_plain(result.stderr).split())
    assert result.exit_code == EXIT_USAGE
    assert "_e" in stderr
    assert "different one" not in stderr


def test_record_points_a_flat_recipe_at_the_shape_that_replaced_it(tmp_path: Path) -> None:
    """The removed form is the one a feedstock author is most likely to still be holding."""
    recipe = tmp_path / "bookshelf.yaml"
    recipe.write_text("collection: example\nlicense: MIT\nnotebook: build.py\n")

    result = runner.invoke(
        app, ["record", "--recipe", str(recipe), "--bundle", str(tmp_path / "bundle")]
    )

    assert result.exit_code == EXIT_USAGE
    assert "removed flat recipe form" in _plain(result.stderr)


def test_record_validates_the_recipe_even_when_a_build_file_is_given(tmp_path: Path) -> None:
    """An explicit build file must not skip recipe validation, which run_record would fail on."""
    build = tmp_path / "build.py"
    build.write_text("x = 1\n")
    recipe = tmp_path / "bookshelf.yaml"
    recipe.write_text("volume:\n  name: example\n  surplus: 1\n")

    result = runner.invoke(
        app,
        [
            "record",
            str(build),
            "--recipe",
            str(recipe),
            "--bundle",
            str(tmp_path / "bundle"),
            "--book",
            VERSION,
        ],
    )

    assert result.exit_code == EXIT_USAGE


def test_record_without_a_version_names_the_versions_the_recipe_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no default version, so the message lists them rather than sending the caller away."""
    _recipe(tmp_path / "bookshelf.yaml")
    (tmp_path / "build.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["record", "--bundle", str(tmp_path / "bundle")])

    assert result.exit_code == EXIT_USAGE
    assert "--book" in _plain(result.stderr)
    assert f"'{VERSION}'" in _plain(result.stderr)


def test_record_with_an_unknown_version_names_the_versions_the_recipe_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recipe(tmp_path / "bookshelf.yaml")
    (tmp_path / "build.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app, ["record", "--bundle", str(tmp_path / "bundle"), "--book", "v9.9.9"]
    )

    assert result.exit_code == EXIT_USAGE
    assert "no book for version 'v9.9.9'" in _plain(result.stderr)
    assert f"'{VERSION}'" in _plain(result.stderr)


def test_record_reports_a_missing_publish_extra_as_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bookshelf._cli.producer.importlib.util.find_spec", lambda _: None)

    result = runner.invoke(app, ["record", "--bundle", str(tmp_path / "bundle")])

    assert result.exit_code == EXIT_USAGE
    assert "bookshelf[publish]" in _plain(result.stderr)


def test_record_gates_only_on_what_the_capture_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    """A library the capture never imports must not stand between a producer and a record."""
    monkeypatch.setattr(
        "bookshelf._cli.producer.importlib.util.find_spec",
        lambda name: None if name == "papermill" else object(),
    )

    producer._require_publish_extra()


def test_record_passes_parameters_and_paths_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_run_record(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {
            "bundle_path": str(kwargs["bundle_path"]),
            "manifest_path": str(kwargs["bundle_path"] / "manifest.lock"),
            "resources": 1,
            "book_entries": 1,
            "published": True,
        }

    monkeypatch.setattr("bookshelf._cli.producer.run_record", fake_run_record)
    recipe = _recipe(tmp_path / "bookshelf.yaml")
    build = tmp_path / "build.py"
    build.write_text("x = 1\n")

    result = runner.invoke(
        app,
        [
            "record",
            str(build),
            "--recipe",
            str(recipe),
            "--bundle",
            str(tmp_path / "bundle"),
            "--book",
            VERSION,
            "-p",
            "tag=v5.0",
            "-p",
            "revision=5.0",
            "-p",
            "strict=true",
            "--json",
        ],
    )

    assert result.exit_code == EXIT_OK
    # The CLI resolves the build path, so run_record is handed one it has already accepted.
    assert seen["build_path"] == build.resolve()
    assert seen["recipe_path"] == recipe
    assert seen["version"] == VERSION
    # Values are YAML scalars, so a bare 5.0 arrives as a float and not a string.
    # The version is not among them, because it is not a build parameter.
    assert seen["parameters"] == {"tag": "v5.0", "revision": 5.0, "strict": True}
    assert _payload(result.stdout)["resource_count"] == 1


def test_record_resolves_the_build_file_from_the_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Omitting BUILD falls back to the recipe's notebook, which is how a bare record runs."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        "bookshelf._cli.producer.run_record", lambda **kwargs: seen.update(kwargs) or {}
    )
    _recipe(tmp_path / "bookshelf.yaml")
    (tmp_path / "build.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app, ["record", "--bundle", str(tmp_path / "bundle"), "--book", VERSION, "--json"]
    )

    assert result.exit_code == EXIT_OK
    assert seen["build_path"] == (tmp_path / "build.py").resolve()


def test_record_rejects_a_malformed_parameter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bookshelf._cli.producer.run_record", lambda **_: {})
    recipe = _recipe(tmp_path / "bookshelf.yaml")
    (tmp_path / "build.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        [
            "record",
            "--recipe",
            str(recipe),
            "--bundle",
            str(tmp_path / "bundle"),
            "--book",
            VERSION,
            "-p",
            "nonsense",
        ],
    )

    assert result.exit_code == EXIT_USAGE
    assert "expected key=value" in _plain(result.stderr)


def _patch_discard(
    monkeypatch: pytest.MonkeyPatch, *, status: str = "draft", edition: int = 1
) -> list[httpx.Request]:
    """Route ``discard`` at a mock transport that lists one book and accepts the deletion."""
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "items": [payloads.book_list_item(status=status, edition=edition)],
                "total": 1,
                "limit": 1000,
                "offset": 0,
                "has_more": False,
            },
        )

    monkeypatch.setattr(
        "bookshelf._cli.producer.BookshelfClient",
        lambda url: BookshelfClient(url, auth=None, transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setenv("BOOKSHELF_URL", "https://bookshelf.test")
    return recorded


def test_discard_deletes_the_draft_edition(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _patch_discard(monkeypatch)

    result = runner.invoke(app, ["discard", "example@v1.0.0_e001", "--json"])

    assert result.exit_code == EXIT_OK
    assert _payload(result.stdout) == {
        "outcome": "discarded",
        "book_id": "b1",
        "address": "example@v1.0.0_e001",
    }
    assert [(request.method, request.url.path) for request in recorded] == [
        ("GET", "/v1/books"),
        ("DELETE", "/v1/books/b1"),
    ]


def test_discard_walks_past_the_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """An edition beyond the first page must be deleted, not reported as absent."""
    seen_offsets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(204)
        offset = request.url.params.get("offset", "0")
        seen_offsets.append(offset)
        first_page = offset == "0"
        return httpx.Response(
            200,
            json={
                "items": [payloads.book_list_item(edition=9 if first_page else 1)],
                "total": 2,
                "limit": 100,
                "offset": int(offset),
                "has_more": first_page,
            },
        )

    monkeypatch.setattr(
        "bookshelf._cli.producer.BookshelfClient",
        lambda url: BookshelfClient(url, auth=None, transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setenv("BOOKSHELF_URL", "https://bookshelf.test")

    result = runner.invoke(app, ["discard", "example@v1.0.0_e001", "--json"])

    assert result.exit_code == EXIT_OK
    assert seen_offsets == ["0", "100"]
    assert _payload(result.stdout)["book_id"] == "b1"


def test_discard_refuses_a_published_edition_before_asking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _patch_discard(monkeypatch, status="published")

    result = runner.invoke(app, ["discard", "example@v1.0.0_e001"])

    assert result.exit_code == EXIT_USAGE
    assert "only a draft can be discarded" in _plain(result.stderr)
    assert [request.method for request in recorded] == ["GET"]


def test_discard_reports_an_edition_that_is_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_discard(monkeypatch, edition=2)

    result = runner.invoke(app, ["discard", "example@v1.0.0_e001"])

    assert result.exit_code == EXIT_NOT_FOUND
    assert "does not resolve to a book" in _plain(result.stderr)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("example", "needs an exact edition"),
        ("example@v1.0.0", "needs an exact edition"),
        ("example@v1.0.0_e001/by_country", "not an entry within one"),
    ],
)
def test_discard_rejects_an_address_that_is_not_one_edition(
    address: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _patch_discard(monkeypatch)

    result = runner.invoke(app, ["discard", address])

    assert result.exit_code == EXIT_USAGE
    assert expected in _plain(result.stderr)
    assert recorded == []


def _patch_publish(
    monkeypatch: pytest.MonkeyPatch, outcome: PublishOutcome
) -> list[tuple[Bundle, bool, int]]:
    """Answer the publisher with ``outcome``, recording the bundle, flag and worker count passed."""
    calls: list[tuple[Bundle, bool, int]] = []

    def fake_publish(
        bundle: Bundle, _client: Any, *, dry_run: bool = False, upload_workers: int = 0
    ) -> PublishOutcome:
        calls.append((bundle, dry_run, upload_workers))
        return outcome

    # The command still builds a real client around the stubbed publisher,
    # so point it somewhere that is not the production deployment.
    monkeypatch.setenv("BOOKSHELF_URL", UNREACHABLE_API)
    monkeypatch.setattr("bookshelf._cli.producer.publish_bundle", fake_publish)
    return calls


def test_publish_passes_the_upload_worker_limit(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = PublishOutcome(
        kind="published", edition=1, resource_count=1, dedupe_hits=0, converged=False
    )
    calls = _patch_publish(monkeypatch, outcome)

    result = runner.invoke(app, ["publish", str(make_bundle().root), "--upload-workers", "2"])

    assert result.exit_code == EXIT_OK
    assert [workers for _bundle, _dry_run, workers in calls] == [2]
    refused = runner.invoke(app, ["publish", str(make_bundle().root), "--upload-workers", "0"])
    assert refused.exit_code != EXIT_OK


def test_publish_renders_the_outcome(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = make_bundle()
    outcome = PublishOutcome(
        kind="published", edition=2, resource_count=1, dedupe_hits=1, converged=False
    )
    calls = _patch_publish(monkeypatch, outcome)

    result = runner.invoke(app, ["publish", str(bundle.root), "--json"])

    assert result.exit_code == EXIT_OK
    summary = _payload(result.stdout)
    assert summary["outcome"] == "published"
    assert summary["volume"] == "example"
    assert summary["version"] == "v1.0.0"
    assert summary["edition"] == 2
    assert summary["resource_count"] == 1
    assert summary["dedupe_hits"] == 1
    assert summary["converged"] is False
    assert [dry_run for _bundle_arg, dry_run, _workers in calls] == [False]


def test_publish_renders_a_no_op(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = make_bundle()
    _patch_publish(
        monkeypatch,
        PublishOutcome(kind="no-op", edition=3, resource_count=0, dedupe_hits=0, converged=True),
    )

    result = runner.invoke(app, ["publish", str(bundle.root), "--json"])

    assert result.exit_code == EXIT_OK
    summary = _payload(result.stdout)
    assert summary["outcome"] == "no-op"
    assert summary["edition"] == 3
    assert summary["resource_count"] == 0
    assert summary["converged"] is True


def test_publish_dry_run_asks_the_publisher_not_to_write(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = make_bundle()
    calls = _patch_publish(
        monkeypatch,
        PublishOutcome(
            kind="would-publish", edition=None, resource_count=1, dedupe_hits=0, converged=False
        ),
    )

    result = runner.invoke(app, ["publish", str(bundle.root), "--dry-run", "--json"])

    assert result.exit_code == EXIT_OK
    summary = _payload(result.stdout)
    assert summary["outcome"] == "would-publish"
    assert summary["edition"] is None
    assert [dry_run for _bundle_arg, dry_run, _workers in calls] == [True]


def test_publish_rejects_a_token_flag(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()

    result = runner.invoke(app, ["publish", str(bundle.root), "--token", "secret"])

    assert result.exit_code == EXIT_USAGE
    assert "--token" in _plain(result.stderr)


def test_publish_rejects_an_invalid_bundle_before_reaching_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOKSHELF_URL", UNREACHABLE_API)
    root = tmp_path / "bundle"
    Bundle(root).write()

    result = runner.invoke(app, ["publish", str(root)])

    assert result.exit_code == EXIT_INVALID_BUNDLE


def test_publish_uses_the_network_exit_code_when_the_api_is_unreachable(
    make_bundle: BundleFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = make_bundle()
    monkeypatch.setenv("BOOKSHELF_URL", UNREACHABLE_API)

    result = runner.invoke(app, ["publish", str(bundle.root)])

    assert result.exit_code == EXIT_NETWORK


def test_record_reports_a_duplicate_resource_name_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "bookshelf.publisher.recording.derive_code_ref", lambda: "https://example.invalid/test@0"
    )
    args = _record_args(tmp_path, "--bundle", str(tmp_path / "bundle"))
    (tmp_path / "build.py").write_text(
        "import bookshelf\n\nbs, book = bookshelf.setup()\n"
        'book.write("data", b"one", type="document")\n'
        'book.write("data", b"two", type="document")\n'
    )

    result = runner.invoke(app, args)

    assert result.exit_code != EXIT_OK
    assert "'data' is already recorded" in _plain(result.stderr)
    assert "Traceback" not in result.output
