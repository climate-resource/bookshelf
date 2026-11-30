# Sourced with a workspace package name, sets what releasing that package needs.
# bookshelf keeps the repository's v<version> tags and docs changelog.

case "$1" in
  bookshelf)
    TAG_PREFIX="v"
    CHANGELOG="docs/changelog.md"
    TOWNCRIER_ARGS=()
    ;;
  bookshelf-grids)
    TAG_PREFIX="bookshelf-grids-v"
    CHANGELOG="packages/bookshelf-grids/CHANGELOG.md"
    TOWNCRIER_ARGS=(--dir packages/bookshelf-grids --config packages/bookshelf-grids/pyproject.toml)
    ;;
  *)
    echo "Unknown package: $1" >&2
    return 1
    ;;
esac

PROJECT_VERSION=$(uv version --frozen --package "$1" --short)
DIST_NAME="${1//-/_}"
