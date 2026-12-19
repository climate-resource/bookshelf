# How a release fits together

A **volume** is the dataset you follow over time.
A **book** is one release of it.
A producer chooses a version such as `v1.0.0`, and the server assigns an edition.
In `v1.0.0_e002`, the version has two or more editions and this address selects the second.

## Which value will I read?

| Selection | Result |
| --- | --- |
| Volume only | Latest published book |
| Volume and version | Latest published edition of that version |
| Volume, version and edition | A specific release, even after a newer edition appears |

Use [addresses](addressing.md) with an edition for reproducible analysis.
Check the book’s status before relying on a historical result.

## Why does a file have two names?

An **entry** places a **resource** in a book under a name such as `emissions`.
Indexing the book by that name retrieves the entry.
The same underlying file can appear under another name in another book.
A tracking ID identifies the resource across those placements.

An **activity** describes work that used inputs and generated outputs.
Follow these relationships to trace an output back to a source.
A content hash verifies bytes, while the activity explains how those bytes came to exist.

## From build to publication

A [recipe](explanation/recipe-format.md) describes what to build.
Recording runs the build and captures a [bundle](explanation/bundle-format.md).
Publishing replays it against the platform.
A draft is mutable. Publication seals its entries.
Changing a description can leave the edition unchanged.
Changing a published value requires another edition.

Try [reviewing a correction](review.md) to see the difference.
