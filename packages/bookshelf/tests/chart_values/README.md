# Chart values vectors

`vectors.json` holds chart values the platform wrote when it published each case.
Each case is a chart bundle and the sibling it draws from,
either as `csv` (a wide timeseries) or as `sibling` (a parquet's columns and its resource type),
with the values entry's columns and rows, or the publish error.
`source_volume` and `source_book` are replaced by `<volume>` and `<book>`,
because each case published into its own throwaway volume.

They were generated from bookshelf-platform `8135cfde` by publishing each case through the
integration harness of `tests/integration/test_chart_values.py`.
`test_chart_values.py` derives each case locally and compares columns and rows, not parquet bytes.
