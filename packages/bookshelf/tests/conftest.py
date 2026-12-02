"""Fixtures shared across the test suite."""

from pathlib import Path
from typing import Protocol

import pytest

from bookshelf._core.hashing import sha256_hex
from bookshelf.publisher.bundle import Bundle, BundleBook


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave the real-Chromium tests out unless the run names them with ``-m chromium``."""
    if "chromium" in (config.getoption("markexpr") or ""):
        return
    kept = [item for item in items if item.get_closest_marker("chromium") is None]
    if len(kept) != len(items):
        config.hook.pytest_deselected(items=[item for item in items if item not in kept])
        items[:] = kept


class BundleFactory(Protocol):
    """Builds a bundle under ``tmp_path`` and returns it."""

    def __call__(
        self,
        *,
        published: bool = True,
        entries: int = 1,
        book: BundleBook | None = None,
    ) -> Bundle: ...


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test out of the user's real content cache, reads and writes alike."""
    monkeypatch.setenv("BOOKSHELF_CACHE_DIR", str(tmp_path / "content-cache"))


@pytest.fixture
def make_bundle(tmp_path: Path) -> BundleFactory:
    """Return a factory for a written bundle that satisfies the whole bundle contract.

    ``published``, ``entries`` and ``book`` each relax one part of it,
    so a test can name the single invariant it is about.
    The first bundle lands at ``tmp_path / "bundle"``,
    which is the directory the CLI defaults to.
    Each later one takes its own directory,
    so two bundles in one test never share a ``resources/``.
    """
    made = 0

    def factory(
        *,
        published: bool = True,
        entries: int = 1,
        book: BundleBook | None = None,
    ) -> Bundle:
        nonlocal made
        bundle = Bundle(tmp_path / (f"bundle-{made}" if made else "bundle"))
        made += 1
        bundle.set_book(
            book
            if book is not None
            else BundleBook(volume="example", version="v1.0.0", visibility="public", license="MIT")
        )
        for index in range(entries):
            data = f"payload {index}".encode()
            bundle.add_resource(
                data=data,
                hash_=sha256_hex(data),
                type_="document",
                name=f"entry-{index}",
            )
            bundle.add_book_entry(name=f"entry-{index}")
        if published:
            bundle.mark_book_published()
        bundle.write()
        return bundle

    return factory
