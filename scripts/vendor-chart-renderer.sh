#!/usr/bin/env bash
# Copy the chart renderer bundle, its manifest and third-party notices, the renderer registry and the charts licence
# from an unpacked @climate-resource/charts package into the SDK.
# Usage: bash scripts/vendor-chart-renderer.sh <unpacked package dir> [--check]
set -euo pipefail
cd "$(dirname "$0")/.."

package=${1:?the unpacked @climate-resource/charts package directory}
renderers=packages/bookshelf/src/bookshelf/_charts/renderers
files=("$package"/dist/renderer/*.html "$package"/dist/renderer/*.manifest.json
    "$package"/dist/renderer/*.THIRD_PARTY_NOTICES.txt
    "$package/schema/renderer-registry.json" "$package/LICENSE")

if [[ "${2:-}" == "--check" ]]; then
    for file in "${files[@]}"; do
        cmp "$file" "$renderers/$(basename "$file")"
    done
    exit 0
fi

mkdir -p "$renderers"
cp "${files[@]}" "$renderers/"
echo "Vendored the chart renderer from $(node -p "require('$package/package.json').version" 2>/dev/null || echo "$package")"
