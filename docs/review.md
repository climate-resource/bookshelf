# Review and correct a release

Use the [test feedstock](feedstock.md) with an authorised test volume.
Keep the baseline release and bundle.
Open its preview comparison and check the target organisation, visibility, licence, author credit and source.
Compare file membership, year coverage and units before reviewing changed cells.
Stop if a missing series or a new null is unexplained.

## Correct a value

In the disposable input CSV, change the World observation for 2020 from 36.7 to 36.8.
Leave the 2050 value at 21.4.
Keep the version and record into another directory.

```bash
bookshelf record --book v1.0.0 --bundle correction
bookshelf validate correction
bookshelf publish correction --dry-run
```

The data hash must differ from the baseline.
Review the one changed value and unchanged coverage.
After approval, follow the same publication path as the original.
Save the edition numbers returned by the platform.

## Verify as a reader

Run with a second account that can read the test volume.
Replace the example volume and edition numbers with the actual results.

```python
from bookshelf import Bookshelf

with Bookshelf() as bs:
    for edition in (1, 2, None):
        book = bs.book("replace-with-your-test-volume", "v1.0.0", edition=edition)
        rows = book["observations"].as_df(filters={"region": "World"})
        print(book.edition, rows[["year", "value"]])
```

Expect 36.7 on the original and 36.8 on the correction.
The unpinned read follows the newest published edition.
Both pinned reads should show 21.4 in 2050.

## Correct a description instead

A matching seal can update descriptive facts in place.
Rebuilding with different processing parameters and identical output can also converge on the same edition.
Never infer a new edition from a successful replay alone.
Treat a replacement as the preferred release and explain what it supersedes.
Invalidation marks a result unsuitable for use and requires a separate decision.
Do not invalidate the original for this exercise.
