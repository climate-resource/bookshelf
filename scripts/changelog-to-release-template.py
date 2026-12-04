"""
Extract the changes from the latest version in a CHANGELOG

These can then be used in our release template.
"""

import argparse
from pathlib import Path


def main() -> None:
    """
    Extract the latest version changes from a CHANGELOG

    They are printed to stdout
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--changelog", type=Path, default=Path("docs") / "changelog.md")
    # The trailing space keeps "## bookshelf " from matching "## bookshelf-grids".
    parser.add_argument("--heading", default="## bookshelf ")
    args = parser.parse_args()

    with open(args.changelog) as fh:
        changelog_raw = fh.read()

    check_for_next_version = False
    grab_notes = False
    latest_version_notes: list[str] = []
    for line in changelog_raw.splitlines():
        if not check_for_next_version:
            if line == "<!-- towncrier release notes start -->":
                check_for_next_version = True

            continue

        if not grab_notes:
            if line.startswith(args.heading):
                grab_notes = True

            continue

        # We are grabbing notes now
        # If we've reached the next version's notes, break
        if line.startswith(args.heading):
            break

        latest_version_notes.append(line)

    print("\n".join(latest_version_notes))


if __name__ == "__main__":
    main()
