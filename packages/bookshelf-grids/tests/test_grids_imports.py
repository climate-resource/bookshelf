"""The package installs with only xarray, numpy and zarr, so it imports nothing else."""

import ast
import sys
from pathlib import Path

import pytest

GRIDS = Path(__file__).parents[1] / "src" / "bookshelf_grids"
ALLOWED = {"bookshelf_grids", "numpy", "xarray", "zarr"}


def _imports(path: Path) -> list[str]:
    modules = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import reaches outside the package as easily as an absolute one.
            modules.append("." * node.level + (node.module or ""))
    return modules


def test_the_package_has_modules() -> None:
    assert sorted(GRIDS.glob("*.py"))


@pytest.mark.parametrize("path", sorted(GRIDS.glob("*.py")), ids=lambda p: p.name)
def test_grids_imports_only_its_declared_dependencies(path: Path) -> None:
    for module in _imports(path):
        assert not module.startswith("."), f"{path.name} imports {module!r} relatively"
        top = module.split(".")[0]
        assert top in sys.stdlib_module_names or top in ALLOWED, f"{path.name} imports {module!r}"
