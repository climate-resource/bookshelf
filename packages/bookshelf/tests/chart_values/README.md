# Chart values vectors

`vectors.json` holds chart values the platform wrote when it published each case.
Each case is a chart bundle and the sibling it draws from,
either as `csv` (a wide timeseries) or as `sibling` (base64 parquet bytes and the resource type they register as),
with the values entry's columns and rows, or the publish error.
`source_volume` and `source_book` are replaced by `<volume>` and `<book>`,
because each case published into its own throwaway volume.
NaN and the infinities are written as the strings `"NaN"`, `"inf"` and `"-inf"`, so the file is strict JSON.

Every case was generated from bookshelf-platform `8135cfde`, by publishing it through the
integration harness of `tests/integration/test_chart_values.py`, and none was written by hand.
`test_chart_values.py` derives each case locally and compares columns and rows, not parquet bytes.
A cast failure's error is compared up to the platform's own polars detail, which pandas words differently.
